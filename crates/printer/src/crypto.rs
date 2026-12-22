//! Rustls setup for Bambu LAN services and the fake printer.

use std::sync::Arc;

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::client::verify_server_cert_signed_by_trust_anchor;
use rustls::crypto::{self, WebPkiSupportedAlgorithms};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{
    CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer, ServerName, SubjectPublicKeyInfoDer,
    UnixTime,
};
use rustls::server::ParsedCertificate;
use rustls::{
    CertificateError, ClientConfig, DigitallySignedStruct, DistinguishedName, Error, RootCertStore,
    ServerConfig, SignatureScheme,
};

use crate::config::PrinterConfig;
use crate::protocol::ClientError;

pub(crate) fn debug_enabled() -> bool {
    std::env::var_os("MATERIALIZE_PRINTER_DEBUG").as_deref() == Some(std::ffi::OsStr::new("1"))
}

pub(crate) fn debug_error(
    enabled: bool,
    service: &str,
    detail: &dyn std::fmt::Display,
    access_code: &str,
) {
    if enabled {
        let detail = detail.to_string();
        let detail = if access_code.is_empty() {
            detail
        } else {
            detail.replace(access_code, "<redacted>")
        };
        eprintln!("printer {service}: {detail}");
    }
}

pub fn install_crypto_provider() {
    let _ = rustls::crypto::ring::default_provider().install_default();
}

#[derive(Debug)]
struct PrinterVerifier {
    serial: String,
    roots: Option<RootCertStore>,
    algorithms: WebPkiSupportedAlgorithms,
}

impl ServerCertVerifier for PrinterVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        // Bambu uses the printer serial as the subject CN, even for LAN IP connections.
        let leaf = webpki::anchor_from_trusted_cert(end_entity)
            .map_err(|_| CertificateError::BadEncoding)?;
        if !subject_matches_serial(leaf.subject.as_ref(), &self.serial)
            .ok_or(CertificateError::BadEncoding)?
        {
            return Err(Error::General(
                "printer certificate common name does not match PRINTER_SERIAL".into(),
            ));
        }
        if let Some(roots) = &self.roots {
            verify_server_cert_signed_by_trust_anchor(
                &ParsedCertificate::try_from(end_entity)?,
                roots,
                intermediates,
                now,
                self.algorithms.all,
            )?;
        }
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        if ParsedCertificate::try_from(cert).is_ok() {
            return crypto::verify_tls12_signature(message, cert, dss, &self.algorithms);
        }

        // Some Bambu certificates are X.509 v1. WebPKI's end-entity parser
        // requires v3, so verify the signature with the extracted public key.
        let spki = certificate_spki(cert)?;
        let key = webpki::RawPublicKeyEntity::try_from(&spki)
            .map_err(|_| CertificateError::BadEncoding)?;
        let (_, algorithms) = self
            .algorithms
            .mapping
            .iter()
            .find(|(scheme, _)| *scheme == dss.scheme)
            .ok_or(rustls::PeerMisbehaved::SignedHandshakeWithUnadvertisedSigScheme)?;
        for algorithm in *algorithms {
            match key.verify_signature(*algorithm, message, dss.signature()) {
                Ok(()) => return Ok(HandshakeSignatureValid::assertion()),
                Err(webpki::Error::UnsupportedSignatureAlgorithmForPublicKeyContext(_)) => {}
                Err(_) => return Err(CertificateError::BadSignature.into()),
            }
        }
        Err(CertificateError::BadSignature.into())
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        let spki = certificate_spki(cert)?;
        crypto::verify_tls13_signature_with_raw_key(message, &spki, dss, &self.algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.algorithms.supported_schemes()
    }
}

fn certificate_spki(cert: &CertificateDer<'_>) -> Result<SubjectPublicKeyInfoDer<'static>, Error> {
    let leaf = webpki::anchor_from_trusted_cert(cert).map_err(|_| CertificateError::BadEncoding)?;
    // TrustAnchor exposes the SPKI contents. Restore the outer DER SEQUENCE.
    let spki = DistinguishedName::in_sequence(leaf.subject_public_key_info.as_ref());
    Ok(SubjectPublicKeyInfoDer::from(spki.as_ref().to_vec()))
}

fn subject_matches_serial(mut subject: &[u8], serial: &str) -> Option<bool> {
    let mut common_name = None;
    while !subject.is_empty() {
        let (0x31, mut rdn) = read_der(&mut subject)? else {
            return None;
        };
        while !rdn.is_empty() {
            let (0x30, mut attribute) = read_der(&mut rdn)? else {
                return None;
            };
            let (0x06, oid) = read_der(&mut attribute)? else {
                return None;
            };
            let (tag, value) = read_der(&mut attribute)?;
            if !attribute.is_empty() {
                return None;
            }
            // id-at-commonName (2.5.4.3). Accept one unambiguous CN.
            if oid == [0x55, 0x04, 0x03] {
                if common_name.is_some() {
                    return Some(false);
                }
                common_name = Some(match tag {
                    // UTF8String, PrintableString, TeletexString, IA5String
                    0x0c | 0x13 | 0x14 | 0x16 => value == serial.as_bytes(),
                    // BMPString and UniversalString are big-endian.
                    0x1e => value
                        .iter()
                        .copied()
                        .eq(serial.encode_utf16().flat_map(u16::to_be_bytes)),
                    0x1c => value
                        .iter()
                        .copied()
                        .eq(serial.chars().flat_map(|c| u32::from(c).to_be_bytes())),
                    _ => false,
                });
            }
        }
    }
    Some(common_name.unwrap_or(false))
}

fn read_der<'a>(input: &mut &'a [u8]) -> Option<(u8, &'a [u8])> {
    let (&tag, rest) = input.split_first()?;
    let (&length, mut rest) = rest.split_first()?;
    let length = if length < 128 {
        usize::from(length)
    } else {
        let (bytes, remaining) = rest.split_at_checked(usize::from(length & 0x7f))?;
        rest = remaining;
        if bytes.first().copied()? == 0 || bytes.len() > size_of::<usize>() {
            return None;
        }
        let length = bytes
            .iter()
            .fold(0usize, |n, &byte| (n << 8) | usize::from(byte));
        if length < 128 {
            return None;
        }
        length
    };
    let (value, remaining) = rest.split_at_checked(length)?;
    *input = remaining;
    Some((tag, value))
}

pub fn printer_client_config(cfg: &PrinterConfig) -> Result<Arc<ClientConfig>, ClientError> {
    install_crypto_provider();
    let provider = crypto::CryptoProvider::get_default().expect("crypto provider installed");
    let roots = if let Some(path) = &cfg.ca_file {
        let ca_error = |err: &dyn std::fmt::Display| {
            ClientError::Tls(format!("PRINTER_CA_FILE ({}): {err}", path.display()))
        };
        let mut roots = RootCertStore::empty();
        for cert in CertificateDer::pem_file_iter(path).map_err(|err| ca_error(&err))? {
            roots
                .add(cert.map_err(|err| ca_error(&err))?)
                .map_err(|err| ca_error(&err))?;
        }
        if roots.is_empty() {
            return Err(ca_error(&"no PEM certificates found"));
        }
        Some(roots)
    } else {
        None
    };
    let config = ClientConfig::builder()
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(PrinterVerifier {
            serial: cfg.serial.clone(),
            roots,
            algorithms: provider.signature_verification_algorithms,
        }))
        .with_no_client_auth();
    Ok(Arc::new(config))
}

pub fn server_name(host: &str) -> Result<ServerName<'static>, ClientError> {
    ServerName::try_from(host.to_string()).map_err(|err| ClientError::Tls(err.to_string()))
}

pub fn self_signed_server_config(serial: &str) -> Result<Arc<ServerConfig>, ClientError> {
    install_crypto_provider();
    let key_pair = rcgen::KeyPair::generate().map_err(|err| ClientError::Tls(err.to_string()))?;
    let mut params = rcgen::CertificateParams::default();
    params
        .distinguished_name
        .push(rcgen::DnType::CommonName, serial);
    let cert = params
        .self_signed(&key_pair)
        .map_err(|err| ClientError::Tls(err.to_string()))?;
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key_pair.serialize_der()));
    let config = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(vec![cert.der().clone()], key)
        .map_err(|err| ClientError::Tls(err.to_string()))?;
    Ok(Arc::new(config))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::PrinterModel;
    use tokio_rustls::{TlsAcceptor, TlsConnector};

    async fn handshake(serial: &str, server: Arc<ServerConfig>) -> Result<(), std::io::Error> {
        let cfg = PrinterConfig::new("127.0.0.1", serial, "testcode", PrinterModel::P1);
        let connector = TlsConnector::from(printer_client_config(&cfg).unwrap());
        let acceptor = TlsAcceptor::from(server);
        let (client, server) = tokio::io::duplex(4096);
        let (client_result, _) = tokio::join!(
            connector.connect(server_name(&cfg.host).unwrap(), client),
            acceptor.accept(server),
        );
        client_result.map(|_| ())
    }

    #[tokio::test]
    async fn accepts_self_signed_certificate_with_matching_serial() {
        handshake(
            "TESTSERIAL",
            self_signed_server_config("TESTSERIAL").unwrap(),
        )
        .await
        .unwrap();
    }

    #[tokio::test]
    async fn rejects_certificate_with_different_serial() {
        let err = handshake(
            "TESTSERIAL",
            self_signed_server_config("OTHERSERIAL").unwrap(),
        )
        .await
        .unwrap_err();
        assert!(err
            .to_string()
            .contains("common name does not match PRINTER_SERIAL"));
    }

    #[test]
    fn configured_ca_must_sign_the_leaf() {
        install_crypto_provider();
        let mut ca_params = rcgen::CertificateParams::default();
        ca_params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Unconstrained);
        let ca_key = rcgen::KeyPair::generate().unwrap();
        let ca = ca_params.self_signed(&ca_key).unwrap();

        let mut leaf_params = rcgen::CertificateParams::default();
        leaf_params
            .distinguished_name
            .push(rcgen::DnType::CommonName, "TESTSERIAL");
        let leaf_key = rcgen::KeyPair::generate().unwrap();
        let leaf = leaf_params
            .clone()
            .signed_by(&leaf_key, &ca, &ca_key)
            .unwrap();
        let untrusted = leaf_params.self_signed(&leaf_key).unwrap();

        let mut roots = RootCertStore::empty();
        roots.add(ca.der().clone()).unwrap();
        let verifier = PrinterVerifier {
            serial: "TESTSERIAL".into(),
            roots: Some(roots),
            algorithms: crypto::ring::default_provider().signature_verification_algorithms,
        };
        let name = server_name("127.0.0.1").unwrap();
        let now = UnixTime::now();
        verifier
            .verify_server_cert(leaf.der(), &[], &name, &[], now)
            .unwrap();
        assert!(matches!(
            verifier.verify_server_cert(untrusted.der(), &[], &name, &[], now),
            Err(Error::InvalidCertificate(CertificateError::UnknownIssuer))
        ));
    }
}
