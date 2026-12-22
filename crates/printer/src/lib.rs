//! LAN client for a Bambu Lab printer (Developer Mode, MQTT, FTPS, camera).
//!
//! The public API uses owned data and plain errors so a PyO3 crate can wrap it
//! later. Bindings are not built in this pass.
//!
//! Protocol reference: OpenBambuAPI (https://github.com/Doridian/OpenBambuAPI).
//! That repository is documentation only. This crate does not depend on it.

mod camera;
mod client;
mod config;
mod crypto;
pub mod eta;
mod fake;
mod ftp;
mod mqtt;
mod protocol;
pub mod raise;

pub use camera::grab_frame;
pub use client::PrinterClient;
pub use config::{PrinterConfig, PrinterModel};
pub use crypto::install_crypto_provider;
pub use fake::{FakeOptions, FakePrinter};
pub use protocol::{project_file_body, ClientError, HmsEntry, PrinterStatus, StartOptions};
