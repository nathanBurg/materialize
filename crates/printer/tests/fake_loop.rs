use std::time::Duration;

use materialize_printer::{
    FakeOptions, FakePrinter, PrinterClient, PrinterConfig, PrinterModel, StartOptions,
};

async fn connect(model: PrinterModel) -> (FakePrinter, PrinterClient) {
    let mut opts = FakeOptions::new("TESTSERIAL", "testcode", model);
    opts.finish_delay = Duration::from_millis(50);
    connect_with(opts).await
}

async fn connect_with(opts: FakeOptions) -> (FakePrinter, PrinterClient) {
    let model = opts.model;
    let fake = FakePrinter::start(opts).await.expect("fake");
    let mut cfg = PrinterConfig::new("127.0.0.1", "TESTSERIAL", "testcode", model);
    cfg.mqtt_port = fake.mqtt_addr.port();
    cfg.ftp_port = fake.ftp_addr.port();
    cfg.camera_port = fake.camera_addr.port();
    let client = PrinterClient::connect(cfg).await.expect("connect");
    (fake, client)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a1_upload_print_and_camera() {
    let (fake, client) = connect(PrinterModel::A1).await;
    let status = client.status().await.expect("status");
    assert_eq!(status.gcode_state, "IDLE");
    assert_eq!(status.firmware.as_deref(), Some("01.07.00.00"));

    let payload = b"gcode-bytes-for-the-fake";
    client
        .upload_bytes("clip.gcode.3mf", payload)
        .await
        .expect("upload");
    assert_eq!(
        fake.uploaded("clip.gcode.3mf").as_deref(),
        Some(payload.as_slice())
    );

    let frame = client.frame().await.expect("frame");
    assert!(frame.starts_with(&[0xff, 0xd8]));

    client
        .start(StartOptions::new("clip.gcode.3mf"))
        .await
        .expect("start");
    let mut watch = client.subscribe();
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            if watch.borrow().gcode_state == "FINISH" {
                return;
            }
            watch.changed().await.expect("watch");
        }
    })
    .await
    .expect("finish");

    client.pause().await.expect("pause");
    tokio::time::timeout(
        Duration::from_secs(2),
        watch.wait_for(|status| status.gcode_state == "PAUSE"),
    )
    .await
    .expect("pause report")
    .expect("watch");
    client.stop().await.expect("stop");
    tokio::time::timeout(
        Duration::from_secs(2),
        watch.wait_for(|status| status.gcode_state == "IDLE"),
    )
    .await
    .expect("stop report")
    .expect("watch");
    let stopped = client.status().await.expect("status after stop");
    assert_eq!(stopped.gcode_state, "IDLE");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn x1_upload_uses_tls_data_and_camera_is_rejected() {
    let (fake, client) = connect(PrinterModel::X1).await;
    client
        .upload_bytes("x.gcode.3mf", b"x1-bytes")
        .await
        .expect("tls data upload");
    assert_eq!(
        fake.uploaded("x.gcode.3mf").as_deref(),
        Some(b"x1-bytes".as_slice())
    );
    let err = client.frame().await.expect_err("x1 camera");
    let text = err.to_string();
    assert!(text.contains("X1 camera disabled"), "{text}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn p1_start_reports_developer_mode_refusal() {
    let mut opts = FakeOptions::new("TESTSERIAL", "testcode", PrinterModel::P1);
    opts.reject_start = true;
    let (_fake, client) = connect_with(opts).await;
    let error = tokio::time::timeout(
        Duration::from_secs(2),
        client.start(StartOptions::new("clip.gcode.3mf")),
    )
    .await
    .expect("prompt refusal")
    .expect_err("start should be refused");
    assert!(error.to_string().contains("HMS 0500-0500-0001-0007"));
    assert!(error
        .to_string()
        .contains("enable LAN Only Mode and Developer Mode on the printer"));
    let status = client.status().await.expect("status");
    assert_eq!(status.gcode_state, "IDLE");
    assert_eq!(status.hms[0].code, 65543);
}

#[test]
fn model_ftps_flag_matches_chassis() {
    assert!(!PrinterModel::parse("a1").unwrap().ftps_data_tls());
    assert!(!PrinterModel::parse("a1-mini").unwrap().ftps_data_tls());
    assert!(PrinterModel::parse("p1s").unwrap().ftps_data_tls());
    assert!(PrinterModel::parse("x1c").unwrap().ftps_data_tls());
    assert!(PrinterModel::parse("nope").is_err());
}
