//! Read-only finish estimates from printer status and sliced archives.

use std::collections::{BTreeMap, BTreeSet};
use std::io::{Read, Seek};
use std::path::Path;
use std::time::{Duration, SystemTime};

use serde::Serialize;
use time::OffsetDateTime;

use crate::{ClientError, PrinterStatus};

#[derive(Debug, Serialize)]
pub struct Estimate {
    pub estimate_source: &'static str,
    /// Set only for the slice fallback: ceil(remaining_seconds / 60), so it agrees with remaining_seconds.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub remaining_minutes: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub remaining_seconds: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub estimated_finish_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub check_at: Option<String>,
    pub next_step: &'static str,
}

fn is_printing(state: &str) -> bool {
    matches!(state, "RUNNING" | "PREPARE" | "SLICING")
}

pub fn has_live_estimate(status: &PrinterStatus) -> bool {
    is_printing(&status.gcode_state.to_ascii_uppercase()) && status.remaining_minutes > Some(0)
}

pub fn estimate(status: &PrinterStatus, now: SystemTime, slice_seconds: Option<i64>) -> Estimate {
    let state = status.gcode_state.to_ascii_uppercase();
    let (estimate_source, remaining_seconds) = if has_live_estimate(status) {
        (
            "live",
            status.remaining_minutes.map(|m| m.saturating_mul(60)),
        )
    } else if is_printing(&state) && matches!(status.remaining_minutes, None | Some(0)) {
        let remaining = slice_seconds.filter(|&seconds| seconds > 0).map(|seconds| {
            let percent_left = 100 - status.percent.unwrap_or(0).clamp(0, 100);
            (i128::from(seconds) * i128::from(percent_left) / 100) as i64
        });
        (
            if remaining.is_some() { "slice" } else { "none" },
            remaining,
        )
    } else {
        ("none", None)
    };

    let finish =
        remaining_seconds.and_then(|seconds| now.checked_add(Duration::from_secs(seconds as u64)));
    let check_at = finish.zip(remaining_seconds).and_then(|(finish, seconds)| {
        finish.checked_add(Duration::from_secs((seconds / 20).max(300) as u64))
    });
    let estimated_finish_at = finish.and_then(timestamp);
    let check_at = check_at.and_then(timestamp);
    let next_step = match state.as_str() {
        "FINISH" => "Take the finish photo with materialize-printer raise-bed --gcode-3mf <plate> --clearance-mm 10 --park --frame-out <jpg>, log the plate complete, notify the human to clear the plate, and wait for them to confirm before starting the next plate.",
        "FAILED" => "Take a photo with frame --out <jpg> and notify the human with the photo and the HMS list. Do not start the next plate.",
        _ if check_at.is_some() => "Set a one-time timer in your agent platform for check_at. Do not sleep or poll in a loop. When it fires, run materialize-printer status.",
        _ if remaining_seconds.is_some() => "The estimated finish time is outside the supported timestamp range.",
        _ if is_printing(&state) => "No estimate yet. Run materialize-printer eta --gcode-3mf <plate.gcode.3mf> (read-only), then set a one-time timer for check_at.",
        _ => "No print is running.",
    };
    let remaining_minutes = if estimate_source == "slice" {
        remaining_seconds.map(|seconds| {
            let seconds = i128::from(seconds.max(0));
            ((seconds + 59) / 60) as i64
        })
    } else {
        None
    };
    Estimate {
        estimate_source,
        remaining_minutes,
        remaining_seconds,
        estimated_finish_at,
        check_at,
        next_step,
    }
}

fn timestamp(instant: SystemTime) -> Option<String> {
    // Convert via Unix seconds so out-of-range SystemTime values return None.
    let seconds = match instant.duration_since(SystemTime::UNIX_EPOCH) {
        Ok(duration) => i64::try_from(duration.as_secs()).ok()?,
        Err(error) => {
            let duration = error.duration();
            let seconds = i64::try_from(duration.as_secs()).ok()?;
            -seconds - i64::from(duration.subsec_nanos() != 0)
        }
    };
    let offset_minutes = local_offset_minutes(seconds);
    let local =
        OffsetDateTime::from_unix_timestamp(seconds.checked_add(i64::from(offset_minutes) * 60)?)
            .ok()?;
    if !(0..=9999).contains(&local.year()) {
        return None;
    }
    let sign = if offset_minutes < 0 { '-' } else { '+' };
    let offset = offset_minutes.abs();
    Some(format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}{sign}{:02}:{:02}",
        local.year(),
        u8::from(local.month()),
        local.day(),
        local.hour(),
        local.minute(),
        local.second(),
        offset / 60,
        offset % 60
    ))
}

#[cfg(any(
    target_os = "linux",
    target_os = "macos",
    target_os = "android",
    target_os = "freebsd",
    target_os = "dragonfly",
    target_os = "netbsd",
    target_os = "openbsd"
))]
fn local_offset_minutes(seconds: i64) -> i32 {
    fn offset(seconds: i64) -> Option<i32> {
        let seconds = libc::time_t::try_from(i128::from(seconds)).ok()?;
        let mut local = std::mem::MaybeUninit::<libc::tm>::uninit();
        // localtime_r initializes the caller-owned buffer on success.
        unsafe {
            if libc::localtime_r(&seconds, local.as_mut_ptr()).is_null() {
                return None;
            }
            i32::try_from(local.assume_init().tm_gmtoff / 60).ok()
        }
    }

    offset(seconds)
        .filter(|minutes| (-1439..=1439).contains(minutes))
        .unwrap_or(0)
}

#[cfg(not(any(
    target_os = "linux",
    target_os = "macos",
    target_os = "android",
    target_os = "freebsd",
    target_os = "dragonfly",
    target_os = "netbsd",
    target_os = "openbsd"
)))]
fn local_offset_minutes(_seconds: i64) -> i32 {
    0
}

/// Read the selected plate estimate, or the largest available estimate.
pub fn read_slice_file(path: &Path, plate: Option<u32>) -> Result<i64, ClientError> {
    std::fs::File::open(path)
        .map_err(ClientError::from)
        .and_then(|file| read_slice_estimate(file, plate))
        .map_err(|error| {
            ClientError::Message(format!("slice estimate for {}: {error}", path.display()))
        })
}

pub fn read_slice_estimate(
    reader: impl Read + Seek,
    plate: Option<u32>,
) -> Result<i64, ClientError> {
    const CONFIG_LIMIT: u64 = 3 * 1024 * 1024;
    const HEADER_LIMIT: u64 = 64 * 1024;
    const CONFIG_NAME: &str = "Metadata/slice_info.config";

    let zip_error = |error| ClientError::Message(format!("invalid gcode.3mf: {error}"));
    let mut archive = zip::ZipArchive::new(reader).map_err(zip_error)?;
    let mut plates: BTreeSet<u32> = archive
        .file_names()
        .filter_map(|name| {
            name.strip_prefix("Metadata/plate_")?
                .strip_suffix(".gcode")?
                .parse()
                .ok()
        })
        .collect();
    let mut predictions = BTreeMap::new();
    match archive.by_name(CONFIG_NAME) {
        Ok(file) => {
            let mut config = String::new();
            file.take(CONFIG_LIMIT + 1).read_to_string(&mut config)?;
            if config.len() as u64 > CONFIG_LIMIT {
                return Err(ClientError::Message(
                    "slice_info.config exceeds 3 MiB".into(),
                ));
            }
            for block in config.split("</plate>") {
                let Some((_, block)) = block.rsplit_once("<plate") else {
                    continue;
                };
                let mut index = None;
                let mut prediction = None;
                for tag in block
                    .split("<metadata")
                    .skip(1)
                    .filter_map(|tag| tag.split_once('>'))
                {
                    match attribute(tag.0, "key") {
                        Some("index") => {
                            index = attribute(tag.0, "value").and_then(|value| value.parse().ok())
                        }
                        Some("prediction") => {
                            prediction = attribute(tag.0, "value")
                                .and_then(|value| value.parse::<i64>().ok())
                                .filter(|&value| value > 0)
                        }
                        _ => {}
                    }
                }
                if let Some(index) = index {
                    plates.insert(index);
                    if let Some(prediction) = prediction {
                        predictions.insert(index, prediction);
                    }
                }
            }
        }
        Err(zip::result::ZipError::FileNotFound) => {}
        Err(error) => return Err(zip_error(error)),
    }

    if let Some(plate) = plate {
        if !plates.contains(&plate) {
            return Err(ClientError::Message(format!("unknown plate {plate}")));
        }
        plates.retain(|&index| index == plate);
    }

    let mut largest = None;
    for index in plates {
        let seconds = if let Some(&seconds) = predictions.get(&index) {
            Some(seconds)
        } else {
            match archive.by_name(&format!("Metadata/plate_{index}.gcode")) {
                Ok(file) => {
                    let mut bytes = Vec::new();
                    file.take(HEADER_LIMIT).read_to_end(&mut bytes)?;
                    // At the read limit the last line may be only partially present.
                    if bytes.len() as u64 == HEADER_LIMIT && !bytes.ends_with(b"\n") {
                        bytes.truncate(
                            bytes
                                .iter()
                                .rposition(|&byte| byte == b'\n')
                                .map_or(0, |i| i + 1),
                        );
                    }
                    header_estimate(&String::from_utf8_lossy(&bytes))
                }
                Err(zip::result::ZipError::FileNotFound) => None,
                Err(error) => return Err(zip_error(error)),
            }
        };
        largest = largest.max(seconds);
    }
    largest.ok_or_else(|| ClientError::Message("no print time estimate in gcode.3mf".into()))
}

fn attribute<'a>(mut tag: &'a str, name: &str) -> Option<&'a str> {
    loop {
        let (key, tail) = tag.split_once('=')?;
        let tail = tail.trim_start();
        let quote = tail.chars().next().filter(|ch| matches!(ch, '\'' | '"'))?;
        let (value, rest) = tail[1..].split_once(quote)?;
        if key.trim() == name {
            return Some(value);
        }
        tag = rest;
    }
}

fn header_estimate(header: &str) -> Option<i64> {
    let comments = || {
        header
            .lines()
            .filter_map(|line| line.trim_start().strip_prefix(';'))
    };
    comments()
        .filter_map(|line| line.split_once("total estimated time:"))
        .find_map(|(_, value)| duration_text(value))
        .or_else(|| {
            comments()
                .filter_map(|line| {
                    line.trim_start()
                        .strip_prefix("estimated printing time (normal mode)")
                })
                .filter_map(|line| line.trim_start().strip_prefix('='))
                .find_map(duration_text)
        })
}

fn duration_text(value: &str) -> Option<i64> {
    let mut seconds = 0_i64;
    for token in value.split(';').next()?.split_whitespace() {
        let (digits, unit) = token.split_at_checked(token.len().checked_sub(1)?)?;
        let multiplier = match unit {
            "d" => 86400,
            "h" => 3600,
            "m" => 60,
            "s" => 1,
            _ => return None,
        };
        let amount = digits.parse::<u32>().ok()?;
        seconds = seconds.checked_add(i64::from(amount) * multiplier)?;
    }
    (seconds > 0).then_some(seconds)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Cursor, Write};

    const NOW: u64 = 1_797_000_000;

    fn fixed_now() -> SystemTime {
        SystemTime::UNIX_EPOCH + Duration::from_secs(NOW)
    }

    #[test]
    fn live_eta_uses_floor_and_percentage_buffers() {
        let mut status = PrinterStatus::unknown();
        for state in ["RUNNING", "PREPARE", "SLICING"] {
            status.gcode_state = state.into();
            for (minutes, buffer) in [(77, 300), (240, 720)] {
                status.remaining_minutes = Some(minutes);
                let eta = estimate(&status, fixed_now(), Some(10));
                let seconds = minutes * 60;
                let finish = fixed_now() + Duration::from_secs(seconds as u64);
                assert_eq!(eta.estimate_source, "live");
                assert_eq!(eta.remaining_seconds, Some(seconds));
                assert_eq!(eta.estimated_finish_at, timestamp(finish));
                assert_eq!(
                    eta.check_at,
                    timestamp(finish + Duration::from_secs(buffer))
                );
                assert!(eta.next_step.contains("one-time timer"));
            }
        }
        let stamp = timestamp(fixed_now()).unwrap();
        assert_eq!(stamp.len(), 25);
        for (index, separator) in [
            (4, "-"),
            (7, "-"),
            (10, "T"),
            (13, ":"),
            (16, ":"),
            (22, ":"),
        ] {
            assert_eq!(&stamp[index..index + 1], separator);
        }
        assert!(matches!(&stamp[19..20], "+" | "-"));
    }

    #[test]
    fn inactive_states_omit_timestamps_and_include_state_hint() {
        let mut status = PrinterStatus::unknown();
        status.remaining_minutes = Some(77);
        for (state, hint) in [
            ("FINISH", "raise-bed"),
            ("FAILED", "HMS list"),
            ("IDLE", "No print is running."),
            ("PAUSE", "No print is running."),
            ("UNKNOWN", "No print is running."),
        ] {
            status.gcode_state = state.into();
            let eta = estimate(&status, fixed_now(), Some(600));
            assert!(eta.next_step.contains(hint));
            let value = serde_json::to_value(eta).unwrap();
            assert_eq!(value["estimate_source"], "none");
            assert!(value.get("estimated_finish_at").is_none());
            assert!(value.get("check_at").is_none());
        }
    }

    #[test]
    fn slice_estimate_scales_by_clamped_percent() {
        let mut status = PrinterStatus::unknown();
        status.gcode_state = "PREPARE".into();
        for minutes in [None, Some(0)] {
            status.remaining_minutes = minutes;
            for (percent, expected) in [
                (None, 600),
                (Some(-1), 600),
                (Some(55), 270),
                (Some(101), 0),
            ] {
                status.percent = percent;
                let eta = estimate(&status, fixed_now(), Some(600));
                assert_eq!(eta.estimate_source, "slice");
                assert_eq!(eta.remaining_seconds, Some(expected));
            }
        }
        let eta = estimate(&status, fixed_now(), None);
        assert_eq!(eta.estimate_source, "none");
        assert!(eta.next_step.contains("No estimate yet"));
    }

    #[test]
    fn slice_fallback_minutes_are_the_ceiling_of_seconds() {
        let mut status = PrinterStatus::unknown();
        status.gcode_state = "PREPARE".into();
        status.remaining_minutes = Some(0);
        for (slice_seconds, minutes) in [(11215, 187), (60, 1), (61, 2), (1, 1)] {
            let eta = estimate(&status, fixed_now(), Some(slice_seconds));
            assert_eq!(eta.estimate_source, "slice");
            assert_eq!(eta.remaining_seconds, Some(slice_seconds));
            assert_eq!(eta.remaining_minutes, Some(minutes));
        }
        // Live and none keep the printer's own remaining_minutes in the status JSON.
        status.gcode_state = "RUNNING".into();
        status.remaining_minutes = Some(12);
        assert_eq!(estimate(&status, fixed_now(), None).remaining_minutes, None);
    }

    #[test]
    fn archive_estimates_use_metadata_then_headers_and_select_plates() {
        let mut writer = zip::ZipWriter::new(Cursor::new(Vec::new()));
        for (path, contents) in [
            (
                "Metadata/slice_info.config",
                r#"<config><plate>
                <metadata key="index" value="1"/>
                <metadata value='11215' key = 'prediction'/>
                </plate></config>"#,
            ),
            (
                "Metadata/plate_1.gcode",
                "; estimated printing time (normal mode) = 2d\n",
            ),
            (
                "Metadata/plate_2.gcode",
                "; model printing time: 3h 0m 38s; total estimated time: 3h 6m 56s\n",
            ),
            (
                "Metadata/plate_3.gcode",
                "; estimated printing time (normal mode) = 1d 1h 2m 3s\n",
            ),
        ] {
            writer
                .start_file(path, zip::write::SimpleFileOptions::default())
                .unwrap();
            writer.write_all(contents.as_bytes()).unwrap();
        }
        let archive = writer.finish().unwrap().into_inner();
        for (plate, expected) in [
            (Some(1), 11215),
            (Some(2), 11216),
            (Some(3), 90123),
            (None, 90123),
        ] {
            assert_eq!(
                read_slice_estimate(Cursor::new(&archive), plate).unwrap(),
                expected
            );
        }
        assert!(read_slice_estimate(Cursor::new(&archive), Some(4))
            .unwrap_err()
            .to_string()
            .contains("unknown plate 4"));
        assert!(read_slice_estimate(Cursor::new(b"bad zip"), None).is_err());
    }
}
