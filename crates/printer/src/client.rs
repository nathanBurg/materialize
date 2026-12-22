use std::path::Path;
use std::time::Duration;

use tokio::sync::watch;

use crate::camera::grab_frame;
use crate::config::PrinterConfig;
use crate::ftp::upload_bytes;
use crate::mqtt::MqttSession;
use crate::protocol::{ClientError, PrinterStatus, StartOptions};

/// Long-lived MQTT session plus on-demand FTPS and camera calls.
#[derive(Clone)]
pub struct PrinterClient {
    config: PrinterConfig,
    mqtt: std::sync::Arc<MqttSession>,
}

impl PrinterClient {
    pub async fn connect(config: PrinterConfig) -> Result<Self, ClientError> {
        let mqtt = MqttSession::connect(&config).await?;
        Ok(Self {
            config,
            mqtt: std::sync::Arc::new(mqtt),
        })
    }

    pub fn config(&self) -> &PrinterConfig {
        &self.config
    }

    pub fn subscribe(&self) -> watch::Receiver<PrinterStatus> {
        self.mqtt.subscribe_status()
    }

    pub async fn status(&self) -> Result<PrinterStatus, ClientError> {
        self.mqtt.request_status().await
    }

    pub async fn upload_bytes(&self, remote_name: &str, bytes: &[u8]) -> Result<(), ClientError> {
        let cfg = self.config.clone();
        let remote_name = remote_name.to_string();
        let bytes = bytes.to_vec();
        tokio::task::spawn_blocking(move || upload_bytes(&cfg, &remote_name, &bytes))
            .await
            .map_err(|err| ClientError::Ftp(err.to_string()))?
    }

    pub async fn upload_path(&self, remote_name: &str, path: &Path) -> Result<(), ClientError> {
        let bytes = tokio::fs::read(path).await?;
        self.upload_bytes(remote_name, &bytes).await
    }

    pub async fn start(&self, opts: StartOptions) -> Result<(), ClientError> {
        self.mqtt.start(&opts).await
    }

    pub async fn pause(&self) -> Result<(), ClientError> {
        self.mqtt.pause().await
    }

    pub async fn stop(&self) -> Result<(), ClientError> {
        self.mqtt.stop().await
    }

    /// Switch off both heaters when a fresh status reports a permitted state.
    pub async fn heaters_off(&self) -> Result<PrinterStatus, ClientError> {
        self.heaters_off_with_timeout(Duration::from_secs(5)).await
    }

    /// Limit the wait for both targets to be reported as zero after sending.
    pub async fn heaters_off_with_timeout(
        &self,
        timeout: Duration,
    ) -> Result<PrinterStatus, ClientError> {
        let status = self.status().await?;
        // The merged status can retain a state from an earlier report.
        let state = status.raw["print"]["gcode_state"]
            .as_str()
            .filter(|state| !state.is_empty())
            .unwrap_or("missing");
        if !["FINISH", "FAILED", "IDLE", "PAUSE"]
            .iter()
            .any(|allowed| state.eq_ignore_ascii_case(allowed))
        {
            return Err(ClientError::Message(format!(
                "heaters-off requires FINISH, FAILED, IDLE or PAUSE (gcode_state: {state})"
            )));
        }
        self.mqtt.heaters_off(timeout).await
    }

    pub async fn send_gcode_lines(&self, lines: &[String]) -> Result<(), ClientError> {
        self.mqtt.send_gcode_lines(lines).await
    }

    /// Publish G-code and return a future that watches for a printer rejection.
    /// A successful publish does not establish that the printer executed the move.
    pub async fn send_gcode_lines_with_confirmation<'a>(
        &'a self,
        lines: &[String],
    ) -> Result<impl std::future::Future<Output = Result<(), ClientError>> + 'a, ClientError> {
        self.mqtt.send_gcode_lines_with_confirmation(lines).await
    }

    pub async fn frame(&self) -> Result<Vec<u8>, ClientError> {
        grab_frame(&self.config).await
    }
}
