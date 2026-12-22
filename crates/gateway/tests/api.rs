use std::time::Duration;

use materialize_gateway::{router, AppState};
use materialize_printer::{FakeOptions, FakePrinter, PrinterClient, PrinterConfig, PrinterModel};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

struct Running {
    addr: std::net::SocketAddr,
    _fake: FakePrinter,
}

async fn boot(rate: u32, finish: Duration) -> Running {
    let mut opts = FakeOptions::new("TESTSERIAL", "testcode", PrinterModel::A1);
    opts.finish_delay = finish;
    let fake = FakePrinter::start(opts).await.expect("fake");
    let mut cfg = PrinterConfig::new("127.0.0.1", "TESTSERIAL", "testcode", PrinterModel::A1);
    cfg.mqtt_port = fake.mqtt_addr.port();
    cfg.ftp_port = fake.ftp_addr.port();
    cfg.camera_port = fake.camera_addr.port();
    let client = PrinterClient::connect(cfg).await.expect("client");
    let state = AppState::new(client, "sekret", rate, 1024 * 1024);
    let app = router(state);
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    Running { addr, _fake: fake }
}

async fn request_raw(addr: std::net::SocketAddr, raw: &[u8]) -> (u16, Vec<u8>) {
    let mut sock = tokio::net::TcpStream::connect(addr).await.unwrap();
    sock.write_all(raw).await.unwrap();
    let mut buf = Vec::new();
    let _ = tokio::time::timeout(Duration::from_secs(3), async {
        let mut tmp = [0u8; 4096];
        loop {
            match sock.read(&mut tmp).await {
                Ok(0) => break,
                Ok(n) => {
                    buf.extend_from_slice(&tmp[..n]);
                    if complete(&buf) {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
    })
    .await;
    let code = buf
        .split(|&b| b == b' ')
        .nth(1)
        .and_then(|value| std::str::from_utf8(value).ok())
        .and_then(|value| value.parse().ok())
        .unwrap_or(0);
    (code, buf)
}

async fn request(addr: std::net::SocketAddr, raw: &str) -> (u16, String) {
    let (code, buf) = request_raw(addr, raw.as_bytes()).await;
    (code, String::from_utf8_lossy(&buf).into_owned())
}

fn complete(buf: &[u8]) -> bool {
    let Some(split) = buf.windows(4).position(|w| w == b"\r\n\r\n") else {
        return false;
    };
    let header = String::from_utf8_lossy(&buf[..split]);
    let body_len = buf.len() - (split + 4);
    if let Some(len) = header.lines().find_map(|line| {
        line.split_once(':').and_then(|(k, v)| {
            if k.eq_ignore_ascii_case("content-length") {
                v.trim().parse::<usize>().ok()
            } else {
                None
            }
        })
    }) {
        return body_len >= len;
    }
    false
}

fn auth_get(path: &str) -> String {
    format!("GET {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer sekret\r\nConnection: close\r\n\r\n")
}

fn sha256_hex(data: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    format!("{:x}", Sha256::digest(data))
}

fn upload_named(name: &str, file: &[u8]) -> Vec<u8> {
    let mut upload = Vec::new();
    upload.extend(b"POST /v1/upload HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer sekret\r\nContent-Type: multipart/form-data; boundary=bnd\r\nConnection: close\r\nContent-Length: ");
    let mut part = Vec::new();
    part.extend(
        format!(
            "--bnd\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
        )
        .as_bytes(),
    );
    part.extend(file);
    part.extend(b"\r\n--bnd--\r\n");
    upload.extend(part.len().to_string().as_bytes());
    upload.extend(b"\r\n\r\n");
    upload.extend(&part);
    upload
}

fn auth_post(path: &str, content_type: &str, body: &str) -> String {
    format!(
        "POST {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer sekret\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    )
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn approval_gate_upload_frame_and_finish() {
    let running = boot(100, Duration::from_millis(60)).await;
    let (code, _) = request(
        running.addr,
        "GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
    )
    .await;
    assert_eq!(code, 200);
    let (code, _) = request(
        running.addr,
        "GET /v1/status HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
    )
    .await;
    assert_eq!(code, 401);

    let (code, body) = request(running.addr, &auth_get("/v1/status")).await;
    assert_eq!(code, 200, "{body}");
    assert!(body.contains("IDLE"), "{body}");

    let start_draft = auth_post(
        "/v1/start",
        "application/json",
        "{\"remote_name\":\"job.gcode.3mf\",\"status\":\"draft\"}",
    );
    let (code, body) = request(running.addr, &start_draft).await;
    assert_eq!(code, 403, "{body}");

    let file = b"tiny-gcode";
    let (code, body) = request_raw(running.addr, &upload_named("job.gcode.3mf", file)).await;
    let body = String::from_utf8_lossy(&body);
    assert_eq!(code, 200, "{body}");
    assert!(body.contains("sha256"), "{body}");
    assert_eq!(
        running._fake.uploaded("job.gcode.3mf").as_deref(),
        Some(file.as_slice())
    );

    let missing = auth_post(
        "/v1/start",
        "application/json",
        "{\"remote_name\":\"job.gcode.3mf\",\"status\":\"slice_approved\"}",
    );
    let (code, body) = request(running.addr, &missing).await;
    assert_eq!(code, 403, "{body}");
    assert!(body.contains("approved gcode hash"), "{body}");

    let wrong = auth_post(
        "/v1/start",
        "application/json",
        &format!(
            "{{\"remote_name\":\"job.gcode.3mf\",\"status\":\"slice_approved\",\"gcode_sha256\":\"{}\"}}",
            "ab".repeat(32)
        ),
    );
    let (code, body) = request(running.addr, &wrong).await;
    assert_eq!(code, 403, "{body}");
    assert!(body.contains("does not match"), "{body}");

    let digest = sha256_hex(file);
    let start = auth_post(
        "/v1/start",
        "application/json",
        &format!(
            "{{\"remote_name\":\"job.gcode.3mf\",\"status\":\"slice_approved\",\"gcode_sha256\":\"{digest}\"}}"
        ),
    );
    let (code, body) = request(running.addr, &start).await;
    assert_eq!(code, 200, "{body}");

    let (code, body) = request_raw(running.addr, auth_get("/v1/frame").as_bytes()).await;
    assert_eq!(code, 200, "{}", String::from_utf8_lossy(&body));
    let split = body.windows(4).position(|w| w == b"\r\n\r\n").unwrap();
    assert_eq!(&body[split + 4..split + 6], &[0xff, 0xd8]);

    let mut sock = tokio::net::TcpStream::connect(running.addr).await.unwrap();
    sock.write_all(auth_get("/v1/events").as_bytes())
        .await
        .unwrap();
    let mut buf = Vec::new();
    tokio::time::timeout(Duration::from_secs(2), async {
        let mut tmp = [0u8; 2048];
        loop {
            let n = sock.read(&mut tmp).await.unwrap();
            if n == 0 {
                break;
            }
            buf.extend_from_slice(&tmp[..n]);
            if buf.windows(6).any(|w| w == b"FINISH") {
                break;
            }
        }
    })
    .await
    .expect("sse finish");
    let text = String::from_utf8_lossy(&buf);
    assert!(text.contains("FINISH"), "{text}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn second_start_is_locked_and_rate_limit_trips() {
    let running = boot(10, Duration::from_secs(5)).await;
    let file = b"tiny-gcode";
    let (code, body) = request_raw(running.addr, &upload_named("job.gcode.3mf", file)).await;
    assert_eq!(code, 200, "{}", String::from_utf8_lossy(&body));
    let digest = sha256_hex(file);
    let start = auth_post(
        "/v1/start",
        "application/json",
        &format!(
            "{{\"remote_name\":\"job.gcode.3mf\",\"status\":\"slice_approved\",\"gcode_sha256\":\"{digest}\"}}"
        ),
    );
    let (code, body) = request(running.addr, &start).await;
    assert_eq!(code, 200, "{body}");
    let (code, body) = request(running.addr, &start).await;
    assert_eq!(code, 409, "{body}");

    let limited = boot(2, Duration::from_millis(30)).await;
    let (c1, _) = request(limited.addr, &auth_get("/v1/status")).await;
    let (c2, _) = request(limited.addr, &auth_get("/v1/status")).await;
    let (c3, body) = request(limited.addr, &auth_get("/v1/status")).await;
    assert_eq!(c1, 200);
    assert_eq!(c2, 200);
    assert_eq!(c3, 429, "{body}");
}
