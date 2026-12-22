use materialize_printer::{FakeOptions, FakePrinter, PrinterModel};
use serde_json::{json, Value};
use tokio::process::Command;

async fn run(state: &str, configure: impl FnOnce(&mut FakeOptions)) -> (FakePrinter, bool, Value) {
    materialize_printer::install_crypto_provider();
    let mut opts = FakeOptions::new("TESTSERIAL", "testcode", PrinterModel::P1);
    opts.gcode_state = state.into();
    configure(&mut opts);
    let fake = FakePrinter::start(opts).await.unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_materialize-printer"))
        .env_clear()
        .kill_on_drop(true)
        .env("PRINTER_HOST", "127.0.0.1")
        .env("PRINTER_SERIAL", &fake.serial)
        .env("PRINTER_ACCESS_CODE", &fake.access_code)
        .env("PRINTER_MODEL", "p1")
        .env("PRINTER_MQTT_PORT", fake.mqtt_addr.port().to_string())
        .args(["heaters-off", "--timeout-ms", "300"])
        .output()
        .await
        .unwrap();
    let json = serde_json::from_slice(&output.stdout).unwrap_or_else(|err| {
        panic!(
            "{err}; stdout: {}; stderr: {}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        )
    });
    (fake, output.status.success(), json)
}

#[tokio::test]
async fn allowed_states_send_both_lines_and_report_new_targets() {
    for state in ["FINISH", "FAILED", "idle", "PAUSE"] {
        let (fake, success, result) = run(state, |_| {}).await;
        assert!(success, "{result}");
        assert_eq!(fake.received_gcode(), ["M104 S0\nM140 S0\n"]);
        assert_eq!(
            result,
            json!({
                "ok": true,
                "command": "heaters-off",
                "nozzle_target_temper": 0.0,
                "bed_target_temper": 0.0,
            })
        );
    }
}

#[tokio::test]
async fn other_states_refuse_without_sending_gcode() {
    for (state, label) in [
        ("RUNNING", "RUNNING"),
        ("PREPARE", "PREPARE"),
        ("UNKNOWN", "UNKNOWN"),
        ("", "missing"),
    ] {
        let (fake, success, result) = run(state, |_| {}).await;
        assert!(!success, "{result}");
        assert!(fake.received_gcode().is_empty());
        assert_eq!(
            result,
            json!({
                "ok": false,
                "command": "heaters-off",
                "error": format!("heaters-off requires FINISH, FAILED, IDLE or PAUSE (gcode_state: {label})"),
            })
        );
    }
}

#[tokio::test]
async fn rejected_command_fails_before_timeout() {
    let (fake, success, result) = run("IDLE", |opts| opts.reject_gcode = true).await;
    assert_eq!(fake.received_gcode().len(), 1);
    assert!(!success, "{result}");
    assert_eq!(result["ok"], false);
    assert!(result["error"]
        .as_str()
        .unwrap()
        .contains("refused heaters-off: HMS"));
}

#[tokio::test]
async fn stale_targets_then_partial_updates_confirm_both() {
    let (_, success, result) = run("IDLE", |opts| {
        opts.gcode_reports = Some(vec![
            json!({"print":{"nozzle_target_temper":210, "bed_target_temper":60}}),
            json!({"print":{"nozzle_target_temper":0}}),
            json!({"print":{"bed_target_temper":0}}),
        ]);
    })
    .await;
    assert!(success, "{result}");
    assert_eq!(result["ok"], true);
    assert_eq!(result["nozzle_target_temper"], 0.0);
    assert_eq!(result["bed_target_temper"], 0.0);
}

async fn assert_unconfirmed(reports: Vec<Value>) {
    let (fake, success, result) = run("IDLE", |opts| opts.gcode_reports = Some(reports)).await;
    assert_eq!(fake.received_gcode().len(), 1);
    assert!(!success, "{result}");
    assert_eq!(result["ok"], false);
    assert!(result["error"]
        .as_str()
        .unwrap()
        .contains("heaters-off timed out"));
}

#[tokio::test]
async fn missing_target_does_not_confirm() {
    assert_unconfirmed(vec![json!({"print":{"nozzle_target_temper":0}})]).await;
}

#[tokio::test]
async fn silence_times_out() {
    assert_unconfirmed(vec![]).await;
}

#[tokio::test]
async fn nonzero_target_times_out() {
    assert_unconfirmed(vec![
        json!({"print":{"nozzle_target_temper":0,"bed_target_temper":60}}),
    ])
    .await;
}
