use std::io::Write;
use std::path::PathBuf;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use materialize_printer::{
    FakeOptions, FakePrinter, PrinterClient, PrinterConfig, PrinterModel, StartOptions,
};
use serde_json::Value;
use tokio::process::Command;

struct SliceFixture(PathBuf);

impl SliceFixture {
    fn new() -> Self {
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path =
            std::env::temp_dir().join(format!("eta-{}-{stamp}.gcode.3mf", std::process::id()));
        let file = std::fs::File::options()
            .write(true)
            .create_new(true)
            .open(&path)
            .unwrap();
        let mut writer = zip::ZipWriter::new(file);
        writer
            .start_file(
                "Metadata/plate_1.gcode",
                zip::write::SimpleFileOptions::default(),
            )
            .unwrap();
        writer
            .write_all(b"; estimated printing time (normal mode) = 1h 2m 3s\n")
            .unwrap();
        writer.finish().unwrap();
        Self(path)
    }
}

impl Drop for SliceFixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

async fn run_cli(fake: &FakePrinter, args: &[&str]) -> (bool, Value) {
    let output = tokio::time::timeout(
        Duration::from_secs(5),
        Command::new(env!("CARGO_BIN_EXE_materialize-printer"))
            .env_clear()
            .env("PRINTER_HOST", "127.0.0.1")
            .env("PRINTER_MODEL", "p1")
            .env("PRINTER_SERIAL", &fake.serial)
            .env("PRINTER_ACCESS_CODE", &fake.access_code)
            .env("PRINTER_MQTT_PORT", fake.mqtt_addr.port().to_string())
            .kill_on_drop(true)
            .args(args)
            .output(),
    )
    .await
    .expect("CLI returns promptly")
    .expect("run CLI");
    let value = serde_json::from_slice(&output.stdout).unwrap_or_else(|err| {
        panic!(
            "invalid JSON: {err}; stderr: {}",
            String::from_utf8_lossy(&output.stderr)
        )
    });
    (output.status.success(), value)
}

#[tokio::test]
async fn status_and_eta_report_live_remaining_time() {
    let mut options = FakeOptions::new("ETATEST", "testcode", PrinterModel::P1);
    options.finish_delay = Duration::from_secs(60);
    let fake = FakePrinter::start(options).await.unwrap();
    let slice = SliceFixture::new();
    let path = slice.0.to_str().unwrap();

    let (ok, idle) = run_cli(
        &fake,
        &[
            "eta",
            "--timeout-secs",
            "0",
            "--gcode-3mf",
            path,
            "--plate",
            "2",
        ],
    )
    .await;
    // A bad --gcode-3mf is a warning, not a failure: the printer status is still reported.
    assert!(ok, "{idle}");
    assert_eq!(idle["ok"], true);
    assert_eq!(idle["gcode_state"], "IDLE");
    assert!(idle["next_step"].is_string());
    assert!(idle["warning"]
        .as_str()
        .unwrap()
        .contains("unknown plate 2"));

    let mut config = PrinterConfig::new("127.0.0.1", &fake.serial, &fake.access_code, fake.model);
    config.mqtt_port = fake.mqtt_addr.port();
    let client = PrinterClient::connect(config).await.unwrap();
    client
        .start(StartOptions::new("eta.gcode.3mf"))
        .await
        .unwrap();

    let (ok, status) = run_cli(&fake, &["status"]).await;
    assert!(ok, "{status}");
    assert_eq!(status["command"], "status");
    let (ok, eta) = run_cli(&fake, &["eta", "--gcode-3mf", path, "--plate", "1"]).await;
    assert!(ok, "{eta}");
    assert_eq!(eta["command"], "eta");
    assert_eq!(eta["polls"], 1);
    assert!(eta.get("warning").is_none());

    for value in [&status, &eta] {
        assert_eq!(value["ok"], true);
        assert_eq!(value["gcode_state"], "RUNNING");
        assert_eq!(value["remaining_minutes"], 12);
        assert_eq!(value["remaining_seconds"], 720);
        assert_eq!(value["estimate_source"], "live");
        assert!(value["estimated_finish_at"].is_string());
        assert!(value["check_at"].is_string());
        println!("{value}");
    }

    let (ok, live) = run_cli(
        &fake,
        &["wait-estimate", "--gcode-3mf", path, "--plate", "2"],
    )
    .await;
    assert!(ok, "{live}");
    assert_eq!(live["command"], "eta");
    assert_eq!(live["estimate_source"], "live");
    assert!(live["warning"]
        .as_str()
        .unwrap()
        .contains("unknown plate 2"));
}

async fn fake_in_state(state: &str) -> FakePrinter {
    materialize_printer::install_crypto_provider();
    let mut options = FakeOptions::new("ETATEST", "testcode", PrinterModel::P1);
    options.gcode_state = state.into();
    FakePrinter::start(options).await.unwrap()
}

#[tokio::test]
async fn bad_slice_file_keeps_terminal_status_and_adds_warning() {
    let fake = fake_in_state("FINISH").await;
    for args in [
        vec![
            "eta",
            "--timeout-secs",
            "1",
            "--gcode-3mf",
            "/nonexistent.gcode.3mf",
        ],
        vec!["status", "--gcode-3mf", "/nonexistent.gcode.3mf"],
    ] {
        let (ok, value) = run_cli(&fake, &args).await;
        assert!(ok, "{value}");
        assert_eq!(value["ok"], true);
        assert_eq!(value["gcode_state"], "FINISH");
        assert!(value["next_step"].as_str().unwrap().contains("raise-bed"));
        assert!(!value["next_step"]
            .as_str()
            .unwrap()
            .contains("if available"));
        assert!(value["warning"]
            .as_str()
            .unwrap()
            .contains("/nonexistent.gcode.3mf"));
        assert_eq!(value["estimate_source"], "none");
    }
}

const PLATE05: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../printer/tests/fixtures/plate05_orca_excerpt.gcode.3mf"
);

#[tokio::test]
async fn slice_fallback_reports_consistent_remaining_minutes() {
    let fake = fake_in_state("PREPARE").await;
    let (ok, value) = run_cli(
        &fake,
        &["eta", "--timeout-secs", "1", "--gcode-3mf", PLATE05],
    )
    .await;
    assert!(ok, "{value}");
    assert_eq!(value["gcode_state"], "PREPARE");
    assert_eq!(value["estimate_source"], "slice");
    let seconds = value["remaining_seconds"].as_i64().unwrap();
    assert!(seconds > 0, "{value}");
    assert_eq!(
        value["remaining_minutes"].as_i64().unwrap(),
        (seconds + 59) / 60
    );
    assert!(value.get("warning").is_none());
    println!("{value}");
}
