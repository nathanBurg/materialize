use std::process::exit;

use materialize_gateway::{listen, AppState};
use materialize_printer::{install_crypto_provider, PrinterClient, PrinterConfig};

#[tokio::main]
async fn main() {
    install_crypto_provider();
    if let Err(err) = run().await {
        println!(
            "{}",
            serde_json::json!({"ok": false, "error": err.to_string()})
        );
        let _ = std::io::Write::flush(&mut std::io::stdout());
        exit(1);
    }
}

fn bind_address(configured: Option<String>) -> String {
    configured.unwrap_or_else(|| "127.0.0.1:8080".to_string())
}

async fn run() -> Result<(), materialize_printer::ClientError> {
    let config = PrinterConfig::from_env()?;
    let token = std::env::var("MATERIALIZE_GATEWAY_TOKEN").map_err(|_| {
        materialize_printer::ClientError::Message("set MATERIALIZE_GATEWAY_TOKEN".into())
    })?;
    let bind = bind_address(std::env::var("MATERIALIZE_GATEWAY_BIND").ok());
    let rate: u32 = std::env::var("MATERIALIZE_RATE_PER_MINUTE")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(60);
    let max_upload: usize = std::env::var("MATERIALIZE_MAX_UPLOAD_BYTES")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(64 * 1024 * 1024);
    let printer = PrinterClient::connect(config).await?;
    let state = AppState::new(printer, token, rate, max_upload);
    listen(state, &bind).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_bind_is_loopback() {
        assert_eq!(bind_address(None), "127.0.0.1:8080");
    }
}
