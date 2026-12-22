use std::{fmt, path::PathBuf};

use crate::protocol::ClientError;

/// Which Bambu chassis we are talking to. The FTPS data channel is the
/// important difference: A1 and A1 mini leave it in the clear, while X1 and P1
/// encrypt it and expect the control TLS session to be reused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PrinterModel {
    A1,
    A1Mini,
    P1,
    X1,
}

impl PrinterModel {
    pub fn parse(text: &str) -> Result<Self, ClientError> {
        match text.trim().to_ascii_lowercase().as_str() {
            "a1" => Ok(Self::A1),
            "a1mini" | "a1-mini" | "a1_mini" => Ok(Self::A1Mini),
            "p1" | "p1p" | "p1s" => Ok(Self::P1),
            "x1" | "x1c" | "x1e" => Ok(Self::X1),
            other => Err(ClientError::Message(format!(
                "unknown printer model '{other}'. Use a1, a1mini, p1, or x1"
            ))),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::A1 => "a1",
            Self::A1Mini => "a1mini",
            Self::P1 => "p1",
            Self::X1 => "x1",
        }
    }

    /// True when the FTPS data connection must be TLS (X1 and P1).
    pub fn ftps_data_tls(self) -> bool {
        matches!(self, Self::P1 | Self::X1)
    }

    /// A1, A1 mini, and P1 serve JPEG frames on TCP 6000. X1 uses RTSP.
    pub fn jpeg_camera(self) -> bool {
        !matches!(self, Self::X1)
    }
}

impl fmt::Display for PrinterModel {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Clone)]
pub struct PrinterConfig {
    pub host: String,
    pub serial: String,
    pub access_code: String,
    pub model: PrinterModel,
    pub mqtt_port: u16,
    pub ftp_port: u16,
    pub camera_port: u16,
    pub ca_file: Option<PathBuf>,
}

impl fmt::Debug for PrinterConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("PrinterConfig")
            .field("host", &self.host)
            .field("serial", &self.serial)
            .field("access_code", &"<redacted>")
            .field("model", &self.model)
            .field("mqtt_port", &self.mqtt_port)
            .field("ftp_port", &self.ftp_port)
            .field("camera_port", &self.camera_port)
            .finish()
    }
}

impl PrinterConfig {
    pub fn new(
        host: impl Into<String>,
        serial: impl Into<String>,
        access_code: impl Into<String>,
        model: PrinterModel,
    ) -> Self {
        Self {
            host: host.into(),
            serial: serial.into(),
            access_code: access_code.into(),
            model,
            mqtt_port: 8883,
            ftp_port: 990,
            camera_port: 6000,
            ca_file: None,
        }
    }

    pub fn from_env() -> Result<Self, ClientError> {
        let host = required_env("PRINTER_HOST")?;
        let serial = validate_serial(required_env("PRINTER_SERIAL")?)?;
        let access_code = required_env("PRINTER_ACCESS_CODE")?;
        let model = PrinterModel::parse(&optional_env("PRINTER_MODEL", "a1"))?;
        let mut cfg = Self::new(host, serial, access_code, model);
        cfg.mqtt_port = parse_port("PRINTER_MQTT_PORT", 8883)?;
        cfg.ftp_port = parse_port("PRINTER_FTP_PORT", 990)?;
        cfg.camera_port = parse_port("PRINTER_CAMERA_PORT", 6000)?;
        cfg.ca_file = std::env::var_os("PRINTER_CA_FILE").map(PathBuf::from);
        Ok(cfg)
    }
}

fn required_env(name: &str) -> Result<String, ClientError> {
    std::env::var(name).map_err(|_| ClientError::Message(format!("set {name}")))
}

fn optional_env(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.to_string())
}

fn parse_port(name: &str, default: u16) -> Result<u16, ClientError> {
    match std::env::var(name) {
        Err(_) => Ok(default),
        Ok(value) => value
            .parse()
            .map_err(|_| ClientError::Message(format!("{name} is not a port"))),
    }
}

fn validate_serial(serial: String) -> Result<String, ClientError> {
    if serial.trim().is_empty() {
        return Err(ClientError::Message(
            "PRINTER_SERIAL must not be empty".into(),
        ));
    }
    Ok(serial)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn debug_redacts_access_code() {
        let config = PrinterConfig::new("localhost", "serial", "12345678", PrinterModel::P1);
        let debug = format!("{config:?}");
        assert!(debug.contains(r#"access_code: "<redacted>""#));
        assert!(!debug.contains(&config.access_code));
    }

    #[test]
    fn rejects_empty_printer_serial() {
        for serial in ["", "  "] {
            let error = validate_serial(serial.into()).unwrap_err();
            assert_eq!(error.to_string(), "PRINTER_SERIAL must not be empty");
        }
    }
}
