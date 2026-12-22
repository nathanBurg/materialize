//! A1, A1 mini, and P1 camera: TLS on port 6000, one 80 byte auth packet,
//! then 16 byte headers and JPEG payloads. X1 cameras are RTSPS. The insecure
//! ffmpeg path requires explicit opt-in.

use std::future::Future;
use std::time::Duration;

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio_rustls::TlsConnector;

use crate::config::PrinterConfig;
use crate::crypto::{debug_enabled, debug_error, printer_client_config, server_name};
use crate::protocol::{camera_auth_packet, ClientError};

pub async fn grab_frame(cfg: &PrinterConfig) -> Result<Vec<u8>, ClientError> {
    if !cfg.model.jpeg_camera() {
        if std::env::var("MATERIALIZE_ALLOW_INSECURE_X1_CAMERA").as_deref() != Ok("1") {
            return Err(ClientError::Camera(
                "X1 camera disabled: ffmpeg exposes the access code in process arguments and skips TLS verification. Set MATERIALIZE_ALLOW_INSECURE_X1_CAMERA=1 to opt in.".into(),
            ));
        }
        return grab_rtsps(cfg).await;
    }
    grab_jpeg(cfg)
        .await
        .inspect_err(|err| debug_error(debug_enabled(), "camera", err, &cfg.access_code))
}

async fn grab_jpeg(cfg: &PrinterConfig) -> Result<Vec<u8>, ClientError> {
    let packet = camera_auth_packet("bblp", &cfg.access_code)?;
    let connector = TlsConnector::from(printer_client_config(cfg)?);
    let name = server_name(&cfg.host)?;
    let stream = camera_io(
        "TCP connect",
        TcpStream::connect((cfg.host.as_str(), cfg.camera_port)),
    )
    .await?;
    let mut tls = tokio::time::timeout(Duration::from_secs(8), connector.connect(name, stream))
        .await
        .map_err(|_| ClientError::Tls("camera handshake timed out".into()))?
        .map_err(|err| ClientError::Tls(format!("camera handshake: {err}")))?;
    if debug_enabled() {
        let (_, connection) = tls.get_ref();
        eprintln!(
            "printer camera: TLS established ({:?}, {:?})",
            connection.protocol_version(),
            connection
                .negotiated_cipher_suite()
                .map(|suite| suite.suite())
        );
    }
    camera_io("auth packet write", async {
        tls.write_all(&packet).await?;
        tls.flush().await
    })
    .await?;
    let mut header = [0u8; 16];
    camera_io("frame header read", tls.read_exact(&mut header)).await?;
    let size = u32::from_le_bytes(header[0..4].try_into().expect("4 bytes")) as usize;
    if size == 0 || size > 5_000_000 {
        return Err(ClientError::Camera(format!(
            "camera frame size {size} is not usable"
        )));
    }
    let mut image = vec![0u8; size];
    camera_io("JPEG payload read", tls.read_exact(&mut image)).await?;
    if image.len() < 2 || image[0] != 0xff || image[1] != 0xd8 {
        return Err(ClientError::Camera("camera payload is not a JPEG".into()));
    }
    Ok(image)
}

async fn camera_io<T>(
    phase: &str,
    operation: impl Future<Output = std::io::Result<T>>,
) -> Result<T, ClientError> {
    tokio::time::timeout(Duration::from_secs(8), operation)
        .await
        .map_err(|_| ClientError::Camera(format!("{phase} timed out")))?
        .map_err(|err| ClientError::Camera(format!("{phase}: {err}")))
}

/// `rtsps://bblp:<access-code>@<host>:322/streaming/live/1`
pub fn rtsps_url(cfg: &PrinterConfig) -> String {
    format!(
        "rtsps://bblp:{}@{}:322/streaming/live/1",
        userinfo_encode(&cfg.access_code),
        cfg.host
    )
}

fn userinfo_encode(value: &str) -> String {
    let mut out = String::new();
    for byte in value.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                out.push(byte as char);
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

fn redact(text: &str, cfg: &PrinterConfig) -> String {
    let mut out = text.replace(&cfg.access_code, "<redacted>");
    let encoded = userinfo_encode(&cfg.access_code);
    if !encoded.is_empty() && encoded != cfg.access_code {
        out = out.replace(&encoded, "<redacted>");
    }
    out
}

async fn grab_rtsps(cfg: &PrinterConfig) -> Result<Vec<u8>, ClientError> {
    let url = rtsps_url(cfg);
    let mut command = tokio::process::Command::new("ffmpeg");
    command
        .args([
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-tls_verify",
            "0",
            "-rtsp_transport",
            "tcp",
            "-i",
            &url,
            "-frames:v",
            "1",
            "-an",
            "-f",
            "image2",
            "-c:v",
            "mjpeg",
            "pipe:1",
        ])
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .kill_on_drop(true);
    let child = match command.spawn() {
        Ok(child) => child,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            return Err(ClientError::Camera(format!(
                "X1 has no JPEG camera on port 6000; ffmpeg is not installed, so RTSPS {} was skipped",
                redacted_url(cfg)
            )));
        }
        Err(err) => {
            return Err(ClientError::Camera(format!(
                "X1 RTSPS camera failed to start ffmpeg: {err}"
            )));
        }
    };
    let collected = tokio::time::timeout(Duration::from_secs(8), child.wait_with_output()).await;
    let output = match collected {
        Ok(Ok(output)) => output,
        Ok(Err(err)) => {
            return Err(ClientError::Camera(redact(
                &format!("X1 RTSPS camera failed: {err}"),
                cfg,
            )));
        }
        Err(_) => {
            return Err(ClientError::Camera(format!(
                "X1 RTSPS camera timed out for {}",
                redacted_url(cfg)
            )));
        }
    };
    if !output.status.success() {
        let detail = String::from_utf8_lossy(&output.stderr);
        let detail = redact(detail.trim(), cfg);
        let detail = if detail.is_empty() {
            format!("ffmpeg exit {}", output.status)
        } else {
            detail
        };
        return Err(ClientError::Camera(format!(
            "X1 RTSPS camera failed: {detail}"
        )));
    }
    let image = output.stdout;
    if image.len() < 2 || image[0] != 0xff || image[1] != 0xd8 {
        return Err(ClientError::Camera(
            "X1 RTSPS camera did not return a JPEG".into(),
        ));
    }
    Ok(image)
}

fn redacted_url(cfg: &PrinterConfig) -> String {
    format!("rtsps://bblp:<redacted>@{}:322/streaming/live/1", cfg.host)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::PrinterModel;

    #[test]
    fn rtsps_url_encodes_the_access_code() {
        let cfg = PrinterConfig::new("192.168.1.50", "SERIAL", "a/b c", PrinterModel::X1);
        assert_eq!(
            rtsps_url(&cfg),
            "rtsps://bblp:a%2Fb%20c@192.168.1.50:322/streaming/live/1"
        );
        assert_eq!(
            redact("secret a/b c and a%2Fb%20c", &cfg),
            "secret <redacted> and <redacted>"
        );
    }
}
