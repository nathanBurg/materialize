//! In-process stand-in for a printer: MQTT broker, implicit FTPS, and a JPEG
//! camera. Integration tests and `materialize-printer fake` use it so most
//! client changes never touch hardware.

use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{Shutdown, TcpListener as StdListener, TcpStream as StdStream};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::Duration;

use rustls::{ServerConnection, Stream};
use serde_json::{json, Value};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::sync::{broadcast, mpsc, oneshot};
use tokio_rustls::TlsAcceptor;

use crate::config::PrinterModel;
use crate::crypto::self_signed_server_config;
use crate::protocol::{camera_auth_packet, report_topic, request_topic, ClientError};

const JPEG: &[u8] = include_bytes!("testdata_tiny.jpg");

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FtpFault {
    None,
    NoStorReply,
    StallData,
    SlowData { bytes_per_s: u64 },
    NoFinalReply,
}

#[derive(Clone)]
pub struct FakeOptions {
    pub gcode_state: String,
    pub home_flag: Option<i64>,
    pub serial: String,
    pub access_code: String,
    pub model: PrinterModel,
    /// How long after `project_file` the fake reports FINISH.
    pub finish_delay: Duration,
    /// Report the Developer Mode HMS refusal on start.
    pub reject_start: bool,
    /// Report the Developer Mode HMS refusal on G-code commands.
    pub reject_gcode: bool,
    /// Replace automatic reports after G-code (including pushall) with this script.
    pub gcode_reports: Option<Vec<Value>>,
    /// Zero binds an ephemeral port.
    pub mqtt_port: u16,
    pub ftp_port: u16,
    pub ftp_fault: FtpFault,
    pub camera_port: u16,
    /// Number of initial camera connections served a distinguishable stale JPEG.
    pub camera_stale_frames: u32,
}

impl FakeOptions {
    pub fn new(
        serial: impl Into<String>,
        access_code: impl Into<String>,
        model: PrinterModel,
    ) -> Self {
        Self {
            serial: serial.into(),
            access_code: access_code.into(),
            model,
            finish_delay: Duration::from_millis(40),
            reject_start: false,
            reject_gcode: false,
            gcode_reports: None,
            gcode_state: "IDLE".into(),
            home_flag: None,
            mqtt_port: 0,
            ftp_port: 0,
            ftp_fault: FtpFault::None,
            camera_port: 0,
            camera_stale_frames: 0,
        }
    }
}

pub struct FakePrinter {
    pub mqtt_addr: std::net::SocketAddr,
    pub ftp_addr: std::net::SocketAddr,
    pub camera_addr: std::net::SocketAddr,
    pub serial: String,
    pub access_code: String,
    pub model: PrinterModel,
    files: Arc<Mutex<HashMap<String, Vec<u8>>>>,
    gcode_lines: Arc<Mutex<Vec<String>>>,
    camera_connections: Arc<AtomicU64>,
    shutdown: broadcast::Sender<()>,
    flag: Arc<AtomicBool>,
    ftp_thread: Option<JoinHandle<()>>,
    camera_thread: Option<JoinHandle<()>>,
    mqtt_task: Option<tokio::task::JoinHandle<()>>,
}

impl FakePrinter {
    pub async fn start(opts: FakeOptions) -> Result<Self, ClientError> {
        let tls = self_signed_server_config(&opts.serial)?;
        let (shutdown, _) = broadcast::channel(4);
        let flag = Arc::new(AtomicBool::new(false));
        let files = Arc::new(Mutex::new(HashMap::new()));

        let ftp_listener = StdListener::bind(loopback(opts.ftp_port))?;
        let ftp_addr = ftp_listener.local_addr()?;
        let camera_listener = StdListener::bind(loopback(opts.camera_port))?;
        let camera_addr = camera_listener.local_addr()?;

        let ftp_flag = flag.clone();
        let ftp_files = files.clone();
        let ftp_tls = tls.clone();
        let ftp_code = opts.access_code.clone();
        let ftp_model = opts.model;
        let ftp_thread = std::thread::spawn(move || {
            serve_ftp(
                ftp_listener,
                ftp_tls,
                ftp_code,
                ftp_files,
                ftp_flag,
                ftp_model,
                opts.ftp_fault,
            );
        });

        let cam_flag = flag.clone();
        let cam_tls = tls.clone();
        let cam_code = opts.access_code.clone();
        let camera_connections = Arc::new(AtomicU64::new(0));
        let cam_connections = camera_connections.clone();
        let stale_frames = opts.camera_stale_frames;
        let camera_thread = std::thread::spawn(move || {
            serve_camera(
                camera_listener,
                cam_tls,
                cam_code,
                cam_flag,
                cam_connections,
                stale_frames,
            );
        });

        let (ready_tx, ready_rx) = oneshot::channel();
        let mqtt_shutdown = shutdown.clone();
        let mqtt_opts = opts.clone();
        let gcode_lines = Arc::new(Mutex::new(Vec::new()));
        let mqtt_gcode_lines = gcode_lines.clone();
        let mqtt_tls = tls.clone();
        let mqtt_port = opts.mqtt_port;
        let mqtt_task = tokio::spawn(async move {
            let listener = match TcpListener::bind(loopback(mqtt_port)).await {
                Ok(listener) => listener,
                Err(err) => {
                    let _ = ready_tx.send(Err(err));
                    return;
                }
            };
            let addr = listener.local_addr().expect("mqtt addr");
            let _ = ready_tx.send(Ok(addr));
            serve_mqtt(
                listener,
                TlsAcceptor::from(mqtt_tls),
                mqtt_opts,
                mqtt_gcode_lines,
                mqtt_shutdown,
            )
            .await;
        });
        let mqtt_addr = ready_rx
            .await
            .map_err(|err| ClientError::Message(err.to_string()))??;

        Ok(Self {
            mqtt_addr,
            ftp_addr,
            camera_addr,
            serial: opts.serial,
            access_code: opts.access_code,
            model: opts.model,
            files,
            gcode_lines,
            camera_connections,
            shutdown,
            flag,
            ftp_thread: Some(ftp_thread),
            camera_thread: Some(camera_thread),
            mqtt_task: Some(mqtt_task),
        })
    }

    pub fn camera_connections(&self) -> u64 {
        self.camera_connections.load(Ordering::Relaxed)
    }

    pub fn received_gcode(&self) -> Vec<String> {
        self.gcode_lines.lock().expect("gcode lines").clone()
    }

    pub fn uploaded(&self, name: &str) -> Option<Vec<u8>> {
        self.files
            .lock()
            .expect("files")
            .get(name.trim_start_matches('/'))
            .cloned()
    }

    pub fn shutdown(&mut self) {
        self.flag.store(true, Ordering::SeqCst);
        let _ = self.shutdown.send(());
        let _ = StdStream::connect_timeout(&self.ftp_addr, Duration::from_millis(200));
        let _ = StdStream::connect_timeout(&self.camera_addr, Duration::from_millis(200));
        if let Some(task) = self.mqtt_task.take() {
            task.abort();
        }
        self.ftp_thread.take();
        self.camera_thread.take();
    }
}

impl Drop for FakePrinter {
    fn drop(&mut self) {
        self.shutdown();
    }
}

#[derive(Clone)]
struct Sim {
    state: String,
    home_flag: Option<i64>,
    percent: i64,
    subtask: String,
    hms: Vec<Value>,
    nozzle_target_temper: f64,
    bed_target_temper: f64,
}

impl Sim {
    fn fresh(state: String, home_flag: Option<i64>) -> Self {
        Self {
            state,
            home_flag,
            percent: 0,
            subtask: String::new(),
            hms: Vec::new(),
            nozzle_target_temper: 210.0,
            bed_target_temper: 60.0,
        }
    }

    fn report(&self) -> Value {
        let mut body = json!({
            "print": {
                "command": "push_status",
                "sequence_id": "0",
                "gcode_state": self.state,
                "mc_percent": self.percent,
                "mc_remaining_time": if self.state == "RUNNING" { 12 } else { 0 },
                "subtask_name": self.subtask,
                "nozzle_temper": 26.0,
                "bed_temper": 25.0,
                "nozzle_target_temper": self.nozzle_target_temper,
                "bed_target_temper": self.bed_target_temper,
                "print_error": 0,
                "hms": self.hms,
                "wifi_signal": "-42dBm"
            }
        });
        if let Some(flag) = self.home_flag {
            body["print"]["home_flag"] = json!(flag);
        }
        body
    }
}

async fn serve_mqtt(
    listener: TcpListener,
    acceptor: TlsAcceptor,
    opts: FakeOptions,
    gcode_lines: Arc<Mutex<Vec<String>>>,
    shutdown: broadcast::Sender<()>,
) {
    let FakeOptions {
        serial,
        access_code,
        finish_delay,
        reject_start,
        reject_gcode,
        gcode_reports,
        gcode_state,
        home_flag,
        ..
    } = opts;
    let subs: Arc<Mutex<Vec<Sub>>> = Arc::new(Mutex::new(Vec::new()));
    let (incoming_tx, mut incoming_rx) = mpsc::unbounded_channel::<Vec<u8>>();
    let report = report_topic(&serial);
    let request = request_topic(&serial);
    let sim = Arc::new(Mutex::new(Sim::fresh(gcode_state, home_flag)));
    let generation = Arc::new(AtomicU64::new(1));

    let fan_subs = subs.clone();
    let fan_report = report.clone();
    let fan_sim = sim.clone();
    let fan_gen = generation.clone();
    tokio::spawn(async move {
        let mut scripted = false;
        while let Some(payload) = incoming_rx.recv().await {
            let value: Value = serde_json::from_slice(&payload).unwrap_or(json!({}));
            if value.pointer("/info/command").and_then(Value::as_str) == Some("get_version") {
                let body = json!({
                    "info": {
                        "command": "get_version",
                        "sequence_id": "0",
                        "module": [{
                            "name": "ota",
                            "sw_ver": "01.07.00.00",
                            "hw_ver": "",
                            "sn": ""
                        }]
                    }
                });
                fanout(&fan_subs, &fan_report, &serde_json::to_vec(&body).unwrap());
            }
            if value.pointer("/pushing/command").and_then(Value::as_str) == Some("pushall")
                && !scripted
            {
                let seq = value
                    .pointer("/pushing/sequence_id")
                    .and_then(Value::as_str)
                    .unwrap_or("0");
                let mut body = fan_sim.lock().expect("sim").report();
                if let Some(print) = body.get_mut("print") {
                    print["sequence_id"] = json!(seq);
                }
                let bytes = serde_json::to_vec(&body).expect("report");
                fanout(&fan_subs, &fan_report, &bytes);
            }
            if value.pointer("/print/command").is_some() {
                if let Some(command) = value.pointer("/print/command").and_then(Value::as_str) {
                    let mut sim = fan_sim.lock().expect("sim");
                    match command {
                        "project_file" if reject_start => {
                            sim.hms = vec![json!({"attr": 83887360, "code": 65543})];
                        }
                        "project_file" => {
                            let name = value
                                .pointer("/print/subtask_name")
                                .and_then(Value::as_str)
                                .unwrap_or("job.gcode.3mf");
                            sim.state = "RUNNING".into();
                            sim.percent = 30;
                            sim.subtask = name.to_string();
                            let gen = fan_gen.fetch_add(1, Ordering::SeqCst) + 1;
                            let report_bytes =
                                serde_json::to_vec(&sim.report()).expect("report json");
                            drop(sim);
                            fanout(&fan_subs, &fan_report, &report_bytes);
                            let sim2 = fan_sim.clone();
                            let subs2 = fan_subs.clone();
                            let topic = fan_report.clone();
                            let gen_now = fan_gen.clone();
                            tokio::spawn(async move {
                                tokio::time::sleep(finish_delay).await;
                                if gen_now.load(Ordering::SeqCst) != gen {
                                    return;
                                }
                                let mut sim = sim2.lock().expect("sim");
                                sim.state = "FINISH".into();
                                sim.percent = 100;
                                let bytes = serde_json::to_vec(&sim.report()).expect("report");
                                drop(sim);
                                fanout(&subs2, &topic, &bytes);
                            });
                            continue;
                        }
                        "gcode_line" => {
                            if let Some(param) =
                                value.pointer("/print/param").and_then(Value::as_str)
                            {
                                if !reject_gcode {
                                    for line in param.lines() {
                                        match line {
                                            "M104 S0" => sim.nozzle_target_temper = 0.0,
                                            "M140 S0" => sim.bed_target_temper = 0.0,
                                            _ => {}
                                        }
                                    }
                                }
                                gcode_lines
                                    .lock()
                                    .expect("gcode lines")
                                    .push(param.to_owned());
                            }
                            if let Some(reports) = &gcode_reports {
                                scripted = true;
                                for report in reports {
                                    let bytes = serde_json::to_vec(report).expect("report");
                                    fanout(&fan_subs, &fan_report, &bytes);
                                }
                                continue;
                            }
                            if reject_gcode {
                                sim.hms = vec![json!({"attr": 83887360, "code": 65543})];
                            }
                        }
                        "pause" => {
                            sim.state = "PAUSE".into();
                            fan_gen.fetch_add(1, Ordering::SeqCst);
                        }
                        "stop" => {
                            sim.state = "IDLE".into();
                            sim.percent = 0;
                            fan_gen.fetch_add(1, Ordering::SeqCst);
                        }
                        "resume" => {
                            sim.state = "RUNNING".into();
                        }
                        _ => {}
                    }
                }
                let bytes = serde_json::to_vec(&fan_sim.lock().expect("sim").report()).expect("r");
                fanout(&fan_subs, &fan_report, &bytes);
            }
        }
    });

    let mut shutdown_rx = shutdown.subscribe();
    loop {
        tokio::select! {
            _ = shutdown_rx.recv() => break,
            accepted = listener.accept() => {
                let Ok((sock, _)) = accepted else { break };
                let subs = subs.clone();
                let incoming = incoming_tx.clone();
                let access_code = access_code.clone();
                let request = request.clone();
                let acceptor = acceptor.clone();
                let mut stop = shutdown.subscribe();
                tokio::spawn(async move {
                    let Ok(sock) = acceptor.accept(sock).await else { return };
                    tokio::select! {
                        _ = stop.recv() => {}
                        _ = handle_mqtt(sock, subs, incoming, access_code, request) => {}
                    }
                });
            }
        }
    }
}

struct Sub {
    topic: String,
    tx: mpsc::UnboundedSender<Vec<u8>>,
}

fn fanout(subs: &Mutex<Vec<Sub>>, topic: &str, payload: &[u8]) {
    let packet = publish_packet(topic, payload);
    let guard = subs.lock().expect("subs");
    for sub in guard.iter() {
        if sub.topic == topic {
            let _ = sub.tx.send(packet.clone());
        }
    }
}

async fn handle_mqtt<S>(
    sock: S,
    subs: Arc<Mutex<Vec<Sub>>>,
    incoming: mpsc::UnboundedSender<Vec<u8>>,
    access_code: String,
    request_topic: String,
) where
    S: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut read, mut write) = tokio::io::split(sock);
    let (out_tx, mut out_rx) = mpsc::unbounded_channel::<Vec<u8>>();
    tokio::spawn(async move {
        while let Some(packet) = out_rx.recv().await {
            if write.write_all(&packet).await.is_err() {
                break;
            }
        }
    });

    loop {
        let Some((first, body)) = read_packet(&mut read).await.unwrap_or(None) else {
            break;
        };
        let kind = first >> 4;
        match kind {
            1 => {
                let (user, pass) = parse_connect(&body).unwrap_or_default();
                if user == "bblp" && pass == access_code {
                    let _ = out_tx.send(vec![0x20, 0x02, 0x00, 0x00]);
                } else {
                    let _ = out_tx.send(vec![0x20, 0x02, 0x00, 0x04]);
                    break;
                }
            }
            3 => {
                if let Some((topic, payload, qos, pid)) = parse_publish(first, &body) {
                    if qos == 1 {
                        let _ = out_tx.send(vec![0x40, 0x02, (pid >> 8) as u8, pid as u8]);
                    }
                    if topic == request_topic {
                        let _ = incoming.send(payload);
                    }
                }
            }
            8 => {
                if let Some((pid, topics)) = parse_subscribe(&body) {
                    for topic in topics {
                        subs.lock().expect("subs").push(Sub {
                            topic,
                            tx: out_tx.clone(),
                        });
                    }
                    let ack = vec![0x90, 0x03, (pid >> 8) as u8, pid as u8, 0x00];
                    let _ = out_tx.send(ack);
                }
            }
            12 => {
                let _ = out_tx.send(vec![0xD0, 0x00]);
            }
            14 => break,
            _ => {}
        }
    }
}

async fn read_packet<R: AsyncRead + Unpin>(sock: &mut R) -> std::io::Result<Option<(u8, Vec<u8>)>> {
    let mut first = [0u8; 1];
    match sock.read_exact(&mut first).await {
        Ok(_) => {}
        Err(err) if err.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(err) => return Err(err),
    }
    let mut remaining = 0usize;
    let mut multiplier = 1usize;
    for _ in 0..4 {
        let mut byte = [0u8; 1];
        sock.read_exact(&mut byte).await?;
        remaining += usize::from(byte[0] & 0x7f) * multiplier;
        if byte[0] & 0x80 == 0 {
            break;
        }
        multiplier *= 128;
    }
    let mut body = vec![0u8; remaining];
    if remaining > 0 {
        sock.read_exact(&mut body).await?;
    }
    Ok(Some((first[0], body)))
}

fn parse_connect(body: &[u8]) -> Option<(String, String)> {
    let mut i = 0;
    let _proto = read_mqtt_str(body, &mut i)?;
    if i + 4 > body.len() {
        return None;
    }
    let flags = body[i + 1];
    i += 4;
    let _client_id = read_mqtt_str(body, &mut i)?;
    if flags & 0x04 != 0 {
        let _will_topic = read_mqtt_str(body, &mut i)?;
        let _will = read_mqtt_bin(body, &mut i)?;
    }
    let user = if flags & 0x80 != 0 {
        read_mqtt_str(body, &mut i)?
    } else {
        String::new()
    };
    let pass = if flags & 0x40 != 0 {
        read_mqtt_str(body, &mut i)?
    } else {
        String::new()
    };
    Some((user, pass))
}

fn parse_publish(first: u8, body: &[u8]) -> Option<(String, Vec<u8>, u8, u16)> {
    let qos = (first >> 1) & 0x03;
    let mut i = 0;
    let topic = read_mqtt_str(body, &mut i)?;
    let mut pid = 0u16;
    if qos > 0 {
        if i + 2 > body.len() {
            return None;
        }
        pid = u16::from_be_bytes([body[i], body[i + 1]]);
        i += 2;
    }
    Some((topic, body[i..].to_vec(), qos, pid))
}

fn parse_subscribe(body: &[u8]) -> Option<(u16, Vec<String>)> {
    if body.len() < 3 {
        return None;
    }
    let pid = u16::from_be_bytes([body[0], body[1]]);
    let mut i = 2;
    let mut topics = Vec::new();
    while i < body.len() {
        let topic = read_mqtt_str(body, &mut i)?;
        if i >= body.len() {
            break;
        }
        i += 1;
        topics.push(topic);
    }
    Some((pid, topics))
}

fn read_mqtt_str(buf: &[u8], i: &mut usize) -> Option<String> {
    let bytes = read_mqtt_bin(buf, i)?;
    String::from_utf8(bytes).ok()
}

fn read_mqtt_bin(buf: &[u8], i: &mut usize) -> Option<Vec<u8>> {
    if *i + 2 > buf.len() {
        return None;
    }
    let n = u16::from_be_bytes([buf[*i], buf[*i + 1]]) as usize;
    *i += 2;
    if *i + n > buf.len() {
        return None;
    }
    let out = buf[*i..*i + n].to_vec();
    *i += n;
    Some(out)
}

fn publish_packet(topic: &str, payload: &[u8]) -> Vec<u8> {
    let mut body = Vec::new();
    body.extend(u16::try_from(topic.len()).unwrap_or(0).to_be_bytes());
    body.extend(topic.as_bytes());
    body.extend(payload);
    let mut packet = vec![0x30];
    packet.extend(encode_remaining(body.len()));
    packet.extend(body);
    packet
}

fn encode_remaining(mut n: usize) -> Vec<u8> {
    let mut out = Vec::new();
    loop {
        let mut byte = (n % 128) as u8;
        n /= 128;
        if n > 0 {
            byte |= 0x80;
        }
        out.push(byte);
        if n == 0 {
            break;
        }
    }
    out
}

fn loopback(port: u16) -> String {
    format!("127.0.0.1:{port}")
}

fn serve_ftp(
    listener: StdListener,
    tls: Arc<rustls::ServerConfig>,
    access_code: String,
    files: Arc<Mutex<HashMap<String, Vec<u8>>>>,
    flag: Arc<AtomicBool>,
    model: PrinterModel,
    fault: FtpFault,
) {
    loop {
        if flag.load(Ordering::SeqCst) {
            break;
        }
        let Ok((sock, _)) = listener.accept() else {
            break;
        };
        if flag.load(Ordering::SeqCst) {
            break;
        }
        let _ = ftp_session(sock, tls.clone(), &access_code, &files, model, fault, &flag);
    }
}

fn wait_for_shutdown(flag: &AtomicBool) {
    let started = std::time::Instant::now();
    while !flag.load(Ordering::SeqCst) && started.elapsed() < Duration::from_secs(30) {
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn ftp_session(
    mut sock: StdStream,
    tls: Arc<rustls::ServerConfig>,
    access_code: &str,
    files: &Mutex<HashMap<String, Vec<u8>>>,
    model: PrinterModel,
    fault: FtpFault,
    flag: &AtomicBool,
) -> Result<(), ClientError> {
    sock.set_read_timeout(Some(Duration::from_secs(8))).ok();
    sock.set_write_timeout(Some(Duration::from_secs(8))).ok();
    let mut conn =
        ServerConnection::new(tls.clone()).map_err(|err| ClientError::Tls(err.to_string()))?;
    let mut buf = Vec::new();
    ftp_write(&mut conn, &mut sock, "220 fake materialize ready")?;
    let mut authed = false;
    let mut prot_p = false;
    let mut passive: Option<StdListener> = None;
    loop {
        let line = ftp_read_line(&mut conn, &mut sock, &mut buf)?;
        if line.is_empty() {
            continue;
        }
        let (verb, arg) = split_cmd(&line);
        match verb.as_str() {
            "USER" => {
                if arg == "bblp" {
                    ftp_write(&mut conn, &mut sock, "331 password required")?;
                } else {
                    ftp_write(&mut conn, &mut sock, "530 login incorrect")?;
                }
            }
            "PASS" => {
                if arg == access_code {
                    authed = true;
                    ftp_write(&mut conn, &mut sock, "230 logged in")?;
                } else {
                    ftp_write(&mut conn, &mut sock, "530 login incorrect")?;
                }
            }
            "PBSZ" | "TYPE" | "NOOP" | "SYST" | "FEAT" | "OPTS" => {
                ftp_write(&mut conn, &mut sock, "200 ok")?;
            }
            "PROT" => {
                prot_p = arg.eq_ignore_ascii_case("P");
                ftp_write(&mut conn, &mut sock, "200 ok")?;
            }
            "PWD" => {
                ftp_write(&mut conn, &mut sock, "257 \"/\"")?;
            }
            "PASV" => {
                if !authed {
                    ftp_write(&mut conn, &mut sock, "530 login required")?;
                    continue;
                }
                let data_listener = StdListener::bind("127.0.0.1:0")?;
                if matches!(fault, FtpFault::SlowData { .. }) {
                    // Keep loopback receive autotuning from hiding the slow reader.
                    socket2::SockRef::from(&data_listener).set_recv_buffer_size(64 * 1024)?;
                }
                let port = data_listener.local_addr()?.port();
                passive = Some(data_listener);
                let hi = port / 256;
                let lo = port % 256;
                ftp_write(
                    &mut conn,
                    &mut sock,
                    &format!("227 Entering Passive Mode (127,0,0,1,{hi},{lo})"),
                )?;
            }
            "STOR" => {
                if !authed {
                    ftp_write(&mut conn, &mut sock, "530 login required")?;
                    continue;
                }
                let Some(data_listener) = passive.take() else {
                    ftp_write(&mut conn, &mut sock, "425 use PASV first")?;
                    continue;
                };
                if fault != FtpFault::NoStorReply {
                    ftp_write(&mut conn, &mut sock, "150 opening data connection")?;
                }
                data_listener.set_nonblocking(false).ok();
                let (mut data_sock, _) = data_listener.accept()?;
                if fault == FtpFault::StallData {
                    wait_for_shutdown(flag);
                    break;
                }
                data_sock
                    .set_read_timeout(Some(Duration::from_secs(8)))
                    .ok();
                let bytes = if prot_p {
                    let mut data_conn = ServerConnection::new(tls.clone())
                        .map_err(|err| ClientError::Tls(err.to_string()))?;
                    let mut tls_stream = Stream::new(&mut data_conn, &mut data_sock);
                    read_to_end(&mut tls_stream, fault)?
                } else {
                    read_to_end(&mut data_sock, fault)?
                };
                data_sock.shutdown(Shutdown::Both).ok();
                if matches!(fault, FtpFault::NoStorReply | FtpFault::NoFinalReply) {
                    wait_for_shutdown(flag);
                    break;
                }
                if let Some(reject) = gcode_model_rejection(&bytes, model) {
                    ftp_write(&mut conn, &mut sock, &reject)?;
                    continue;
                }
                let key = arg.trim().trim_start_matches('/').to_string();
                files.lock().expect("files").insert(key, bytes);
                ftp_write(&mut conn, &mut sock, "226 transfer complete")?;
            }
            "QUIT" => {
                ftp_write(&mut conn, &mut sock, "221 bye").ok();
                break;
            }
            _ => {
                ftp_write(&mut conn, &mut sock, "502 command not implemented")?;
            }
        }
    }
    Ok(())
}

fn split_cmd(line: &str) -> (String, String) {
    let mut parts = line.splitn(2, ' ');
    let verb = parts.next().unwrap_or("").to_ascii_uppercase();
    let arg = parts.next().unwrap_or("").trim().to_string();
    (verb, arg)
}

fn ftp_write(
    conn: &mut ServerConnection,
    sock: &mut StdStream,
    line: &str,
) -> Result<(), ClientError> {
    let mut tls = Stream::new(conn, sock);
    tls.write_all(format!("{line}\r\n").as_bytes())?;
    tls.flush()?;
    Ok(())
}

fn ftp_read_line(
    conn: &mut ServerConnection,
    sock: &mut StdStream,
    buf: &mut Vec<u8>,
) -> Result<String, ClientError> {
    loop {
        if let Some(index) = buf.iter().position(|byte| *byte == b'\n') {
            let line: Vec<u8> = buf.drain(..=index).collect();
            return Ok(String::from_utf8_lossy(&line).trim().to_string());
        }
        let mut tmp = [0u8; 512];
        let n = {
            let mut tls = Stream::new(conn, sock);
            tls.read(&mut tmp)?
        };
        if n == 0 {
            return Err(ClientError::Ftp("client closed".into()));
        }
        buf.extend_from_slice(&tmp[..n]);
    }
}

/// 553 when the gcode names a different machine. Files with no printer_model
/// (plain test bytes, or a 3mf that never says) are accepted.
fn gcode_model_rejection(bytes: &[u8], model: PrinterModel) -> Option<String> {
    let declared = declared_printer_model(bytes)?;
    if emulated_model_matches(&declared, model) {
        return None;
    }
    Some(format!(
        "553 gcode printer_model {declared} does not match {}",
        model.as_str()
    ))
}

fn declared_printer_model(bytes: &[u8]) -> Option<String> {
    let cursor = std::io::Cursor::new(bytes);
    let mut archive = zip::ZipArchive::new(cursor).ok()?;
    for index in 0..archive.len() {
        let Ok(mut file) = archive.by_index(index) else {
            continue;
        };
        if !file.name().ends_with(".gcode") {
            continue;
        };
        let buf = read_gcode_header(&mut file);
        if let Some(model) = header_printer_model(&buf) {
            return Some(model);
        }
    }
    None
}

/// Orca puts `printer_model` in CONFIG_BLOCK, tens of KB past the start.
fn read_gcode_header(file: &mut impl Read) -> Vec<u8> {
    let mut buf = Vec::new();
    let mut tmp = [0u8; 8192];
    let cap = 256 * 1024;
    let marker = b"CONFIG_BLOCK_END";
    while buf.len() < cap {
        let n = match file.read(&mut tmp) {
            Ok(0) => break,
            Ok(n) => n,
            Err(_) => break,
        };
        buf.extend_from_slice(&tmp[..n]);
        if buf.windows(marker.len()).any(|window| window == marker) {
            break;
        }
    }
    buf.truncate(cap);
    buf
}

fn header_printer_model(bytes: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(bytes);
    for line in text.lines() {
        let mut raw = line.trim();
        if let Some(rest) = raw.strip_prefix(';') {
            raw = rest.trim();
        }
        let (key, value) = if let Some((key, value)) = raw.split_once('=') {
            (key, value)
        } else if let Some((key, value)) = raw.split_once(':') {
            (key, value)
        } else {
            continue;
        };
        if key.trim().eq_ignore_ascii_case("printer_model") {
            let value = value.trim();
            if !value.is_empty() {
                return Some(value.to_string());
            }
        }
    }
    None
}

fn emulated_model_matches(header: &str, model: PrinterModel) -> bool {
    let text = header.to_ascii_lowercase();
    match model {
        PrinterModel::A1Mini => text.contains("a1 mini") || text.contains("a1mini"),
        PrinterModel::A1 => text.contains("a1") && !text.contains("mini"),
        PrinterModel::P1 => text.contains("p1"),
        PrinterModel::X1 => text.contains("x1"),
    }
}

fn read_to_end(reader: &mut impl Read, fault: FtpFault) -> Result<Vec<u8>, ClientError> {
    let started = std::time::Instant::now();
    let mut out = Vec::new();
    let mut tmp = [0u8; 8192];
    loop {
        match reader.read(&mut tmp) {
            Ok(0) => break,
            Ok(n) => {
                out.extend_from_slice(&tmp[..n]);
                if let FtpFault::SlowData { bytes_per_s } = fault {
                    let target =
                        Duration::from_secs_f64(out.len() as f64 / bytes_per_s.max(1) as f64);
                    std::thread::sleep(target.saturating_sub(started.elapsed()));
                }
            }
            Err(err) if err.kind() == std::io::ErrorKind::UnexpectedEof => break,
            Err(err) if err.kind() == std::io::ErrorKind::ConnectionReset => break,
            Err(err) => return Err(err.into()),
        }
    }
    Ok(out)
}

fn serve_camera(
    listener: StdListener,
    tls: Arc<rustls::ServerConfig>,
    access_code: String,
    flag: Arc<AtomicBool>,
    connections: Arc<AtomicU64>,
    stale_frames: u32,
) {
    // Insert a JPEG comment segment immediately after the start marker.
    let stale_jpeg = [&JPEG[..2], b"\xff\xfe\x00\x07stale", &JPEG[2..]].concat();
    let expected = camera_auth_packet("bblp", &access_code).unwrap_or([0u8; 80]);
    loop {
        if flag.load(Ordering::SeqCst) {
            break;
        }
        let Ok((mut sock, _)) = listener.accept() else {
            break;
        };
        if flag.load(Ordering::SeqCst) {
            break;
        }
        let connection = connections.fetch_add(1, Ordering::Relaxed);
        sock.set_read_timeout(Some(Duration::from_secs(5))).ok();
        sock.set_write_timeout(Some(Duration::from_secs(5))).ok();
        let Ok(mut conn) = ServerConnection::new(tls.clone()) else {
            continue;
        };
        let mut got = [0u8; 80];
        let ok = {
            let mut stream = Stream::new(&mut conn, &mut sock);
            stream.read_exact(&mut got).is_ok()
        };
        if !ok || got != expected {
            continue;
        }
        let jpeg = if connection < u64::from(stale_frames) {
            &stale_jpeg
        } else {
            JPEG
        };
        let mut header = [0u8; 16];
        header[0..4].copy_from_slice(&(jpeg.len() as u32).to_le_bytes());
        header[8..12].copy_from_slice(&1u32.to_le_bytes());
        let mut stream = Stream::new(&mut conn, &mut sock);
        if stream.write_all(&header).is_err() || stream.write_all(jpeg).is_err() {
            continue;
        }
        let _ = stream.flush();
    }
}

#[cfg(test)]
mod tests {
    use std::io::{Cursor, Write};

    use super::*;
    use crate::client::PrinterClient;
    use crate::config::PrinterConfig;

    fn zip_with_model(model: &str) -> Vec<u8> {
        let mut cursor = Cursor::new(Vec::new());
        {
            let mut writer = zip::ZipWriter::new(&mut cursor);
            let options = zip::write::SimpleFileOptions::default()
                .compression_method(zip::CompressionMethod::Deflated);
            writer
                .start_file("Metadata/plate_1.gcode", options)
                .unwrap();
            writeln!(writer, "; printer_model = {model}").unwrap();
            writer.finish().unwrap();
        }
        cursor.into_inner()
    }

    #[test]
    fn model_match_is_specific() {
        assert!(emulated_model_matches(
            "Bambu Lab X1 Carbon",
            PrinterModel::X1
        ));
        assert!(!emulated_model_matches(
            "Bambu Lab X1 Carbon",
            PrinterModel::A1
        ));
        assert!(emulated_model_matches("Bambu Lab A1", PrinterModel::A1));
        assert!(!emulated_model_matches(
            "Bambu Lab A1 mini",
            PrinterModel::A1
        ));
        assert!(emulated_model_matches(
            "Bambu Lab A1 mini",
            PrinterModel::A1Mini
        ));
        assert!(declared_printer_model(b"tiny-gcode").is_none());
        let zipped = zip_with_model("Bambu Lab X1 Carbon");
        assert_eq!(
            declared_printer_model(&zipped).as_deref(),
            Some("Bambu Lab X1 Carbon")
        );
        assert!(gcode_model_rejection(&zipped, PrinterModel::A1).is_some());
        assert!(gcode_model_rejection(&zipped, PrinterModel::X1).is_none());
        assert!(gcode_model_rejection(b"tiny-gcode", PrinterModel::A1).is_none());
        let padded = zip_with_padded_model("Bambu Lab X1 Carbon");
        assert_eq!(
            declared_printer_model(&padded).as_deref(),
            Some("Bambu Lab X1 Carbon")
        );
        assert!(gcode_model_rejection(&padded, PrinterModel::A1).is_some());
    }

    fn zip_with_padded_model(model: &str) -> Vec<u8> {
        let mut body = String::new();
        for _ in 0..4000 {
            body.push_str("; pad = 1\n");
        }
        body.push_str(&format!("; printer_model = {model}\n; CONFIG_BLOCK_END\n"));
        let mut cursor = Cursor::new(Vec::new());
        {
            let mut writer = zip::ZipWriter::new(&mut cursor);
            let options = zip::write::SimpleFileOptions::default()
                .compression_method(zip::CompressionMethod::Deflated);
            writer
                .start_file("Metadata/plate_1.gcode", options)
                .unwrap();
            writer.write_all(body.as_bytes()).unwrap();
            writer.finish().unwrap();
        }
        cursor.into_inner()
    }

    async fn check_upload_timeout(fault: FtpFault, bytes: &[u8], expected: &str) {
        use crate::ftp::{upload_bytes_with, Timeouts};

        for model in [PrinterModel::A1, PrinterModel::X1] {
            let mut opts = FakeOptions::new("TESTSERIAL", "testcode", model);
            opts.ftp_fault = fault;
            let fake = FakePrinter::start(opts).await.expect("fake");
            let mut cfg = PrinterConfig::new("127.0.0.1", "TESTSERIAL", "testcode", model);
            cfg.ftp_port = fake.ftp_addr.port();
            let timeouts = Timeouts {
                stall: Duration::from_millis(250),
                reply: Duration::from_millis(600),
                ..Timeouts::default()
            };
            let window = if fault == FtpFault::NoFinalReply {
                timeouts.reply
            } else {
                timeouts.stall
            };
            let started = std::time::Instant::now();
            let err = upload_bytes_with(&cfg, "job.gcode.3mf", bytes, timeouts).unwrap_err();
            let elapsed = started.elapsed();
            assert!(err.to_string().contains(expected), "{model:?}: {err}");
            assert!(
                elapsed >= window && elapsed < Duration::from_secs(2),
                "{model:?}: {elapsed:?}"
            );
        }
    }

    async fn paced_upload(model: PrinterModel, bytes_per_s: u64) {
        use crate::ftp::{upload_bytes_with, Timeouts};

        let mut opts = FakeOptions::new("TESTSERIAL", "testcode", model);
        opts.ftp_fault = FtpFault::SlowData { bytes_per_s };
        let fake = FakePrinter::start(opts).await.expect("fake");
        let mut cfg = PrinterConfig::new("127.0.0.1", "TESTSERIAL", "testcode", model);
        cfg.ftp_port = fake.ftp_addr.port();
        let timeouts = Timeouts {
            stall: Duration::from_millis(500),
            reply: Duration::from_millis(600),
            min_rate_bytes_per_s: 2_000_000,
        };
        let below_floor = bytes_per_s < timeouts.min_rate_bytes_per_s;
        let bytes = vec![0; 3_000_000];
        let started = std::time::Instant::now();
        let result = upload_bytes_with(&cfg, "job.gcode.3mf", &bytes, timeouts);
        let elapsed = started.elapsed();
        if below_floor {
            let err = result.unwrap_err();
            assert!(
                matches!(&err, ClientError::Ftp(msg) if msg.contains("too slow")),
                "{model:?}: {err}"
            );
            assert!(
                elapsed >= Duration::from_millis(500) && elapsed < Duration::from_secs(2),
                "{model:?}: {elapsed:?}"
            );
        } else {
            // The transfer takes 1 s, longer than the 600 ms confirmation window.
            result.unwrap();
            assert_eq!(fake.uploaded("job.gcode.3mf").as_ref(), Some(&bytes));
        }
    }

    #[tokio::test]
    async fn slow_upload_fails_below_rate_floor() {
        for model in [PrinterModel::A1, PrinterModel::X1] {
            paced_upload(model, 750_000).await;
        }
    }

    #[tokio::test]
    async fn upload_above_rate_floor_leaves_time_for_confirmation() {
        for model in [PrinterModel::A1, PrinterModel::X1] {
            paced_upload(model, 3_000_000).await;
        }
    }

    #[tokio::test]
    async fn missing_stor_reply_times_out() {
        check_upload_timeout(
            FtpFault::NoStorReply,
            b"job",
            "FTPS timed out waiting for the printer reply to STOR",
        )
        .await;
    }

    #[tokio::test]
    async fn missing_upload_confirmation_times_out() {
        check_upload_timeout(
            FtpFault::NoFinalReply,
            b"job",
            "FTPS timed out waiting for the printer to confirm the upload (226)",
        )
        .await;
    }

    #[tokio::test]
    async fn stalled_upload_times_out() {
        check_upload_timeout(
            FtpFault::StallData,
            &vec![0; 32 * 1024 * 1024],
            "FTPS data transfer stalled",
        )
        .await;
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn fake_rejects_a_gcode_for_a_different_model() {
        let fake = FakePrinter::start(FakeOptions::new("TESTSERIAL", "testcode", PrinterModel::A1))
            .await
            .expect("fake");
        let mut cfg = PrinterConfig::new("127.0.0.1", "TESTSERIAL", "testcode", PrinterModel::A1);
        cfg.mqtt_port = fake.mqtt_addr.port();
        cfg.ftp_port = fake.ftp_addr.port();
        cfg.camera_port = fake.camera_addr.port();
        let client = PrinterClient::connect(cfg).await.expect("connect");

        let bad = zip_with_model("Bambu Lab X1 Carbon");
        let err = client
            .upload_bytes("job.gcode.3mf", &bad)
            .await
            .expect_err("mismatch");
        let text = err.to_string();
        assert!(text.contains("553"), "{text}");
        assert!(fake.uploaded("job.gcode.3mf").is_none());

        let plain = b"tiny-gcode";
        client
            .upload_bytes("plain.gcode.3mf", plain)
            .await
            .expect("plain");
        assert_eq!(
            fake.uploaded("plain.gcode.3mf").as_deref(),
            Some(plain.as_slice())
        );

        let good = zip_with_model("Bambu Lab A1");
        client
            .upload_bytes("a1.gcode.3mf", &good)
            .await
            .expect("a1");
        assert_eq!(
            fake.uploaded("a1.gcode.3mf").as_deref(),
            Some(good.as_slice())
        );

        let x1 = FakePrinter::start(FakeOptions::new("X1SERIAL", "testcode", PrinterModel::X1))
            .await
            .expect("x1 fake");
        let mut x1_cfg = PrinterConfig::new("127.0.0.1", "X1SERIAL", "testcode", PrinterModel::X1);
        x1_cfg.mqtt_port = x1.mqtt_addr.port();
        x1_cfg.ftp_port = x1.ftp_addr.port();
        x1_cfg.camera_port = x1.camera_addr.port();
        let x1_client = PrinterClient::connect(x1_cfg).await.expect("x1 connect");
        x1_client
            .upload_bytes("x1.gcode.3mf", &bad)
            .await
            .expect("x1 accepts its own gcode");
        assert_eq!(x1.uploaded("x1.gcode.3mf").as_deref(), Some(bad.as_slice()));
    }
}
