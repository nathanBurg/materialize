use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Debug, thiserror::Error)]
pub enum ClientError {
    #[error("mqtt: {0}")]
    Mqtt(String),
    #[error("ftp: {0}")]
    Ftp(String),
    #[error("camera: {0}")]
    Camera(String),
    #[error("tls: {0}")]
    Tls(String),
    #[error("{0}")]
    Message(String),
    #[error("timed out waiting for the printer")]
    Timeout,
    #[error(transparent)]
    Io(#[from] std::io::Error),
}

#[derive(Debug, Clone)]
pub struct StartOptions {
    pub remote_name: String,
    pub plate: u32,
    pub use_ams: bool,
    pub ams_mapping: Option<Vec<i32>>,
    pub bed_leveling: bool,
    pub flow_cali: bool,
    pub vibration_cali: bool,
    pub timelapse: bool,
}

impl StartOptions {
    pub fn new(remote_name: impl Into<String>) -> Self {
        Self {
            remote_name: remote_name.into(),
            plate: 1,
            use_ams: false,
            ams_mapping: None,
            bed_leveling: true,
            flow_cali: false,
            vibration_cali: false,
            timelapse: false,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HmsEntry {
    pub attr: u32,
    pub code: u32,
}

impl HmsEntry {
    pub(crate) fn formatted_code(&self) -> String {
        format!(
            "{:04X}-{:04X}-{:04X}-{:04X}",
            self.attr >> 16,
            self.attr & 0xffff,
            self.code >> 16,
            self.code & 0xffff
        )
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PrinterStatus {
    pub generation: u64,
    pub gcode_state: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub home_flag: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub percent: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub remaining_minutes: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub remaining_seconds: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub subtask_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub nozzle_temp: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bed_temp: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub nozzle_target_temper: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bed_target_temper: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub print_error: Option<i64>,
    #[serde(default)]
    pub hms: Vec<HmsEntry>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mc_print_stage: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub wifi_signal: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub firmware: Option<String>,
    pub raw: Value,
}

impl PrinterStatus {
    pub fn unknown() -> Self {
        Self {
            generation: 0,
            gcode_state: "UNKNOWN".into(),
            home_flag: None,
            percent: None,
            remaining_minutes: None,
            remaining_seconds: None,
            subtask_name: None,
            nozzle_temp: None,
            bed_temp: None,
            nozzle_target_temper: None,
            bed_target_temper: None,
            print_error: None,
            hms: Vec::new(),
            mc_print_stage: None,
            wifi_signal: None,
            firmware: None,
            raw: json!({}),
        }
    }

    pub fn is_terminal(&self) -> bool {
        matches!(
            self.gcode_state.to_ascii_uppercase().as_str(),
            "FINISH" | "FAILED"
        )
    }
}

pub fn report_topic(serial: &str) -> String {
    format!("device/{serial}/report")
}

pub fn request_topic(serial: &str) -> String {
    format!("device/{serial}/request")
}

pub fn pushall_body(seq: &str) -> Value {
    json!({
        "pushing": {
            "sequence_id": seq,
            "command": "pushall"
        }
    })
}

pub fn version_body(seq: &str) -> Value {
    json!({
        "info": {
            "sequence_id": seq,
            "command": "get_version"
        }
    })
}

pub fn simple_print_command(seq: &str, command: &str) -> Value {
    json!({
        "print": {
            "sequence_id": seq,
            "command": command,
            "param": ""
        }
    })
}

pub fn gcode_line_body(seq: &str, lines: &[String]) -> Value {
    let mut body = simple_print_command(seq, "gcode_line");
    body["print"]["param"] = json!(lines.join("\n") + "\n");
    body
}

/// Local print of an uploaded 3MF. `url` uses three slashes (`ftp:///name`).
/// `bed_type` stays `auto` because the plate is already chosen in the slice.
/// Both `bed_levelling` and `bed_leveling` are sent: firmware builds disagree
/// on the spelling.
pub fn project_file_body(seq: &str, opts: &StartOptions) -> Value {
    let name = &opts.remote_name;
    let mapping = if opts.use_ams {
        let slots = opts
            .ams_mapping
            .clone()
            .unwrap_or_else(|| vec![0, -1, -1, -1, -1]);
        Value::from(slots)
    } else {
        Value::String(String::new())
    };
    json!({
        "print": {
            "sequence_id": seq,
            "command": "project_file",
            "param": format!("Metadata/plate_{}.gcode", opts.plate),
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "subtask_name": name,
            "file": name,
            "url": format!("ftp:///{name}"),
            "md5": "",
            "timelapse": opts.timelapse,
            "bed_type": "auto",
            "bed_levelling": opts.bed_leveling,
            "bed_leveling": opts.bed_leveling,
            "flow_cali": opts.flow_cali,
            "vibration_cali": opts.vibration_cali,
            "layer_inspect": false,
            "use_ams": opts.use_ams,
            "ams_mapping": mapping
        }
    })
}

pub fn camera_auth_packet(user: &str, password: &str) -> Result<[u8; 80], ClientError> {
    if user.len() > 32 || password.len() > 32 {
        return Err(ClientError::Camera(
            "camera user or password is longer than 32 bytes".into(),
        ));
    }
    let mut pkt = [0u8; 80];
    pkt[0..4].copy_from_slice(&0x40u32.to_le_bytes());
    pkt[4..8].copy_from_slice(&0x3000u32.to_le_bytes());
    pkt[16..16 + user.len()].copy_from_slice(user.as_bytes());
    pkt[48..48 + password.len()].copy_from_slice(password.as_bytes());
    Ok(pkt)
}

/// Merge one MQTT report into the running status. Missing fields keep their
/// previous values so partial P1 updates still accumulate.
pub fn apply_report(status: &mut PrinterStatus, value: &Value) {
    status.generation = status.generation.saturating_add(1);
    status.raw = value.clone();
    if let Some(info) = value.get("info") {
        if let Some(modules) = info.get("module").and_then(Value::as_array) {
            for module in modules {
                if module.get("name").and_then(Value::as_str) == Some("ota") {
                    if let Some(ver) = module.get("sw_ver").and_then(Value::as_str) {
                        if !ver.is_empty() {
                            status.firmware = Some(ver.to_string());
                        }
                    }
                }
            }
        }
    }
    let Some(print) = value.get("print") else {
        return;
    };
    // Homing information from a previous report cannot authorize a new move.
    status.home_flag = json_i64(
        print
            .get("home_flag")
            .filter(|flag| flag.is_i64() || flag.is_string()),
    );
    if let Some(state) = print.get("gcode_state").and_then(Value::as_str) {
        if !state.is_empty() {
            status.gcode_state = state.to_string();
        }
    }
    if let Some(value) = json_i64(print.get("mc_percent")) {
        status.percent = Some(value);
    }
    if let Some(value) = json_i64(print.get("mc_remaining_time")) {
        let value = value.max(0);
        status.remaining_minutes = Some(value);
        status.remaining_seconds = Some(value.saturating_mul(60));
    }
    if let Some(name) = print.get("subtask_name").and_then(Value::as_str) {
        status.subtask_name = Some(name.to_string());
    }
    if let Some(value) = json_f64(print.get("nozzle_temper")) {
        status.nozzle_temp = Some(value);
    }
    if let Some(value) = json_f64(print.get("bed_temper")) {
        status.bed_temp = Some(value);
    }
    if let Some(value) = json_f64(print.get("nozzle_target_temper")) {
        status.nozzle_target_temper = Some(value);
    }
    if let Some(value) = json_f64(print.get("bed_target_temper")) {
        status.bed_target_temper = Some(value);
    }
    if let Some(value) = json_i64(print.get("print_error")) {
        status.print_error = Some(value);
    }
    if let Some(entries) = print.get("hms").and_then(Value::as_array) {
        status.hms = entries
            .iter()
            .filter_map(|entry| {
                Some(HmsEntry {
                    attr: u32::try_from(json_i64(entry.get("attr"))?).ok()?,
                    code: u32::try_from(json_i64(entry.get("code"))?).ok()?,
                })
            })
            .collect();
    }
    if let Some(stage) = json_i64(print.get("mc_print_stage")) {
        status.mc_print_stage = Some(stage);
    }
    if let Some(signal) = print.get("wifi_signal").and_then(Value::as_str) {
        status.wifi_signal = Some(signal.to_string());
    }
}

fn json_i64(value: Option<&Value>) -> Option<i64> {
    let value = value?;
    if let Some(number) = value.as_i64() {
        return Some(number);
    }
    if let Some(number) = value.as_u64() {
        return i64::try_from(number).ok();
    }
    if let Some(number) = value.as_f64() {
        return Some(number as i64);
    }
    value.as_str().and_then(|text| text.parse().ok())
}

fn json_f64(value: Option<&Value>) -> Option<f64> {
    let value = value?;
    if let Some(number) = value.as_f64() {
        return Some(number);
    }
    if let Some(number) = value.as_i64() {
        return Some(number as f64);
    }
    value.as_str().and_then(|text| text.parse().ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gcode_line_payload_has_a_trailing_newline() {
        let lines = ["G90", "G1 Z32.50 F600", "M400"].map(String::from);
        assert_eq!(
            gcode_line_body("42", &lines),
            json!({"print": {
                "sequence_id": "42",
                "command": "gcode_line",
                "param": "G90\nG1 Z32.50 F600\nM400\n"
            }})
        );
    }

    #[test]
    fn home_flag_is_parsed_and_missing_flags_are_omitted() {
        let mut status = PrinterStatus::unknown();
        apply_report(&mut status, &json!({"print": {"home_flag": "4"}}));
        assert_eq!(status.home_flag, Some(4));
        assert_eq!(serde_json::to_value(&status).unwrap()["home_flag"], 4);
        apply_report(&mut status, &json!({"print": {"gcode_state": "FINISH"}}));
        assert_eq!(status.home_flag, None);
        assert!(serde_json::to_value(&status)
            .unwrap()
            .get("home_flag")
            .is_none());
    }

    #[test]
    fn remaining_time_is_reported_in_minutes() {
        let mut status = PrinterStatus::unknown();
        // (reported mc_remaining_time, expected remaining_minutes, expected remaining_seconds)
        for (reported, minutes, seconds) in [
            (77, 77, 4620),
            (0, 0, 0),
            (-1, 0, 0),
            (i64::MAX, i64::MAX, i64::MAX),
        ] {
            apply_report(
                &mut status,
                &json!({"print": {"mc_remaining_time": reported}}),
            );
            assert_eq!(status.remaining_minutes, Some(minutes));
            assert_eq!(status.remaining_seconds, Some(seconds));
        }
    }

    #[test]
    fn project_file_uses_ftp_root_url_and_empty_ams_mapping() {
        let body = project_file_body("7", &StartOptions::new("clip.gcode.3mf"));
        let print = &body["print"];
        assert_eq!(print["command"], "project_file");
        assert_eq!(print["url"], "ftp:///clip.gcode.3mf");
        assert_eq!(print["param"], "Metadata/plate_1.gcode");
        assert_eq!(print["bed_type"], "auto");
        assert_eq!(print["use_ams"], false);
        assert_eq!(print["ams_mapping"], "");
        assert_eq!(print["sequence_id"], "7");
    }

    #[test]
    fn camera_packet_is_80_bytes() {
        let pkt = camera_auth_packet("bblp", "abc").unwrap();
        assert_eq!(pkt.len(), 80);
        assert_eq!(&pkt[0..4], &0x40u32.to_le_bytes());
        assert_eq!(&pkt[4..8], &0x3000u32.to_le_bytes());
        assert_eq!(&pkt[16..20], b"bblp");
        assert_eq!(pkt[20], 0);
        assert_eq!(&pkt[48..51], b"abc");
    }

    #[test]
    fn partial_report_keeps_previous_fields() {
        let mut status = PrinterStatus::unknown();
        apply_report(
            &mut status,
            &json!({"print": {"gcode_state": "RUNNING", "mc_percent": 12, "nozzle_temper": "210.5"}}),
        );
        apply_report(&mut status, &json!({"print": {"mc_percent": 40}}));
        assert_eq!(status.gcode_state, "RUNNING");
        assert_eq!(status.percent, Some(40));
        assert_eq!(status.nozzle_temp, Some(210.5));
        assert_eq!(status.generation, 2);
    }

    #[test]
    fn firmware_comes_from_ota_module() {
        let mut status = PrinterStatus::unknown();
        apply_report(
            &mut status,
            &json!({"info": {"command": "get_version", "module": [
                {"name": "ota", "sw_ver": "01.06.00.00"},
                {"name": "mc", "sw_ver": "00.00.01.00"}
            ]}}),
        );
        assert_eq!(status.firmware.as_deref(), Some("01.06.00.00"));
    }
}
