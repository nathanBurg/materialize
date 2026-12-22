//! MQTT 3.1.1 over TLS on port 8883. User `bblp`, password is the LAN access
//! code. Topics are `device/<serial>/report` and `device/<serial>/request`.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use rumqttc::{
    AsyncClient, ConnectReturnCode, ConnectionError, Event, MqttOptions, Outgoing, Packet, QoS,
    Request, SubscribeReasonCode, TlsConfiguration, Transport,
};
use tokio::sync::{broadcast, oneshot, watch};
use tokio::time::Instant;

use crate::config::PrinterConfig;
use crate::crypto::{debug_enabled, debug_error, printer_client_config, server_name};
use crate::protocol::{
    apply_report, gcode_line_body, pushall_body, report_topic, request_topic, simple_print_command,
    version_body, ClientError, PrinterStatus, StartOptions,
};

type PendingPublishes = Mutex<VecDeque<Option<oneshot::Sender<PrinterStatus>>>>;

pub struct MqttSession {
    client: AsyncClient,
    status_rx: watch::Receiver<PrinterStatus>,
    reports: broadcast::Sender<PrinterStatus>,
    pending_publishes: std::sync::Arc<PendingPublishes>,
    subscribed: watch::Receiver<bool>,
    connection_error: watch::Receiver<Option<ClientError>>,
    seq: AtomicU64,
    serial: String,
    task: Mutex<Option<tokio::task::JoinHandle<()>>>,
}

impl Drop for MqttSession {
    fn drop(&mut self) {
        if let Some(task) = self.task.lock().expect("mqtt task lock").take() {
            task.abort();
        }
    }
}

impl MqttSession {
    pub async fn connect(cfg: &PrinterConfig) -> Result<Self, ClientError> {
        let debug = debug_enabled();
        let tls = server_name(&cfg.host)
            .and_then(|_| printer_client_config(cfg))
            .inspect_err(|err| debug_error(debug, "MQTT", err, &cfg.access_code))?;
        // Keep IDs unique across concurrent sessions and within the portable
        // MQTT 3.1.1 range of 1–23 ASCII alphanumeric characters.
        static NEXT_CLIENT: AtomicU64 = AtomicU64::new(0);
        let elapsed = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        let nonce = elapsed.as_nanos() as u64 ^ u64::from(std::process::id());
        let client_id = format!(
            "mz{nonce:016x}{:04x}",
            NEXT_CLIENT.fetch_add(1, Ordering::Relaxed) & 0xffff
        );
        let mut options = MqttOptions::new(client_id, cfg.host.clone(), cfg.mqtt_port);
        options.set_credentials("bblp", cfg.access_code.clone());
        options.set_keep_alive(Duration::from_secs(30));
        options.set_clean_session(true);
        options.set_max_packet_size(1024 * 1024, 1024 * 1024);
        options.set_transport(Transport::tls_with_config(TlsConfiguration::Rustls(tls)));

        let (client, mut eventloop) = AsyncClient::new(options, 16);
        eventloop.network_options.set_connection_timeout(8);
        let (status_tx, status_rx) = watch::channel(PrinterStatus::unknown());
        let (reports, _) = broadcast::channel(64);
        let reports_tx = reports.clone();
        let pending_publishes = std::sync::Arc::new(PendingPublishes::default());
        let outgoing_publishes = pending_publishes.clone();
        let (subscribed_tx, subscribed) = watch::channel(false);
        let (error_tx, connection_error) = watch::channel(None);
        let report = report_topic(&cfg.serial);
        let reconnect_client = client.clone();
        let access_code = cfg.access_code.clone();
        let task = tokio::spawn(async move {
            let mut was_subscribed = false;
            if debug {
                eprintln!("printer MQTT: connecting over TLS and waiting for CONNACK");
            }
            loop {
                let event = match eventloop.poll().await {
                    Ok(event) => event,
                    Err(err) => {
                        let error = connection_error_detail(err);
                        debug_error(debug, "MQTT", &error, &access_code);
                        {
                            let mut outgoing =
                                outgoing_publishes.lock().expect("pending publishes");
                            error_tx.send_replace(Some(error));
                            subscribed_tx.send_replace(false);
                            outgoing.clear();
                            // Drain requests queued between the failed poll and
                            // marking the subscription unavailable.
                            eventloop.clean();
                            eventloop.state.events.clear();
                            eventloop.state.collision = None;
                            // A clean session must not replay pending commands.
                            eventloop
                                .pending
                                .retain(|request| !matches!(request, Request::Publish(_)));
                        }
                        tokio::time::sleep(Duration::from_secs(2)).await;
                        continue;
                    }
                };
                if debug {
                    match &event {
                        Event::Incoming(Packet::Publish(packet)) => {
                            eprintln!(
                                "printer MQTT: incoming PUBLISH ({} bytes)",
                                packet.payload.len()
                            );
                        }
                        Event::Incoming(Packet::Connect(_)) => {
                            eprintln!("printer MQTT: incoming CONNECT");
                        }
                        _ => debug_error(
                            debug,
                            "MQTT event",
                            &format_args!("{event:?}"),
                            &access_code,
                        ),
                    }
                }
                match event {
                    // rumqttc yields the outgoing event after flushing the
                    // PUBLISH to the socket, in request order.
                    Event::Outgoing(Outgoing::Publish(_)) => {
                        if let Some(Some(sent)) = outgoing_publishes
                            .lock()
                            .expect("pending publishes")
                            .pop_front()
                        {
                            let _ = sent.send(status_tx.borrow().clone());
                        }
                    }
                    Event::Incoming(Packet::ConnAck(_)) if was_subscribed => {
                        if let Err(err) = reconnect_client.try_subscribe(&report, QoS::AtMostOnce) {
                            let error = ClientError::Mqtt(err.to_string());
                            debug_error(debug, "MQTT", &error, &access_code);
                            error_tx.send_replace(Some(error));
                            break;
                        }
                    }
                    Event::Incoming(Packet::SubAck(ack)) => {
                        if !matches!(
                            ack.return_codes.as_slice(),
                            [SubscribeReasonCode::Success(_)]
                        ) {
                            let error = ClientError::Mqtt("report subscription rejected".into());
                            debug_error(debug, "MQTT", &error, &access_code);
                            error_tx.send_replace(Some(error));
                            break;
                        }
                        was_subscribed = true;
                        error_tx.send_replace(None);
                        subscribed_tx.send_replace(true);
                    }
                    Event::Incoming(Packet::Publish(publish)) if publish.topic == report => {
                        match serde_json::from_slice::<serde_json::Value>(&publish.payload) {
                            Ok(value) => {
                                status_tx.send_modify(|status| apply_report(status, &value));
                                if *subscribed_tx.borrow() {
                                    error_tx.send_if_modified(|err| err.take().is_some());
                                }
                                let _ = reports_tx.send(status_tx.borrow().clone());
                            }
                            Err(err) => {
                                let error =
                                    ClientError::Mqtt(format!("invalid report JSON: {err}"));
                                debug_error(debug, "MQTT", &error, &access_code);
                                error_tx.send_replace(Some(error));
                            }
                        }
                    }
                    _ => {}
                }
            }
        });

        let session = Self {
            client,
            status_rx,
            reports,
            pending_publishes,
            subscribed,
            connection_error,
            seq: AtomicU64::new(1),
            serial: cfg.serial.clone(),
            task: Mutex::new(Some(task)),
        };
        session
            .client
            .subscribe(report_topic(&cfg.serial), QoS::AtMostOnce)
            .await
            .map_err(|err| ClientError::Mqtt(err.to_string()))?;
        session.wait_subscribed().await?;
        session.request_status().await?;
        session
            .publish_json(&version_body("0"), QoS::AtMostOnce)
            .await?;
        Ok(session)
    }

    pub fn subscribe_status(&self) -> watch::Receiver<PrinterStatus> {
        self.status_rx.clone()
    }

    pub async fn request_status(&self) -> Result<PrinterStatus, ClientError> {
        let seq = self.next_seq();
        let mut reports = self.reports.subscribe();
        let baseline = self
            .publish_and_wait_sent(&pushall_body(&seq), QoS::AtMostOnce)
            .await?;
        tokio::select! {
            biased;
            error = self.wait_connection_error() => Err(error),
            result = collect_status(&mut reports, &seq, baseline.generation) => result,
        }
    }

    pub async fn pause(&self) -> Result<(), ClientError> {
        self.publish_json(
            &simple_print_command(&self.next_seq(), "pause"),
            QoS::AtLeastOnce,
        )
        .await
    }

    pub async fn stop(&self) -> Result<(), ClientError> {
        self.publish_json(
            &simple_print_command(&self.next_seq(), "stop"),
            QoS::AtLeastOnce,
        )
        .await
    }

    pub async fn send_gcode_lines(&self, lines: &[String]) -> Result<(), ClientError> {
        self.publish_and_wait_sent(&gcode_line_body(&self.next_seq(), lines), QoS::AtLeastOnce)
            .await?;
        Ok(())
    }

    pub async fn heaters_off(&self, timeout: Duration) -> Result<PrinterStatus, ClientError> {
        let mut reports = self.reports.subscribe();
        let seq = self.next_seq();
        let body = gcode_line_body(&seq, &["M104 S0".into(), "M140 S0".into()]);
        let baseline = self.publish_and_wait_sent(&body, QoS::AtLeastOnce).await?;
        tokio::select! {
            biased;
            error = self.wait_connection_error() => Err(error),
            _ = tokio::time::sleep(timeout) => Err(ClientError::Mqtt(
                "heaters-off timed out waiting for zero nozzle and bed targets".into()
            )),
            result = async {
                self.publish_json(&pushall_body(&self.next_seq()), QoS::AtMostOnce).await?;
                confirm_heaters_off(&mut reports, baseline, &seq).await
            } => result,
        }
    }

    pub async fn send_gcode_lines_with_confirmation<'a>(
        &'a self,
        lines: &[String],
    ) -> Result<impl std::future::Future<Output = Result<(), ClientError>> + 'a, ClientError> {
        let mut reports = self.reports.subscribe();
        let baseline = self
            .publish_and_wait_sent(&gcode_line_body(&self.next_seq(), lines), QoS::AtLeastOnce)
            .await?;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
        Ok(async move {
            tokio::select! {
                error = self.wait_connection_error() => Err(error),
                result = confirm_gcode(&mut reports, baseline) => result,
                _ = tokio::time::sleep_until(deadline) => Ok(()),
            }
        })
    }

    pub async fn start(&self, opts: &StartOptions) -> Result<(), ClientError> {
        let body = crate::protocol::project_file_body(&self.next_seq(), opts);
        let mut reports = self.reports.subscribe();
        let baseline = self.publish_and_wait_sent(&body, QoS::AtLeastOnce).await?;
        tokio::select! {
            biased;
            error = self.wait_connection_error() => Err(error),
            result = confirm_start(&mut reports, baseline) => result,
            _ = tokio::time::sleep(Duration::from_secs(30)) => {
                Err(ClientError::Mqtt("timed out waiting for the printer to start the print".into()))
            }
        }
    }

    async fn publish_json(&self, value: &serde_json::Value, qos: QoS) -> Result<(), ClientError> {
        self.enqueue_publish(value, qos, None).await
    }

    async fn publish_and_wait_sent(
        &self,
        value: &serde_json::Value,
        qos: QoS,
    ) -> Result<PrinterStatus, ClientError> {
        let (sent_tx, sent_rx) = oneshot::channel();
        self.enqueue_publish(value, qos, Some(sent_tx)).await?;
        tokio::select! {
            biased;
            error = self.wait_connection_error() => Err(error),
            result = sent_rx => result.map_err(|_| self.recorded_error_or("MQTT publish interrupted")),
            _ = tokio::time::sleep(Duration::from_secs(5)) => {
                Err(self.recorded_error_or("timed out waiting for MQTT publish"))
            }
        }
    }

    async fn enqueue_publish(
        &self,
        value: &serde_json::Value,
        qos: QoS,
        sent: Option<oneshot::Sender<PrinterStatus>>,
    ) -> Result<(), ClientError> {
        self.wait_subscribed().await?;
        let mut outgoing = self.pending_publishes.lock().expect("pending publishes");
        if !*self.subscribed.borrow() {
            return Err(self.recorded_error_or("MQTT report subscription lost"));
        }
        self.client
            .try_publish(request_topic(&self.serial), qos, false, value.to_string())
            .map_err(|err| ClientError::Mqtt(err.to_string()))?;
        outgoing.push_back(sent);
        Ok(())
    }

    fn next_seq(&self) -> String {
        self.seq.fetch_add(1, Ordering::Relaxed).to_string()
    }

    async fn wait_subscribed(&self) -> Result<(), ClientError> {
        self.wait_for(
            &mut self.subscribed.clone(),
            |ready| *ready,
            Duration::from_secs(10),
            "timed out waiting for report SUBACK",
        )
        .await
        .map(|_| ())
    }

    async fn wait_for<T: Clone>(
        &self,
        rx: &mut watch::Receiver<T>,
        ready: impl FnMut(&T) -> bool,
        timeout: Duration,
        timeout_detail: &str,
    ) -> Result<T, ClientError> {
        let error = tokio::select! {
            biased;
            error = self.wait_connection_error() => return Err(error),
            result = rx.wait_for(ready) => {
                if let Ok(value) = result {
                    return Ok(value.clone());
                }
                "MQTT event loop stopped"
            }
            _ = tokio::time::sleep(timeout) => timeout_detail,
        };
        Err(self.recorded_error_or(error))
    }

    fn recorded_error_or(&self, detail: &str) -> ClientError {
        Self::error_or(&self.connection_error.borrow(), detail)
    }

    async fn wait_connection_error(&self) -> ClientError {
        let mut errors = self.connection_error.clone();
        let result = errors.wait_for(Option::is_some).await;
        match result {
            Ok(error) => Self::error_or(&error, "MQTT event loop stopped"),
            Err(_) => self.recorded_error_or("MQTT event loop stopped"),
        }
    }

    fn error_or(error: &Option<ClientError>, detail: &str) -> ClientError {
        match error.as_ref() {
            Some(ClientError::Tls(detail)) => ClientError::Tls(detail.clone()),
            Some(ClientError::Mqtt(detail)) => ClientError::Mqtt(detail.clone()),
            _ => ClientError::Mqtt(detail.into()),
        }
    }
}

fn matches_sequence(echo: &serde_json::Value, seq: &str) -> bool {
    echo.as_str() == Some(seq) || echo.as_u64().is_some_and(|id| id.to_string() == seq)
}

async fn collect_status(
    reports: &mut broadcast::Receiver<PrinterStatus>,
    seq: &str,
    sent_generation: u64,
) -> Result<PrinterStatus, ClientError> {
    let mut fallback = None;
    let mut deadline = Instant::now() + Duration::from_secs(5);
    loop {
        tokio::select! {
            report = receive_report(reports) => {
                let report = report?;
                let print = &report.raw["print"];
                let echo = &print["sequence_id"];
                if matches_sequence(echo, seq) {
                    return Ok(report);
                }
                if report.generation > sent_generation
                    && print["command"] == "push_status"
                    && is_full_status(print)
                {
                    if fallback.is_none() {
                        deadline = Instant::now() + Duration::from_millis(300);
                    }
                    fallback = Some(report);
                }
            }
            _ = tokio::time::sleep_until(deadline) => {
                return fallback.ok_or_else(|| ClientError::Mqtt(
                    "timed out waiting for a pushall status report".into()
                ));
            }
        }
    }
}

fn is_full_status(print: &serde_json::Value) -> bool {
    print["gcode_state"]
        .as_str()
        .is_some_and(|state| !state.is_empty())
}

async fn receive_report(
    reports: &mut broadcast::Receiver<PrinterStatus>,
) -> Result<PrinterStatus, ClientError> {
    reports
        .recv()
        .await
        .map_err(|err| ClientError::Mqtt(format!("could not receive printer report: {err}")))
}

// Bambu reports use 2 for the active print stage.
const PRINTING_STAGE: i64 = 2;

async fn confirm_start(
    reports: &mut broadcast::Receiver<PrinterStatus>,
    baseline: PrinterStatus,
) -> Result<(), ClientError> {
    let mut previous = baseline.clone();
    loop {
        let report = receive_report(reports).await?;
        if report.generation <= baseline.generation {
            continue;
        }
        check_command_rejection(&report, &baseline, &previous, "to start")?;
        if (report.gcode_state != previous.gcode_state
            && matches!(
                report.gcode_state.as_str(),
                "PREPARE" | "SLICING" | "RUNNING"
            ))
            || (report.mc_print_stage != previous.mc_print_stage
                && report.mc_print_stage == Some(PRINTING_STAGE))
        {
            return Ok(());
        }
        previous = report;
    }
}

async fn confirm_heaters_off(
    reports: &mut broadcast::Receiver<PrinterStatus>,
    baseline: PrinterStatus,
    seq: &str,
) -> Result<PrinterStatus, ClientError> {
    let mut previous = baseline.clone();
    // Partial reports may update the two targets separately. Never carry
    // either target over from before the G-code was sent.
    let mut fresh = PrinterStatus::unknown();
    loop {
        let report = receive_report(reports).await?;
        if report.generation <= baseline.generation {
            continue;
        }
        check_command_rejection(&report, &baseline, &previous, "heaters-off")?;
        let print = &report.raw["print"];
        if print["command"] == "gcode_line"
            && matches_sequence(&print["sequence_id"], seq)
            && print["result"]
                .as_str()
                .is_some_and(|result| result.eq_ignore_ascii_case("fail"))
        {
            return Err(ClientError::Mqtt("printer refused heaters-off".into()));
        }
        apply_report(&mut fresh, &report.raw);
        if fresh.nozzle_target_temper == Some(0.0) && fresh.bed_target_temper == Some(0.0) {
            return Ok(report);
        }
        previous = report;
    }
}

async fn confirm_gcode(
    reports: &mut broadcast::Receiver<PrinterStatus>,
    baseline: PrinterStatus,
) -> Result<(), ClientError> {
    let mut previous = baseline.clone();
    loop {
        let report = receive_report(reports).await?;
        if report.generation > baseline.generation {
            check_command_rejection(&report, &baseline, &previous, "raise-bed")?;
            previous = report;
        }
    }
}

fn check_command_rejection(
    report: &PrinterStatus,
    baseline: &PrinterStatus,
    previous: &PrinterStatus,
    operation: &str,
) -> Result<(), ClientError> {
    if let Some(entry) = report
        .hms
        .iter()
        .find(|entry| !baseline.hms.contains(entry))
    {
        let code = entry.formatted_code();
        let hint = if code == "0500-0500-0001-0007" {
            "; enable LAN Only Mode and Developer Mode on the printer"
        } else {
            ""
        };
        return Err(ClientError::Mqtt(format!(
            "printer refused {operation}: HMS {code}{hint}"
        )));
    }
    if let Some(error) = report.print_error.filter(|&error| error != 0) {
        if previous.print_error != Some(error) {
            return Err(ClientError::Mqtt(format!(
                "printer refused {operation}: print_error {error}"
            )));
        }
    }
    Ok(())
}

fn connection_error_detail(err: ConnectionError) -> ClientError {
    match err {
        ConnectionError::NetworkTimeout => {
            ClientError::Mqtt("timed out during TCP/TLS setup or while waiting for CONNACK".into())
        }
        ConnectionError::NotConnAck(_) => ClientError::Mqtt("expected CONNACK from broker".into()),
        ConnectionError::Tls(inner) => ClientError::Tls(inner.to_string()),
        ConnectionError::ConnectionRefused(ConnectReturnCode::BadUserNamePassword) => {
            ClientError::Mqtt("bad username or password".into())
        }
        ConnectionError::ConnectionRefused(ConnectReturnCode::NotAuthorized) => {
            ClientError::Mqtt("not authorized".into())
        }
        other => ClientError::Mqtt(other.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn status_accepts_echo_and_ignores_uncorrelated_command() {
        let (tx, mut rx) = broadcast::channel(8);
        send_report(
            &tx,
            1,
            serde_json::json!({"sequence_id": "8", "gcode_state": "PAUSE"}),
        );
        send_report(
            &tx,
            2,
            serde_json::json!({"sequence_id": 7, "gcode_state": "IDLE"}),
        );
        assert_eq!(
            collect_status(&mut rx, "7", 1).await.unwrap().gcode_state,
            "IDLE"
        );
    }

    #[tokio::test]
    async fn status_fallback_uses_latest_push_after_publish() {
        let (tx, mut rx) = broadcast::channel(8);
        send_report(
            &tx,
            1,
            serde_json::json!({"command": "push_status", "gcode_state": "RUNNING"}),
        );
        send_report(
            &tx,
            2,
            serde_json::json!({"command": "push_status", "gcode_state": "PAUSE"}),
        );
        let collection = collect_status(&mut rx, "7", 1);
        let later_reports = async {
            tokio::time::sleep(Duration::from_millis(20)).await;
            send_report(
                &tx,
                3,
                serde_json::json!({"command": "push_status", "sequence_id": "900", "gcode_state": "IDLE"}),
            );
            send_report(
                &tx,
                4,
                serde_json::json!({"command": "pause", "gcode_state": "PAUSE"}),
            );
            send_report(
                &tx,
                5,
                serde_json::json!({"command": "push_status", "mc_percent": 42}),
            );
        };
        let (status, ()) = tokio::join!(collection, later_reports);
        assert_eq!(status.unwrap().gcode_state, "IDLE");
    }

    #[tokio::test]
    async fn status_echo_takes_priority_over_a_fallback() {
        let (tx, mut rx) = broadcast::channel(8);
        send_report(
            &tx,
            2,
            serde_json::json!({"command": "push_status", "gcode_state": "PAUSE"}),
        );
        send_report(
            &tx,
            3,
            serde_json::json!({"sequence_id": "7", "gcode_state": "IDLE"}),
        );
        send_report(
            &tx,
            4,
            serde_json::json!({"command": "push_status", "gcode_state": "RUNNING"}),
        );
        assert_eq!(
            collect_status(&mut rx, "7", 1).await.unwrap().gcode_state,
            "IDLE"
        );
    }

    #[tokio::test]
    async fn status_fallback_ignores_push_before_publish() {
        let (tx, mut rx) = broadcast::channel(8);
        send_report(
            &tx,
            1,
            serde_json::json!({"command": "push_status", "gcode_state": "PAUSE"}),
        );
        drop(tx);
        assert!(collect_status(&mut rx, "7", 1).await.is_err());
    }

    fn send_report(
        tx: &broadcast::Sender<PrinterStatus>,
        generation: u64,
        print: serde_json::Value,
    ) {
        let mut status = PrinterStatus::unknown();
        apply_report(&mut status, &serde_json::json!({"print": print}));
        status.generation = generation;
        tx.send(status).unwrap();
    }

    #[tokio::test]
    async fn heaters_off_rejection_precedes_later_zero_targets() {
        let (tx, mut rx) = broadcast::channel(8);
        send_report(
            &tx,
            1,
            serde_json::json!({"command":"gcode_line", "sequence_id":7, "result":"FAIL"}),
        );
        send_report(
            &tx,
            2,
            serde_json::json!({"nozzle_target_temper":0, "bed_target_temper":0}),
        );
        drop(tx);
        let error = confirm_heaters_off(&mut rx, PrinterStatus::unknown(), "7")
            .await
            .unwrap_err();
        assert!(error.to_string().contains("refused heaters-off"));
    }

    #[tokio::test]
    async fn heaters_off_requires_each_target_after_publish() {
        let (tx, mut rx) = broadcast::channel(8);
        let mut status = PrinterStatus::unknown();
        apply_report(
            &mut status,
            &serde_json::json!({"print":{"bed_target_temper":0}}),
        );
        let baseline = status.clone();
        tx.send(status.clone()).unwrap();
        apply_report(
            &mut status,
            &serde_json::json!({"print":{"nozzle_target_temper":0}}),
        );
        tx.send(status.clone()).unwrap();
        let confirmation = confirm_heaters_off(&mut rx, baseline, "7");
        tokio::pin!(confirmation);
        assert!(
            tokio::time::timeout(Duration::from_millis(5), &mut confirmation)
                .await
                .is_err()
        );
        apply_report(
            &mut status,
            &serde_json::json!({"print":{"bed_target_temper":0}}),
        );
        tx.send(status).unwrap();
        drop(tx);
        assert_eq!(confirmation.await.unwrap().generation, 3);
    }

    #[tokio::test]
    async fn start_rejects_new_hms_even_if_a_later_report_clears_it() {
        let (tx, mut rx) = broadcast::channel(8);
        let mut baseline = PrinterStatus::unknown();
        apply_report(
            &mut baseline,
            &serde_json::json!({"print": {
                "gcode_state": "IDLE", "hms": [{"attr": 1, "code": 2}]
            }}),
        );
        send_report(
            &tx,
            2,
            serde_json::json!({
                "gcode_state": "IDLE", "hms": [{"attr": 1, "code": 2}]
            }),
        );
        send_report(
            &tx,
            3,
            serde_json::json!({
                "gcode_state": "IDLE", "hms": [{"attr": 83887360, "code": 65543}]
            }),
        );
        send_report(
            &tx,
            4,
            serde_json::json!({"gcode_state": "RUNNING", "hms": []}),
        );
        let error = confirm_start(&mut rx, baseline).await.unwrap_err();
        assert!(error.to_string().contains("HMS 0500-0500-0001-0007"));
        assert!(error
            .to_string()
            .contains("enable LAN Only Mode and Developer Mode on the printer"));
    }

    #[tokio::test]
    async fn start_detects_print_error_and_active_stage() {
        let (tx, mut rx) = broadcast::channel(8);
        let mut baseline = PrinterStatus::unknown();
        apply_report(
            &mut baseline,
            &serde_json::json!({"print": {
                "gcode_state": "IDLE", "mc_print_stage": "1", "print_error": 0
            }}),
        );
        send_report(&tx, 2, serde_json::json!({"print_error": 7}));
        send_report(
            &tx,
            3,
            serde_json::json!({"gcode_state": "IDLE", "mc_print_stage": "2"}),
        );
        let error = confirm_start(&mut rx, baseline.clone()).await.unwrap_err();
        assert!(error.to_string().contains("print_error 7"));
        confirm_start(&mut rx, baseline).await.unwrap();
    }

    #[tokio::test]
    async fn gcode_ignores_baseline_errors_and_detects_changed_print_error() {
        let (tx, mut rx) = broadcast::channel(8);
        let mut baseline = PrinterStatus::unknown();
        let existing = serde_json::json!({"hms": [{"attr": 1, "code": 2}], "print_error": 7});
        apply_report(&mut baseline, &serde_json::json!({"print": existing}));
        send_report(&tx, 1, serde_json::json!({"print_error": 99}));
        send_report(&tx, 2, existing);
        send_report(&tx, 3, serde_json::json!({"print_error": 0}));
        send_report(&tx, 4, serde_json::json!({"print_error": 7}));
        let error = confirm_gcode(&mut rx, baseline).await.unwrap_err();
        assert!(error.to_string().contains("raise-bed: print_error 7"));
    }

    #[tokio::test]
    async fn subscription_wait_reports_the_last_connection_error() {
        let (client, _) = AsyncClient::new(MqttOptions::new("test", "localhost", 8883), 1);
        let (_, status_rx) = watch::channel(PrinterStatus::unknown());
        let (subscription_tx, subscribed) = watch::channel(false);
        let (error_tx, connection_error) = watch::channel(None);
        let session = MqttSession {
            client,
            reports: broadcast::channel(8).0,
            pending_publishes: Default::default(),
            status_rx,
            subscribed,
            connection_error,
            seq: AtomicU64::new(1),
            serial: "TESTSERIAL".into(),
            task: Mutex::new(None),
        };
        // Closing the subscription channel ends the wait without a real broker.
        drop(subscription_tx);
        assert!(matches!(
            session.wait_subscribed().await,
            Err(ClientError::Mqtt(_))
        ));
        error_tx.send_replace(Some(connection_error_detail(
            ConnectionError::NetworkTimeout,
        )));
        error_tx.send_replace(Some(connection_error_detail(
            ConnectionError::ConnectionRefused(ConnectReturnCode::BadUserNamePassword),
        )));
        let error = session.wait_subscribed().await.unwrap_err();
        assert_eq!(error.to_string(), "mqtt: bad username or password");

        error_tx.send_replace(Some(connection_error_detail(ConnectionError::Tls(
            std::io::Error::new(std::io::ErrorKind::InvalidData, "certificate not trusted").into(),
        ))));
        let error = session.wait_subscribed().await.unwrap_err();
        assert!(matches!(error, ClientError::Tls(_)));
        assert!(error.to_string().contains("certificate not trusted"));
    }
}
