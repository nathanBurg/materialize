use std::process::Command;

fn printer() -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_materialize-printer"));
    command.env_clear();
    command
}

#[test]
fn access_code_is_environment_only() {
    for (args, success) in [
        (vec!["--help"], true),
        (vec!["fake", "--help"], true),
        (vec!["--access-code", "dummy", "status"], false),
        (vec!["status"], false),
        (
            vec![
                "--host",
                "127.0.0.1",
                "--serial",
                "TEST",
                "--model",
                "x1",
                "frame",
            ],
            false,
        ),
    ] {
        let output = printer()
            .env("PRINTER_ACCESS_CODE", "sentinel-private-code")
            .args(&args)
            .output()
            .unwrap();
        assert_eq!(output.status.success(), success);
        let text = String::from_utf8([output.stdout, output.stderr].concat()).unwrap();
        assert!(!text.contains("sentinel-private-code"));
        if success {
            assert!(!text.contains("--access-code"));
        }
        if args.last() == Some(&"frame") {
            assert!(text.contains("X1 camera disabled"));
        }
    }

    let output = printer()
        .args(["--host", "127.0.0.1", "--serial", "TEST", "status"])
        .output()
        .unwrap();
    assert!(!output.status.success());
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(text.contains("set PRINTER_ACCESS_CODE"));
    assert!(!text.contains("--access-code"));
}
