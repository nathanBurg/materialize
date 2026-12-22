//! Small authenticated HTTP API in front of the printer client.
//!
//! The access code stays in this process. Callers send a bearer token.
//! `start` runs only when the body says the job is `slice_approved` and
//! `gcode_sha256` matches the bytes already uploaded.
//! One job at a time. A plain per-minute request cap rejects bursts.

use std::collections::{HashMap, VecDeque};
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use async_stream::stream;
use axum::extract::{DefaultBodyLimit, Multipart, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::middleware::{from_fn_with_state, Next};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use futures_util::stream::Stream;
use materialize_printer::{ClientError, PrinterClient, StartOptions};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::net::TcpListener;

#[derive(Clone)]
pub struct AppState {
    pub printer: PrinterClient,
    pub token: String,
    pub jobs: Arc<tokio::sync::Mutex<Option<String>>>,
    pub uploads: Arc<Mutex<HashMap<String, String>>>,
    pub saw_active: Arc<AtomicBool>,
    pub limiter: Arc<RateLimiter>,
    pub max_upload: usize,
}

pub struct RateLimiter {
    max: u32,
    window: Duration,
    hits: Mutex<VecDeque<Instant>>,
}

impl RateLimiter {
    pub fn per_minute(max: u32) -> Self {
        Self {
            max,
            window: Duration::from_secs(60),
            hits: Mutex::new(VecDeque::new()),
        }
    }

    pub fn allow(&self) -> bool {
        if self.max == 0 {
            return false;
        }
        let mut hits = self.hits.lock().expect("rate limit");
        let now = Instant::now();
        while hits
            .front()
            .map(|at| now.duration_since(*at) >= self.window)
            .unwrap_or(false)
        {
            hits.pop_front();
        }
        if hits.len() as u32 >= self.max {
            return false;
        }
        hits.push_back(now);
        true
    }
}

impl AppState {
    pub fn new(
        printer: PrinterClient,
        token: impl Into<String>,
        rate_per_minute: u32,
        max_upload: usize,
    ) -> Self {
        Self {
            printer,
            token: token.into(),
            jobs: Arc::new(tokio::sync::Mutex::new(None)),
            uploads: Arc::new(Mutex::new(HashMap::new())),
            saw_active: Arc::new(AtomicBool::new(false)),
            limiter: Arc::new(RateLimiter::per_minute(rate_per_minute)),
            max_upload,
        }
    }
}

pub fn router(state: AppState) -> Router {
    let jobs = state.jobs.clone();
    let saw = state.saw_active.clone();
    let printer = state.printer.clone();
    tokio::spawn(async move { watch_lock(printer, jobs, saw).await });

    let max_upload = state.max_upload;
    let authed = Router::new()
        .route("/v1/status", get(status))
        .route(
            "/v1/upload",
            post(upload).layer(DefaultBodyLimit::max(max_upload)),
        )
        .route("/v1/start", post(start))
        .route("/v1/pause", post(pause))
        .route("/v1/stop", post(stop))
        .route("/v1/frame", get(frame))
        .route("/v1/events", get(events))
        .route_layer(from_fn_with_state(state.clone(), gate));

    Router::new()
        .route("/healthz", get(health))
        .merge(authed)
        .with_state(state)
}

pub async fn serve(state: AppState, bind: SocketAddr) -> Result<(), ClientError> {
    let app = router(state);
    let listener = TcpListener::bind(bind).await?;
    let addr = listener.local_addr().map_err(ClientError::Io)?;
    println!("{{\"ok\":true,\"event\":\"listening\",\"bind\":\"{addr}\"}}");
    let _ = std::io::Write::flush(&mut std::io::stdout());
    axum::serve(listener, app)
        .await
        .map_err(|err| ClientError::Message(err.to_string()))
}

async fn watch_lock(
    printer: PrinterClient,
    jobs: Arc<tokio::sync::Mutex<Option<String>>>,
    saw: Arc<AtomicBool>,
) {
    let mut rx = printer.subscribe();
    loop {
        let state = rx.borrow().gcode_state.to_ascii_uppercase();
        if state == "RUNNING" || state == "PAUSE" || state == "PREPARE" {
            saw.store(true, Ordering::SeqCst);
        }
        if state == "FINISH" || state == "FAILED" || (saw.load(Ordering::SeqCst) && state == "IDLE")
        {
            *jobs.lock().await = None;
            saw.store(false, Ordering::SeqCst);
        }
        if rx.changed().await.is_err() {
            break;
        }
    }
}

async fn gate(State(state): State<AppState>, req: axum::extract::Request, next: Next) -> Response {
    let presented = bearer(req.headers());
    if state.token.is_empty()
        || presented.map(|token| tokens_match(token, &state.token)) != Some(true)
    {
        return error(StatusCode::UNAUTHORIZED, "bearer token required");
    }
    if !state.limiter.allow() {
        return error(StatusCode::TOO_MANY_REQUESTS, "rate limit");
    }
    next.run(req).await
}

fn bearer(headers: &HeaderMap) -> Option<&str> {
    headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
}

fn tokens_match(presented: &str, expected: &str) -> bool {
    let a = presented.as_bytes();
    let b = expected.as_bytes();
    let mut diff = a.len() ^ b.len();
    let n = a.len().max(b.len());
    for i in 0..n {
        let left = if i < a.len() { a[i] } else { 0 };
        let right = if i < b.len() { b[i] } else { 0 };
        diff |= usize::from(left ^ right);
    }
    diff == 0
}

async fn health() -> Json<Value> {
    Json(json!({"ok": true}))
}

async fn status(State(state): State<AppState>) -> Response {
    match state.printer.status().await {
        Ok(snapshot) => Json(json!({"ok": true, "status": snapshot})).into_response(),
        Err(err) => error(StatusCode::BAD_GATEWAY, &err.to_string()),
    }
}

async fn upload(State(state): State<AppState>, mut multipart: Multipart) -> Response {
    let mut saved: Option<(String, Vec<u8>)> = None;
    loop {
        let field = match multipart.next_field().await {
            Ok(Some(field)) => field,
            Ok(None) => break,
            Err(err) => return error(StatusCode::BAD_REQUEST, &err.to_string()),
        };
        if field.name() != Some("file") {
            continue;
        }
        let name = safe_name(field.file_name().unwrap_or("job.gcode.3mf"));
        let data = match field.bytes().await {
            Ok(data) => data,
            Err(err) => return error(StatusCode::BAD_REQUEST, &err.to_string()),
        };
        if data.len() > state.max_upload {
            return error(StatusCode::PAYLOAD_TOO_LARGE, "upload is too large");
        }
        saved = Some((name, data.to_vec()));
    }
    let Some((name, data)) = saved else {
        return error(StatusCode::BAD_REQUEST, "missing file field");
    };
    let bytes = data.len();
    let digest = sha256_hex(&data);
    if let Err(err) = state.printer.upload_bytes(&name, &data).await {
        return error(StatusCode::BAD_GATEWAY, &err.to_string());
    }
    state
        .uploads
        .lock()
        .expect("uploads")
        .insert(name.clone(), digest.clone());
    Json(json!({"ok": true, "remote_name": name, "bytes": bytes, "sha256": digest})).into_response()
}

#[derive(Deserialize)]
struct StartRequest {
    remote_name: String,
    status: String,
    #[serde(default)]
    gcode_sha256: String,
    #[serde(default)]
    use_ams: bool,
    #[serde(default = "default_true")]
    bed_leveling: bool,
    #[serde(default)]
    flow_cali: bool,
    #[serde(default)]
    vibration_cali: bool,
    #[serde(default)]
    timelapse: bool,
}

fn default_true() -> bool {
    true
}

async fn start(State(state): State<AppState>, Json(body): Json<StartRequest>) -> Response {
    if body.status != "slice_approved" {
        return error(
            StatusCode::FORBIDDEN,
            "gateway only starts slice_approved jobs",
        );
    }
    let remote = safe_name(&body.remote_name);
    let approved = body.gcode_sha256.trim().to_ascii_lowercase();
    if approved.is_empty() {
        return error(StatusCode::FORBIDDEN, "approved gcode hash is required");
    }
    match state.uploads.lock().expect("uploads").get(&remote) {
        Some(got) if got == &approved => {}
        Some(_) => {
            return error(
                StatusCode::FORBIDDEN,
                "uploaded gcode does not match the approved hash",
            );
        }
        None => return error(StatusCode::FORBIDDEN, "upload the gcode before starting"),
    }
    {
        let mut jobs = state.jobs.lock().await;
        if jobs.is_some() {
            return error(StatusCode::CONFLICT, "a job is already running");
        }
        *jobs = Some(remote.clone());
    }
    let mut opts = StartOptions::new(remote.clone());
    opts.use_ams = body.use_ams;
    opts.bed_leveling = body.bed_leveling;
    opts.flow_cali = body.flow_cali;
    opts.vibration_cali = body.vibration_cali;
    opts.timelapse = body.timelapse;
    if let Err(err) = state.printer.start(opts).await {
        *state.jobs.lock().await = None;
        return error(StatusCode::BAD_GATEWAY, &err.to_string());
    }
    Json(json!({"ok": true, "remote_name": remote, "status": "queued"})).into_response()
}

async fn pause(State(state): State<AppState>) -> Response {
    match state.printer.pause().await {
        Ok(()) => Json(json!({"ok": true, "command": "pause"})).into_response(),
        Err(err) => error(StatusCode::BAD_GATEWAY, &err.to_string()),
    }
}

async fn stop(State(state): State<AppState>) -> Response {
    let result = state.printer.stop().await;
    *state.jobs.lock().await = None;
    state.saw_active.store(false, Ordering::SeqCst);
    match result {
        Ok(()) => Json(json!({"ok": true, "command": "stop"})).into_response(),
        Err(err) => error(StatusCode::BAD_GATEWAY, &err.to_string()),
    }
}

async fn frame(State(state): State<AppState>) -> Response {
    match state.printer.frame().await {
        Ok(jpeg) => ([(header::CONTENT_TYPE, "image/jpeg")], jpeg).into_response(),
        Err(err) => error(StatusCode::BAD_GATEWAY, &err.to_string()),
    }
}

async fn events(
    State(state): State<AppState>,
) -> Sse<impl Stream<Item = Result<Event, std::convert::Infallible>>> {
    let mut rx = state.printer.subscribe();
    let stream = stream! {
        loop {
            // borrow_and_update marks this snapshot seen so changed() waits
            // for the next report instead of completing immediately.
            let snap = rx.borrow_and_update().clone();
            match Event::default().json_data(&snap) {
                Ok(event) => yield Ok(event),
                Err(_) => yield Ok(Event::default().comment("status encode failed")),
            }
            if rx.changed().await.is_err() {
                break;
            }
        }
    };
    Sse::new(stream).keep_alive(KeepAlive::new().interval(Duration::from_secs(10)))
}

fn safe_name(name: &str) -> String {
    let base = name
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or("job.gcode.3mf")
        .trim();
    if base.is_empty() {
        "job.gcode.3mf".into()
    } else {
        base.to_string()
    }
}

fn error(code: StatusCode, message: &str) -> Response {
    (code, Json(json!({"ok": false, "error": message}))).into_response()
}

fn sha256_hex(data: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    format!("{:x}", Sha256::digest(data))
}

/// Used by the binary. Tests bind the router themselves.
pub async fn listen(state: AppState, bind: &str) -> Result<(), ClientError> {
    let addr: SocketAddr = bind
        .parse()
        .map_err(|_| ClientError::Message(format!("bad bind address {bind}")))?;
    serve(state, addr).await
}
