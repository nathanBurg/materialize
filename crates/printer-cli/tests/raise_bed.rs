use std::process::Output;

use materialize_printer::{FakeOptions, FakePrinter, PrinterModel};
use serde_json::Value;
use tokio::process::Command;

const FIXTURE: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../printer/tests/fixtures/plate05_orca_excerpt.gcode.3mf"
);

fn cli() -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_materialize-printer"));
    command.env_clear().kill_on_drop(true);
    command
}

fn parse_output(output: &Output) -> Value {
    serde_json::from_slice(&output.stdout).unwrap_or_else(|err| {
        panic!(
            "{err}; stdout: {}; stderr: {}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        )
    })
}

async fn fake_command(
    state: &str,
    flag: Option<i64>,
    reject_gcode: bool,
) -> (FakePrinter, Command) {
    let mut opts = FakeOptions::new("TESTSERIAL", "testcode", PrinterModel::P1);
    opts.gcode_state = state.into();
    opts.home_flag = flag;
    opts.reject_gcode = reject_gcode;
    fake_command_with_options(opts).await
}

async fn fake_command_with_options(opts: FakeOptions) -> (FakePrinter, Command) {
    materialize_printer::install_crypto_provider();
    let fake = FakePrinter::start(opts).await.unwrap();
    let mut command = cli();
    command
        .env("PRINTER_HOST", "127.0.0.1")
        .env("PRINTER_SERIAL", &fake.serial)
        .env("PRINTER_ACCESS_CODE", &fake.access_code)
        .env("PRINTER_MODEL", "p1")
        .env("PRINTER_MQTT_PORT", fake.mqtt_addr.port().to_string())
        .env("PRINTER_CAMERA_PORT", fake.camera_addr.port().to_string())
        .args([
            "raise-bed",
            "--gcode-3mf",
            FIXTURE,
            "--part-height-mm",
            "12.5",
        ]);
    (fake, command)
}

#[tokio::test]
async fn refuses_active_and_unknown_states_without_sending_gcode() {
    for state in [
        "RUNNING", "PAUSE", "PREPARE", "SLICING", "INIT", "UNKNOWN", "OTHER",
    ] {
        let (fake, mut command) = fake_command(state, Some(4), false).await;
        let output = command.output().await.unwrap();
        let result = parse_output(&output);
        assert!(!output.status.success(), "{result}");
        assert_eq!(result["command"], "raise-bed");
        assert_eq!(result["ok"], false);
        assert!(result["error"].as_str().unwrap().contains(state));
        assert_eq!(result["moved"], false);
        assert_eq!(result["target_z_mm"], 32.5);
        assert!(fake.received_gcode().is_empty());
    }
}

#[tokio::test]
async fn refuses_missing_or_unset_z_homing_flag_without_sending_gcode() {
    for flag in [None, Some(3)] {
        let (fake, mut command) = fake_command("FINISH", flag, false).await;
        let output = command.output().await.unwrap();
        let result = parse_output(&output);
        assert!(!output.status.success(), "{result}");
        assert!(result["error"].as_str().unwrap().contains("Z axis"));
        assert_eq!(result["moved"], false);
        assert_eq!(result["target_z_mm"], 32.5);
        assert!(fake.received_gcode().is_empty());
    }
}

#[tokio::test]
async fn homed_terminal_states_send_exact_gcode() {
    for state in ["FINISH", "idle", "FAILED"] {
        let (fake, mut command) = fake_command(state, Some(4), false).await;
        let output = command.output().await.unwrap();
        let result = parse_output(&output);
        assert!(output.status.success(), "{result}");
        assert_eq!(result["ok"], true);
        assert_eq!(result["moved"], true);
        assert_eq!(result["target_z_mm"], 32.5);
        assert_eq!(result["gcode_state"], state);
        assert_eq!(result["state_checked"], true);
        assert_eq!(result["park"], false);
        assert!(result.get("park_x_mm").is_none());
        assert!(result.get("park_y_mm").is_none());
        assert_eq!(fake.received_gcode(), ["G90\nG1 Z32.50 F600\nM400\n"]);
    }
}

#[tokio::test]
async fn homed_terminal_states_raise_before_parking() {
    for state in ["FINISH", "FAILED", "IDLE"] {
        let (fake, mut command) = fake_command(state, Some(7), false).await;
        let output = command
            .args(["--park", "--clearance-mm", "10"])
            .output()
            .await
            .unwrap();
        let result = parse_output(&output);
        assert!(output.status.success(), "{result}");
        assert_eq!(result["gcode_state"], state);
        assert_eq!(result["park"], true);
        assert_eq!(result["park_x_mm"], 250.0);
        assert_eq!(result["park_y_mm"], 250.0);
        assert_eq!(
            fake.received_gcode(),
            ["G90\nG1 Z22.50 F600\nG1 X250 Y250 F6000\nM400\n"]
        );
    }
}

#[tokio::test]
async fn refuses_parking_with_unhomed_xy_without_sending_gcode() {
    for (flag, axes) in [
        (Some(4), "X and Y axes"),
        (Some(5), "Y axis"),
        (Some(6), "X axis"),
    ] {
        let (fake, mut command) = fake_command("FINISH", flag, false).await;
        let output = command.arg("--park").output().await.unwrap();
        let result = parse_output(&output);
        assert!(!output.status.success(), "{result}");
        assert_eq!(result["moved"], false);
        let error = result["error"].as_str().unwrap();
        assert!(
            error.contains(axes) && error.contains("will not send G28"),
            "{error}"
        );
        assert!(fake.received_gcode().is_empty());
    }
}

#[tokio::test]
async fn invalid_park_coordinates_fail_before_printer_configuration() {
    for (flag, value) in [
        ("--park-x", "-1"),
        ("--park-x", "257"),
        ("--park-x", "NaN"),
        ("--park-y", "257"),
    ] {
        let output = cli()
            .args(["raise-bed", "--gcode-3mf", FIXTURE, "--park", flag, value])
            .output()
            .await
            .unwrap();
        let result = parse_output(&output);
        assert!(!output.status.success(), "{result}");
        assert_eq!(result["moved"], false);
        assert_eq!(
            result["error"],
            format!("{flag} must be finite and within 0..=256 mm")
        );
    }
}

#[tokio::test]
async fn park_overrides_require_park_and_dry_run_needs_no_credentials() {
    for flag in ["--park-x", "--park-y"] {
        let output = cli()
            .args([
                "raise-bed",
                "--part-height-mm",
                "12.5",
                "--dry-run",
                flag,
                "5",
            ])
            .output()
            .await
            .unwrap();
        assert!(!output.status.success());
        assert!(String::from_utf8_lossy(&output.stderr).contains("--park"));
    }
    let output = cli()
        .args([
            "raise-bed",
            "--part-height-mm",
            "12.5",
            "--dry-run",
            "--park",
            "--park-x",
            "0",
            "--park-y",
            "255.126",
        ])
        .output()
        .await
        .unwrap();
    let result = parse_output(&output);
    assert!(output.status.success(), "{result}");
    assert_eq!(result["park_x_mm"], 0.0);
    assert_eq!(result["park_y_mm"], 255.13);
    assert_eq!(
        result["gcode"],
        serde_json::json!(["G90", "G1 Z32.50 F600", "G1 X0 Y255.13 F6000", "M400"])
    );
}

#[tokio::test]
async fn writes_p1_camera_frame() {
    let (fake, command) = fake_command("FINISH", Some(7), false).await;
    assert_fresh_camera_frame(fake, command).await;
}

#[tokio::test]
async fn discards_stale_first_p1_camera_frame() {
    let mut opts = FakeOptions::new("TESTSERIAL", "testcode", PrinterModel::P1);
    opts.gcode_state = "FINISH".into();
    opts.home_flag = Some(7);
    opts.camera_stale_frames = 1;
    let (fake, command) = fake_command_with_options(opts).await;
    assert_fresh_camera_frame(fake, command).await;
}

async fn assert_fresh_camera_frame(fake: FakePrinter, mut command: Command) {
    let path = std::env::temp_dir().join(format!(
        "materialize-raise-{}-{}.jpg",
        std::process::id(),
        fake.camera_addr.port()
    ));
    let output = command
        .args([
            "--park",
            "--settle-secs",
            "0",
            "--frame-warmup-secs",
            "0",
            "--frame-out",
        ])
        .arg(&path)
        .output()
        .await
        .unwrap();
    let result = parse_output(&output);
    assert!(output.status.success(), "{result}");
    let bytes = std::fs::read(&path).unwrap();
    std::fs::remove_file(&path).unwrap();
    assert_eq!(bytes, include_bytes!("../../printer/src/testdata_tiny.jpg"));
    assert_eq!(result["frame"]["warmup_frames"], 1);
    assert!(result["frame"].get("warmup_error").is_none());
    assert_eq!(fake.camera_connections(), 2);
    assert_eq!(
        result["gcode"],
        serde_json::json!(["G90", "G1 Z32.50 F600", "G1 X250 Y250 F6000", "M400"])
    );
    assert_eq!(
        fake.received_gcode(),
        ["G90\nG1 Z32.50 F600\nG1 X250 Y250 F6000\nM400\n"]
    );
    assert_eq!(result["frame"]["bytes"], bytes.len());
    assert_eq!(result["frame"]["path"], path.to_str().unwrap());
}

#[tokio::test]
async fn validates_inputs_before_requiring_printer_configuration() {
    let output = cli()
        .args(["raise-bed", "--part-height-mm", "12.5"])
        .output()
        .await
        .unwrap();
    let result = parse_output(&output);
    assert!(!output.status.success(), "{result}");
    assert_eq!(result["moved"], false);
    assert!(result["error"]
        .as_str()
        .unwrap()
        .contains("live raise-bed requires --gcode-3mf"));

    let output = cli()
        .args(["photo-raise", "--part-height-mm", "12.5", "--dry-run"])
        .output()
        .await
        .unwrap();
    let result = parse_output(&output);
    assert!(output.status.success(), "{result}");
    assert_eq!(result["command"], "raise-bed");
    assert_eq!(result["dry_run"], true);
    assert_eq!(result["moved"], false);
    assert_eq!(result["state_checked"], false);
    assert_eq!(result["target_z_mm"], 32.5);
}

#[tokio::test]
async fn dry_run_from_orca_excerpt() {
    for selection in [&[][..], &["--plate", "1"][..]] {
        let output = cli()
            .args(["raise-bed", "--gcode-3mf", FIXTURE, "--dry-run"])
            .args(selection)
            .output()
            .await
            .unwrap();
        let result = parse_output(&output);
        assert!(output.status.success(), "{result}");
        assert_eq!(result["moved"], false);
        assert_eq!(result["target_z_mm"], 27.0);
        assert_eq!(result["gcode"][1], "G1 Z27.00 F600");
        assert_eq!(result["plates_considered"], serde_json::json!([1]));
    }
}

#[tokio::test]
async fn frame_warmup_leaves_dry_run_output_unchanged() {
    let dry_run = || {
        let mut command = cli();
        command.args(["raise-bed", "--gcode-3mf", FIXTURE, "--park", "--dry-run"]);
        command
    };
    let baseline = dry_run().output().await.unwrap();
    let with_frame = dry_run()
        .args([
            "--settle-secs",
            "0",
            "--frame-warmup-secs",
            "0",
            "--frame-out",
            "unused.jpg",
        ])
        .output()
        .await
        .unwrap();
    assert!(baseline.status.success());
    assert!(with_frame.status.success());
    assert_eq!(parse_output(&baseline), parse_output(&with_frame));
}

#[tokio::test]
async fn reports_printer_rejection_after_publish() {
    let (fake, mut command) = fake_command("FINISH", Some(4), true).await;
    let output = command.output().await.unwrap();
    let result = parse_output(&output);
    assert!(!output.status.success(), "{result}");
    assert_eq!(result["ok"], false);
    assert_eq!(result["moved"], true);
    assert_eq!(result["target_z_mm"], 32.5);
    assert_eq!(fake.received_gcode().len(), 1);
    let error = result["error"].as_str().unwrap();
    assert!(error.contains("0500-0500-0001-0007"));
    assert!(error.contains("enable LAN Only Mode and Developer Mode on the printer"));
}

#[tokio::test]
async fn reports_camera_failure_after_publish() {
    let (fake, mut command) = fake_command("FINISH", Some(4), false).await;
    let listener = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
    let closed_port = listener.local_addr().unwrap().port();
    drop(listener);
    let output = command
        .env("PRINTER_CAMERA_PORT", closed_port.to_string())
        .args([
            "--settle-secs",
            "0",
            "--frame-warmup-secs",
            "0",
            "--frame-out",
            "unused.jpg",
        ])
        .output()
        .await
        .unwrap();
    let result = parse_output(&output);
    assert!(!output.status.success(), "{result}");
    assert_eq!(result["ok"], false);
    assert_eq!(result["moved"], true);
    assert_eq!(result["target_z_mm"], 32.5);
    assert!(result["frame"]["error"].is_string());
    assert!(result["frame"]["warmup_error"].is_string());
    assert_eq!(fake.received_gcode().len(), 1);
}
