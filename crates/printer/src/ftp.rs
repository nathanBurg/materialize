//! Implicit FTPS upload.
//!
//! suppaftp's implicit FTPS always encrypts the data channel and does not
//! expose control-session reuse. A1 and A1 mini need a clear data channel.
//! X1 and P1 need TLS on the data channel and, on real firmware, reuse of the
//! control session. This client branches on `PrinterModel::ftps_data_tls` and
//! shares one rustls `ClientConfig` so session resumption can happen. Whether
//! an X1 or P1 accepts that resumption still has to be checked on hardware.
//!
//! Transfer order, matched by the fake printer:
//! control TLS, login, optional PROT P, TYPE I, PASV, TCP connect,
//! STOR, data bytes (TLS handshake first when required), then 150 and 226.

use std::io::{self, ErrorKind, Read, Write};
use std::net::{Shutdown, TcpStream, ToSocketAddrs};
use std::time::{Duration, Instant};

use rustls::{ClientConnection, Stream};

use crate::config::PrinterConfig;
use crate::crypto::{printer_client_config, server_name};
use crate::protocol::ClientError;

pub(crate) struct Timeouts {
    pub(crate) stall: Duration,
    pub(crate) reply: Duration,
    pub(crate) min_rate_bytes_per_s: u64,
}

impl Default for Timeouts {
    fn default() -> Self {
        Self {
            stall: Duration::from_secs(20),
            reply: Duration::from_secs(60),
            min_rate_bytes_per_s: 40_000,
        }
    }
}

pub fn upload_bytes(
    cfg: &PrinterConfig,
    remote_name: &str,
    bytes: &[u8],
) -> Result<(), ClientError> {
    upload_bytes_with(cfg, remote_name, bytes, Timeouts::default())
}

pub(crate) fn upload_bytes_with(
    cfg: &PrinterConfig,
    remote_name: &str,
    bytes: &[u8],
    timeouts: Timeouts,
) -> Result<(), ClientError> {
    let config = printer_client_config(cfg)?;
    let name = server_name(&cfg.host)?;
    let mut control = connect((cfg.host.as_str(), cfg.ftp_port), timeouts.stall)?;
    control.set_nodelay(true).ok();
    control.set_read_timeout(Some(timeouts.stall))?;
    control.set_write_timeout(Some(timeouts.stall))?;
    let mut conn = ClientConnection::new(config.clone(), name.clone())
        .map_err(|err| ClientError::Tls(err.to_string()))?;
    let mut buf = Vec::new();
    let (code, text) = read_reply(&mut conn, &mut control, &mut buf, "the printer greeting")?;
    expect_code(code, &[220], &text)?;
    let mut command = |cmd: &str, phase: &str, ok: &[u16]| -> Result<_, ClientError> {
        write_cmd(&mut conn, &mut control, cmd)?;
        let (code, text) = read_reply(&mut conn, &mut control, &mut buf, phase)?;
        expect_code(code, ok, &text)?;
        Ok((code, text))
    };
    let (code, _) = command("USER bblp", "the printer reply to login", &[331, 230])?;
    if code == 331 {
        command(
            &format!("PASS {}", cfg.access_code),
            "the printer reply to login",
            &[230],
        )?;
    }
    if cfg.model.ftps_data_tls() {
        command("PBSZ 0", "the printer reply to PBSZ", &[200])?;
        command("PROT P", "the printer reply to PROT", &[200])?;
    }
    command("TYPE I", "the printer reply to TYPE", &[200])?;
    let (_, text) = command("PASV", "the printer reply to PASV", &[227])?;
    let data_addr = parse_pasv(&text)?;
    let mut data_sock = connect(data_addr, timeouts.stall)?;
    data_sock.set_nodelay(true).ok();
    // Bound how far writes can run ahead of the printer before the 226 wait.
    socket2::SockRef::from(&data_sock)
        .set_send_buffer_size(256 * 1024)
        .ok();
    let safe_name = remote_name.trim_start_matches('/');
    write_cmd(&mut conn, &mut control, &format!("STOR {safe_name}"))?;
    write_data(
        cfg.model.ftps_data_tls(),
        &config,
        name,
        &mut data_sock,
        bytes,
        &timeouts,
    )?;
    data_sock.shutdown(Shutdown::Both).ok();

    let (code, text) = read_reply(
        &mut conn,
        &mut control,
        &mut buf,
        "the printer reply to STOR",
    )?;
    expect_code(code, &[150, 125], &text)?;
    control.set_read_timeout(Some(timeouts.reply))?;
    let (code, text) = read_reply(
        &mut conn,
        &mut control,
        &mut buf,
        "the printer to confirm the upload (226)",
    )?;
    expect_code(code, &[226, 250], &text)?;
    write_cmd(&mut conn, &mut control, "QUIT").ok();
    Ok(())
}

fn connect(addr: impl ToSocketAddrs, timeout: Duration) -> io::Result<TcpStream> {
    let mut last_error = None;
    for address in addr.to_socket_addrs()? {
        match TcpStream::connect_timeout(&address, timeout) {
            Ok(socket) => return Ok(socket),
            Err(err) => last_error = Some(err),
        }
    }
    Err(last_error
        .unwrap_or_else(|| io::Error::new(ErrorKind::InvalidInput, "no FTPS addresses resolved")))
}

fn write_data(
    data_tls: bool,
    config: &std::sync::Arc<rustls::ClientConfig>,
    name: rustls::pki_types::ServerName<'static>,
    data_sock: &mut TcpStream,
    bytes: &[u8],
    timeouts: &Timeouts,
) -> Result<(), ClientError> {
    let mut data_sock = DataSocket {
        socket: data_sock,
        stall: StallTimer::new(timeouts.stall),
    };
    if !data_tls {
        return write_payload(&mut data_sock, bytes, timeouts);
    }
    let mut data_conn = ClientConnection::new(config.clone(), name)
        .map_err(|err| ClientError::Tls(err.to_string()))?;
    {
        let mut tls = Stream::new(&mut data_conn, &mut data_sock);
        write_payload(&mut tls, bytes, timeouts)?;
    }
    data_conn.send_close_notify();
    let mut tls = Stream::new(&mut data_conn, &mut data_sock);
    tls.flush()?;
    Ok(())
}

fn write_payload(
    writer: &mut impl Write,
    bytes: &[u8],
    timeouts: &Timeouts,
) -> Result<(), ClientError> {
    let started = Instant::now();
    let mut last_report = started;
    let mut sent = 0;
    for chunk in bytes.chunks(64 * 1024) {
        writer.write_all(chunk)?;
        // Flush rustls before counting the payload toward the average rate.
        writer.flush()?;
        sent += chunk.len();
        let elapsed = started.elapsed();
        if elapsed >= timeouts.stall
            && (sent as f64) < timeouts.min_rate_bytes_per_s as f64 * elapsed.as_secs_f64()
        {
            return Err(ClientError::Ftp(format!(
                "FTPS data transfer too slow: {sent} bytes in {:.1}s (below {} KB/s)",
                elapsed.as_secs_f64(),
                timeouts.min_rate_bytes_per_s / 1000
            )));
        }
        if last_report.elapsed() >= Duration::from_secs(10) {
            let _ = writeln!(
                io::stderr(),
                "printer FTPS: sent {sent} bytes in {}s",
                elapsed.as_secs()
            );
            last_report = Instant::now();
        }
    }
    Ok(())
}

// Track progress on the socket so TLS buffering does not reset the stall timer.
struct DataSocket<'a> {
    socket: &'a TcpStream,
    stall: StallTimer,
}

struct StallTimer {
    window: Duration,
    last_progress: Instant,
}

impl StallTimer {
    fn new(window: Duration) -> Self {
        Self {
            window,
            last_progress: Instant::now(),
        }
    }

    fn transfer(&mut self, mut io: impl FnMut(Duration) -> io::Result<usize>) -> io::Result<usize> {
        loop {
            let remaining = self.window.saturating_sub(self.last_progress.elapsed());
            if remaining.is_zero() {
                return Err(io::Error::new(
                    ErrorKind::TimedOut,
                    "FTPS data transfer stalled",
                ));
            }
            match io(remaining.min(Duration::from_secs(1))) {
                Ok(count) => {
                    if count > 0 {
                        self.last_progress = Instant::now();
                    }
                    return Ok(count);
                }
                Err(err)
                    if matches!(
                        err.kind(),
                        ErrorKind::WouldBlock | ErrorKind::TimedOut | ErrorKind::Interrupted
                    ) =>
                {
                    // Blocking socket calls normally wait, but can also return immediately.
                    let remaining = self.window.saturating_sub(self.last_progress.elapsed());
                    std::thread::sleep(remaining.min(Duration::from_millis(1)));
                }
                Err(err) => return Err(err),
            }
        }
    }
}

impl Read for DataSocket<'_> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let mut socket = self.socket;
        self.stall.transfer(|wait| {
            socket.set_read_timeout(Some(wait))?;
            socket.read(buf)
        })
    }
}

impl Write for DataSocket<'_> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        // Allow a full TLS record including its overhead in one bounded write.
        let chunk = &buf[..buf.len().min(64 * 1024)];
        let mut socket = self.socket;
        self.stall.transfer(|wait| {
            socket.set_write_timeout(Some(wait))?;
            socket.write(chunk)
        })
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn control_error(err: io::Error, action: &str, phase: &str) -> ClientError {
    if matches!(err.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) {
        ClientError::Ftp(format!("FTPS timed out {action} {phase}"))
    } else {
        ClientError::Io(err)
    }
}

fn write_cmd(
    conn: &mut ClientConnection,
    sock: &mut TcpStream,
    command: &str,
) -> Result<(), ClientError> {
    let mut tls = Stream::new(conn, sock);
    let verb = command.split(' ').next().unwrap_or_default();
    tls.write_all(format!("{command}\r\n").as_bytes())
        .and_then(|_| tls.flush())
        .map_err(|err| control_error(err, "sending", verb))
}

fn read_reply(
    conn: &mut ClientConnection,
    sock: &mut TcpStream,
    buf: &mut Vec<u8>,
    phase: &str,
) -> Result<(u16, String), ClientError> {
    let first = read_line(conn, sock, buf, phase)?;
    if first.len() < 3 {
        return Err(ClientError::Ftp(format!("short FTP reply: {first}")));
    }
    let code: u16 = first[..3]
        .parse()
        .map_err(|_| ClientError::Ftp(format!("bad FTP code in '{first}'")))?;
    let mut lines = vec![first.clone()];
    if first.as_bytes().get(3) == Some(&b'-') {
        let marker = format!("{code} ");
        loop {
            let line = read_line(conn, sock, buf, phase)?;
            let done = line.starts_with(&marker);
            lines.push(line);
            if done {
                break;
            }
        }
    }
    Ok((code, lines.join("\n")))
}

fn read_line(
    conn: &mut ClientConnection,
    sock: &mut TcpStream,
    buf: &mut Vec<u8>,
    phase: &str,
) -> Result<String, ClientError> {
    loop {
        if let Some(index) = buf.iter().position(|byte| *byte == b'\n') {
            let line: Vec<u8> = buf.drain(..=index).collect();
            return Ok(String::from_utf8_lossy(&line).trim().to_string());
        }
        let mut tmp = [0u8; 512];
        let n = {
            let mut tls = Stream::new(conn, sock);
            tls.read(&mut tmp)
                .map_err(|err| control_error(err, "waiting for", phase))?
        };
        if n == 0 {
            return Err(ClientError::Ftp("FTP control connection closed".into()));
        }
        buf.extend_from_slice(&tmp[..n]);
    }
}

fn expect_code(code: u16, ok: &[u16], text: &str) -> Result<(), ClientError> {
    if ok.contains(&code) {
        Ok(())
    } else {
        Err(ClientError::Ftp(format!(
            "expected {ok:?}, got {code}: {text}"
        )))
    }
}

fn parse_pasv(text: &str) -> Result<std::net::SocketAddr, ClientError> {
    let start = text
        .find('(')
        .ok_or_else(|| ClientError::Ftp(format!("PASV reply has no address: {text}")))?;
    let end = text[start..]
        .find(')')
        .ok_or_else(|| ClientError::Ftp(format!("PASV reply has no address: {text}")))?;
    let inner = &text[start + 1..start + end];
    let parts: Vec<&str> = inner.split(',').collect();
    if parts.len() != 6 {
        return Err(ClientError::Ftp(format!(
            "PASV reply has no address: {text}"
        )));
    }
    let nums: Result<Vec<u8>, _> = parts.iter().map(|part| part.trim().parse()).collect();
    let nums = nums.map_err(|_| ClientError::Ftp(format!("PASV reply has no address: {text}")))?;
    let ip = std::net::Ipv4Addr::new(nums[0], nums[1], nums[2], nums[3]);
    let port = u16::from(nums[4]) * 256 + u16::from(nums[5]);
    Ok(std::net::SocketAddr::from((ip, port)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;

    #[test]
    fn default_minimum_upload_rate() {
        assert_eq!(Timeouts::default().min_rate_bytes_per_s, 40_000);
    }

    #[test]
    fn progress_keeps_transfer_alive_past_stall_window() {
        let window = Duration::from_millis(250);
        let started = Instant::now();
        let mut stall = StallTimer::new(window);
        let mut bytes = Vec::new();

        // Inject transient socket errors between small successful writes.
        for retry in [
            ErrorKind::WouldBlock,
            ErrorKind::TimedOut,
            ErrorKind::Interrupted,
        ] {
            let mut first_attempt = true;
            let count = stall
                .transfer(|_| {
                    if first_attempt {
                        first_attempt = false;
                        thread::sleep(Duration::from_millis(100));
                        return Err(retry.into());
                    }
                    bytes.write(b"x")
                })
                .unwrap();
            assert_eq!(count, 1);
        }

        assert!(started.elapsed() > window);
        assert_eq!(&bytes, b"xxx");
    }

    #[test]
    fn stalled_transfer_times_out() {
        let window = Duration::from_millis(50);
        let mut stall = StallTimer::new(window);
        let started = Instant::now();
        let error = stall
            .transfer(|_| Err(ErrorKind::WouldBlock.into()))
            .unwrap_err();
        assert_eq!(error.kind(), ErrorKind::TimedOut);
        assert_eq!(error.to_string(), "FTPS data transfer stalled");
        assert!(started.elapsed() >= window);
        assert!(started.elapsed() < Duration::from_secs(1));
    }
}
