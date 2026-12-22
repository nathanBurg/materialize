use std::path::PathBuf;
use std::process::exit;
use std::time::{Duration, SystemTime};

use clap::{Args, Parser, Subcommand};
use materialize_printer::eta::{estimate, has_live_estimate, read_slice_file};
use materialize_printer::raise::{self, DEFAULT_CLEARANCE_MM};
use materialize_printer::{
    install_crypto_provider, ClientError, FakeOptions, FakePrinter, PrinterClient, PrinterConfig,
    PrinterModel, PrinterStatus, StartOptions,
};
use serde_json::{json, Value};

#[derive(Parser)]
#[command(
    name = "materialize-printer",
    about = "Talk to a Bambu printer on the LAN. Every command prints JSON lines."
)]
struct Cli {
    #[arg(long, env = "PRINTER_HOST")]
    host: Option<String>,
    #[arg(long, env = "PRINTER_SERIAL")]
    serial: Option<String>,
    #[arg(long, env = "PRINTER_MODEL", default_value = "a1")]
    model: String,
    #[arg(long, env = "PRINTER_MQTT_PORT")]
    mqtt_port: Option<u16>,
    #[arg(long, env = "PRINTER_FTP_PORT")]
    ftp_port: Option<u16>,
    #[arg(long, env = "PRINTER_CAMERA_PORT")]
    camera_port: Option<u16>,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Full status, one JSON object.
    Status {
        #[command(flatten)]
        slice: SliceArgs,
    },
    /// Wait for a live finish estimate using read-only status requests.
    #[command(alias = "wait-estimate")]
    Eta {
        #[command(flatten)]
        slice: SliceArgs,
        #[arg(long, default_value_t = 10, value_parser = clap::value_parser!(u64).range(1..))]
        poll_secs: u64,
        #[arg(long, default_value_t = 180)]
        timeout_secs: u64,
    },
    /// Upload a file over FTPS.
    Upload {
        path: PathBuf,
        #[arg(long)]
        name: Option<String>,
    },
    /// Start an uploaded 3MF. This does not check approval. Use the gateway for that.
    Start {
        remote_name: String,
        #[arg(long, default_value_t = 1)]
        plate: u32,
    },
    Pause,
    Stop,
    /// Turn off the nozzle and bed heaters in FINISH, FAILED, IDLE or PAUSE.
    HeatersOff {
        /// Maximum wait for zero targets after sending, in milliseconds.
        #[arg(long)]
        timeout_ms: Option<u64>,
    },
    /// Raise the P1S bed for a finished-part photo.
    #[command(alias = "photo-raise")]
    RaiseBed(RaiseBedArgs),
    /// JPEG on stdout, or a JSON line when --out is set.
    Frame {
        #[arg(long)]
        out: Option<PathBuf>,
    },
    /// Status JSON lines until a state is reached or the timeout fires.
    Watch {
        #[arg(long)]
        until: Option<String>,
        #[arg(long, default_value_t = 600)]
        timeout_secs: u64,
    },
    /// MQTT, FTPS, and camera stand-in. Prints one ready line and runs until interrupted.
    Fake {
        #[arg(long, default_value = "TESTSERIAL")]
        serial: String,
        #[arg(long, default_value = "a1")]
        model: String,
        /// Zero (the default) binds an ephemeral port. Parent flags and these env vars also apply.
        #[arg(long, env = "PRINTER_MQTT_PORT")]
        mqtt_port: Option<u16>,
        #[arg(long, env = "PRINTER_FTP_PORT")]
        ftp_port: Option<u16>,
        #[arg(long, env = "PRINTER_CAMERA_PORT")]
        camera_port: Option<u16>,
    },
}

#[derive(Args)]
struct RaiseBedArgs {
    #[arg(long, allow_negative_numbers = true)]
    part_height_mm: Option<f64>,
    #[arg(long)]
    gcode_3mf: Option<PathBuf>,
    /// Read only this plate (default: use the tallest height across all plates).
    #[arg(long, requires = "gcode_3mf")]
    plate: Option<u32>,
    #[arg(long, default_value_t = DEFAULT_CLEARANCE_MM, allow_negative_numbers = true)]
    clearance_mm: f64,
    /// Park the toolhead after moving Z to the clearance target (default X250 Y250).
    #[arg(long)]
    park: bool,
    /// Override the park X coordinate in mm (0..=256).
    #[arg(long, requires = "park", allow_negative_numbers = true)]
    park_x: Option<f64>,
    /// Override the park Y coordinate in mm (0..=256).
    #[arg(long, requires = "park", allow_negative_numbers = true)]
    park_y: Option<f64>,
    #[arg(long)]
    dry_run: bool,
    #[arg(long)]
    frame_out: Option<PathBuf>,
    #[arg(long, default_value_t = 30)]
    settle_secs: u64,
    /// Seconds between the discarded warm-up frame and the saved frame.
    #[arg(long, default_value_t = 3)]
    frame_warmup_secs: u64,
}

#[derive(Args)]
struct SliceArgs {
    #[arg(long = "gcode-3mf")]
    gcode_3mf: Option<PathBuf>,
    #[arg(long, requires = "gcode_3mf")]
    plate: Option<u32>,
}

#[tokio::main]
async fn main() {
    install_crypto_provider();
    let cli = Cli::parse();
    let command = command_name(&cli.cmd);
    let result = dispatch(cli).await;
    if let Err(err) = result {
        if command == "frame" {
            eprintln!(
                "{}",
                serde_json::json!({"ok": false, "command": "frame", "error": err.to_string()})
            );
            let _ = std::io::Write::flush(&mut std::io::stderr());
        } else {
            emit(serde_json::json!({"ok": false, "command": command, "error": err.to_string()}));
        }
        exit(1);
    }
}

fn command_name(cmd: &Cmd) -> &'static str {
    match cmd {
        Cmd::Status { .. } => "status",
        Cmd::Eta { .. } => "eta",
        Cmd::Upload { .. } => "upload",
        Cmd::Start { .. } => "start",
        Cmd::Pause => "pause",
        Cmd::Stop => "stop",
        Cmd::HeatersOff { .. } => "heaters-off",
        Cmd::RaiseBed(_) => "raise-bed",
        Cmd::Frame { .. } => "frame",
        Cmd::Watch { .. } => "watch",
        Cmd::Fake { .. } => "fake",
    }
}

async fn dispatch(cli: Cli) -> Result<(), materialize_printer::ClientError> {
    let Cli {
        host,
        serial,
        model,
        mqtt_port,
        ftp_port,
        camera_port,
        cmd,
    } = cli;
    match cmd {
        Cmd::Fake {
            serial: fake_serial,
            model: fake_model,
            mqtt_port: fake_mqtt,
            ftp_port: fake_ftp,
            camera_port: fake_camera,
        } => {
            let model = PrinterModel::parse(&fake_model)?;
            let mut opts = FakeOptions::new(fake_serial, "testcode", model);
            opts.mqtt_port = fake_mqtt.or(mqtt_port).unwrap_or(0);
            opts.ftp_port = fake_ftp.or(ftp_port).unwrap_or(0);
            opts.camera_port = fake_camera.or(camera_port).unwrap_or(0);
            let fake = FakePrinter::start(opts).await?;
            let shell = export_block(&fake);
            emit(serde_json::json!({
                "ok": true,
                "event": "ready",
                "host": "127.0.0.1",
                "mqtt_port": fake.mqtt_addr.port(),
                "ftp_port": fake.ftp_addr.port(),
                "camera_port": fake.camera_addr.port(),
                "serial": fake.serial,
                "access_code": fake.access_code,
                "model": fake.model.as_str(),
                "camera": if fake.model.jpeg_camera() { "jpeg" } else { "none" },
                "shell": shell,
                "env": {
                    "PRINTER_HOST": "127.0.0.1",
                    "PRINTER_SERIAL": fake.serial,
                    "PRINTER_ACCESS_CODE": fake.access_code,
                    "PRINTER_MODEL": fake.model.as_str(),
                    "PRINTER_MQTT_PORT": fake.mqtt_addr.port().to_string(),
                    "PRINTER_FTP_PORT": fake.ftp_addr.port().to_string(),
                    "PRINTER_CAMERA_PORT": fake.camera_addr.port().to_string(),
                },
            }));
            tokio::signal::ctrl_c().await.ok();
            Ok(())
        }
        Cmd::Frame { out } => {
            let cfg = cli_config(host, serial, model, mqtt_port, ftp_port, camera_port)?;
            let jpeg = materialize_printer::grab_frame(&cfg).await?;
            if let Some(path) = out {
                std::fs::write(&path, &jpeg)?;
                emit(json!({
                    "ok": true,
                    "command": "frame",
                    "path": path,
                    "bytes": jpeg.len(),
                }));
            } else {
                use std::io::Write;
                let mut stdout = std::io::stdout().lock();
                stdout.write_all(&jpeg)?;
                stdout.flush()?;
            }
            Ok(())
        }
        Cmd::RaiseBed(args) => {
            let mut result = json!({
                "ok": true, "command": "raise-bed", "moved": false,
                "target_z_mm": null, "park": args.park,
            });
            let outcome: Result<(), materialize_printer::ClientError> = async {
                let park = args
                    .park
                    .then(|| {
                        raise::ParkPosition::new(
                            args.park_x.unwrap_or(raise::DEFAULT_PARK_MM),
                            args.park_y.unwrap_or(raise::DEFAULT_PARK_MM),
                        )
                    })
                    .transpose()?;
                let plate_height = args
                    .gcode_3mf
                    .as_deref()
                    .map(|path| raise::read_plate_height_details(path, args.plate))
                    .transpose()?;
                let gcode_height = plate_height.as_ref().map(|height| height.height_mm);
                let plan = raise::plan_for_run(
                    args.dry_run,
                    args.part_height_mm,
                    gcode_height,
                    args.clearance_mm,
                )?;
                let plan = match park {
                    Some(park) => plan.with_park(park),
                    None => plan,
                };
                let source = match (args.part_height_mm, gcode_height) {
                    (Some(_), Some(_)) => "max_of_both",
                    (Some(_), None) => "part-height-mm",
                    (None, Some(_)) => "gcode-3mf",
                    (None, None) => unreachable!(),
                };
                result = json!({
                    "ok": true,
                    "command": "raise-bed",
                    "moved": false,
                    "part_height_mm": plan.part_height_mm,
                    "source": source,
                    "clearance_mm": plan.clearance_mm,
                    "target_z_mm": plan.target_z_mm,
                    "gcode": plan.gcode,
                    "dry_run": args.dry_run,
                    "park": args.park,
                    "state_checked": false,
                });
                if let Some(park) = park {
                    let (x, y) = park.coordinates();
                    result["park_x_mm"] = json!(x);
                    result["park_y_mm"] = json!(y);
                }
                if let Some(measured) = args.part_height_mm {
                    result["measured_part_height_mm"] = json!(measured);
                }
                if let Some(height) = plate_height {
                    result["gcode_part_height_mm"] = json!(height.height_mm);
                    result["height_source_detail"] = json!(height.source_detail);
                    if let Some(warning) = height.warning {
                        result["height_warning"] = json!(warning);
                    }
                    if let [plate] = height.plates_considered.as_slice() {
                        result["plate"] = json!(plate);
                    }
                    result["plates_considered"] = json!(height.plates_considered);
                } else {
                    result["height_source_detail"] = json!("measured");
                }
                if args.dry_run {
                    return Ok(());
                }

                let cfg = cli_config(host, serial, model, mqtt_port, ftp_port, camera_port)?;
                if cfg.model != PrinterModel::P1 {
                    return Err(materialize_printer::ClientError::Message(
                        "raise-bed requires a P1S configured with PRINTER_MODEL=p1".into(),
                    ));
                }
                let client = connect(&cfg).await?;
                let reports = client.subscribe();
                for _ in 0..2 {
                    let status = client.status().await?;
                    let state = status.raw["print"]["gcode_state"]
                        .as_str()
                        .filter(|state| !state.is_empty())
                        .unwrap_or("UNKNOWN");
                    raise::check_status_for_move(state, status.home_flag, args.park)?;
                    // A newer partial report may arrive while pushall waits for an echo.
                    let latest = reports.borrow();
                    if latest.generation > status.generation {
                        raise::check_status_for_move(
                            &latest.gcode_state,
                            latest.home_flag,
                            args.park,
                        )?;
                    }
                }
                result["state_checked"] = json!(true);
                let confirmation = client
                    .send_gcode_lines_with_confirmation(&plan.gcode)
                    .await?;
                result["moved"] = json!(true);
                confirmation.await?;
                if let Some(path) = args.frame_out {
                    tokio::time::sleep(Duration::from_secs(args.settle_secs)).await;
                    let warmup_error = client.frame().await.err().map(|error| error.to_string());
                    if args.frame_warmup_secs > 0 {
                        tokio::time::sleep(Duration::from_secs(args.frame_warmup_secs)).await;
                    }
                    let frame = async {
                        let jpeg = client.frame().await?;
                        std::fs::write(&path, &jpeg)?;
                        Ok::<_, materialize_printer::ClientError>(jpeg.len())
                    }
                    .await;
                    result["frame"] = match &frame {
                        Ok(bytes) => json!({
                            "path": path,
                            "bytes": bytes,
                            "warmup_frames": u32::from(warmup_error.is_none()),
                        }),
                        Err(error) => json!({ "error": error.to_string() }),
                    };
                    if let Some(error) = warmup_error {
                        result["frame"]["warmup_error"] = json!(error);
                    }
                    frame?;
                }
                result["gcode_state"] = json!(reports.borrow().gcode_state);
                Ok(())
            }
            .await;
            if let Err(error) = outcome {
                result["ok"] = json!(false);
                result["error"] = json!(error.to_string());
                emit(result);
                exit(1);
            }
            emit(result);
            Ok(())
        }
        other => {
            let cfg = cli_config(host, serial, model, mqtt_port, ftp_port, camera_port)?;
            let client = connect(&cfg).await?;
            match other {
                Cmd::Status { slice } => {
                    emit(status_json(client.status().await?, "status", slice)?);
                }
                Cmd::Eta {
                    slice,
                    poll_secs,
                    timeout_secs,
                } => {
                    let (status, polls) = poll_eta(&client, poll_secs, timeout_secs).await?;
                    let mut value = status_json(status, "eta", slice)?;
                    value["polls"] = json!(polls);
                    emit(value);
                }
                Cmd::Upload { path, name } => {
                    let remote = name.unwrap_or_else(|| {
                        path.file_name()
                            .and_then(|text| text.to_str())
                            .unwrap_or("job.gcode.3mf")
                            .to_string()
                    });
                    let bytes = std::fs::metadata(&path)?.len();
                    client.upload_path(&remote, &path).await?;
                    emit(json!({
                        "ok": true,
                        "command": "upload",
                        "remote_name": remote,
                        "bytes": bytes,
                    }));
                }
                Cmd::Start { remote_name, plate } => {
                    let mut opts = StartOptions::new(remote_name.clone());
                    opts.plate = plate;
                    client.start(opts).await?;
                    emit(json!({
                        "ok": true,
                        "command": "start",
                        "remote_name": remote_name,
                    }));
                }
                Cmd::Pause => {
                    client.pause().await?;
                    emit(json!({"ok": true, "command": "pause"}));
                }
                Cmd::Stop => {
                    client.stop().await?;
                    emit(json!({"ok": true, "command": "stop"}));
                }
                Cmd::HeatersOff { timeout_ms } => {
                    let status = match timeout_ms {
                        Some(ms) => {
                            client
                                .heaters_off_with_timeout(Duration::from_millis(ms))
                                .await?
                        }
                        None => client.heaters_off().await?,
                    };
                    emit(json!({
                        "ok": true,
                        "command": "heaters-off",
                        "nozzle_target_temper": status.nozzle_target_temper,
                        "bed_target_temper": status.bed_target_temper,
                    }));
                }
                Cmd::Watch {
                    until,
                    timeout_secs,
                } => {
                    watch(&client, until, timeout_secs).await?;
                }
                Cmd::Fake { .. } | Cmd::Frame { .. } | Cmd::RaiseBed(_) => unreachable!(),
            }
            Ok(())
        }
    }
}

fn cli_config(
    host: Option<String>,
    serial: Option<String>,
    model: String,
    mqtt_port: Option<u16>,
    ftp_port: Option<u16>,
    camera_port: Option<u16>,
) -> Result<PrinterConfig, materialize_printer::ClientError> {
    let host = host.ok_or_else(|| {
        materialize_printer::ClientError::Message("set --host or PRINTER_HOST".into())
    })?;
    let serial = serial.ok_or_else(|| {
        materialize_printer::ClientError::Message("set --serial or PRINTER_SERIAL".into())
    })?;
    if serial.trim().is_empty() {
        return Err(materialize_printer::ClientError::Message(
            "PRINTER_SERIAL must not be empty".into(),
        ));
    }
    let access_code = std::env::var("PRINTER_ACCESS_CODE")
        .ok()
        .filter(|code| !code.is_empty())
        .ok_or_else(|| {
            materialize_printer::ClientError::Message("set PRINTER_ACCESS_CODE".into())
        })?;
    let model = PrinterModel::parse(&model)?;
    let mut cfg = PrinterConfig::new(host, serial, access_code, model);
    if let Some(port) = mqtt_port {
        cfg.mqtt_port = port;
    }
    if let Some(port) = ftp_port {
        cfg.ftp_port = port;
    }
    if let Some(port) = camera_port {
        cfg.camera_port = port;
    }
    cfg.ca_file = std::env::var_os("PRINTER_CA_FILE").map(Into::into);
    Ok(cfg)
}

async fn connect(cfg: &PrinterConfig) -> Result<PrinterClient, materialize_printer::ClientError> {
    PrinterClient::connect(cfg.clone()).await
}

async fn poll_eta(
    client: &PrinterClient,
    poll_secs: u64,
    timeout_secs: u64,
) -> Result<(PrinterStatus, u64), ClientError> {
    let started = tokio::time::Instant::now();
    let budget = Duration::from_secs(timeout_secs);
    let interval = Duration::from_secs(poll_secs);
    // A zero timeout requests one immediate sample without waiting for an ETA.
    let mut status = if budget.is_zero() {
        client.status().await?
    } else {
        tokio::time::timeout(budget, client.status())
            .await
            .map_err(|_| ClientError::Timeout)??
    };
    let mut polls = 1;
    while !has_live_estimate(&status) && !status.is_terminal() {
        let remaining = budget.saturating_sub(started.elapsed());
        if remaining <= interval {
            tokio::time::sleep(remaining).await;
            break;
        }
        tokio::time::sleep(interval).await;
        let remaining = budget.saturating_sub(started.elapsed());
        if remaining.is_zero() {
            break;
        }
        polls += 1;
        match tokio::time::timeout(remaining, client.status()).await {
            Ok(result) => status = result?,
            Err(_) => break,
        }
    }
    Ok((status, polls))
}

fn status_json(
    status: PrinterStatus,
    command: &str,
    slice: SliceArgs,
) -> Result<Value, ClientError> {
    // A bad or missing --gcode-3mf never hides the printer status: report it as a warning.
    let mut warning = None;
    let slice_seconds = match slice.gcode_3mf {
        Some(path) => match read_slice_file(&path, slice.plate) {
            Ok(seconds) => Some(seconds),
            Err(error) => {
                warning = Some(error.to_string());
                None
            }
        },
        None => None,
    };
    let estimate = estimate(&status, SystemTime::now(), slice_seconds);
    let mut value = serde_json::to_value(status).unwrap_or(json!({}));
    if let (Some(value), Value::Object(estimate)) = (
        value.as_object_mut(),
        serde_json::to_value(estimate).unwrap_or(json!({})),
    ) {
        value.extend(estimate);
    }
    if let Some(error) = warning {
        value["warning"] = json!(error);
    }
    value["ok"] = json!(true);
    value["command"] = json!(command);
    Ok(value)
}

async fn watch(
    client: &PrinterClient,
    until: Option<String>,
    timeout_secs: u64,
) -> Result<(), materialize_printer::ClientError> {
    let mut rx = client.subscribe();
    let deadline = tokio::time::Instant::now() + Duration::from_secs(timeout_secs);
    loop {
        let snap = rx.borrow().clone();
        emit(status_json(
            snap.clone(),
            "watch",
            SliceArgs {
                gcode_3mf: None,
                plate: None,
            },
        )?);
        if until
            .as_ref()
            .map(|want| snap.gcode_state.eq_ignore_ascii_case(want))
            .unwrap_or(false)
        {
            return Ok(());
        }
        tokio::select! {
            _ = tokio::signal::ctrl_c() => return Ok(()),
            changed = rx.changed() => {
                if changed.is_err() {
                    return Ok(());
                }
            }
            _ = tokio::time::sleep_until(deadline) => {
                return Err(materialize_printer::ClientError::Timeout);
            }
        }
    }
}

fn export_block(fake: &FakePrinter) -> String {
    let pairs = [
        ("PRINTER_HOST", "127.0.0.1".to_string()),
        ("PRINTER_SERIAL", fake.serial.clone()),
        ("PRINTER_ACCESS_CODE", fake.access_code.clone()),
        ("PRINTER_MODEL", fake.model.as_str().to_string()),
        ("PRINTER_MQTT_PORT", fake.mqtt_addr.port().to_string()),
        ("PRINTER_FTP_PORT", fake.ftp_addr.port().to_string()),
        ("PRINTER_CAMERA_PORT", fake.camera_addr.port().to_string()),
    ];
    pairs
        .into_iter()
        .map(|(key, value)| format!("export {key}={}", shell_single(&value)))
        .collect::<Vec<_>>()
        .join("\n")
}

fn shell_single(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\\''"))
}

fn emit(value: Value) {
    use std::io::Write;
    println!(
        "{}",
        serde_json::to_string(&value).unwrap_or_else(|_| "{}".into())
    );
    let _ = std::io::stdout().flush();
}
