//! Plan a P1S bed move using the tallest reported part height.

use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom};
use std::path::Path;

use crate::ClientError;

pub const Z_MAX_MM: f64 = 248.0;
pub const MIN_CLEARANCE_MM: f64 = 10.0;
pub const DEFAULT_CLEARANCE_MM: f64 = 20.0;
pub const FEEDRATE_MM_MIN: u32 = 600;
pub const DEFAULT_PARK_MM: f64 = 250.0;
// The P1S Orca profile lists a 0x0 to 256x256 printable area. Its end G-code
// uses X65 Y245 and a wipe/safe position at Y265 outside that area.
pub const PARK_MIN_MM: f64 = 0.0;
pub const PARK_MAX_MM: f64 = 256.0;

// Community-documented Bambu home_flag bits. This is best-effort telemetry.
const X_HOMED_MASK: i64 = 0x1;
const Y_HOMED_MASK: i64 = 0x2;
const Z_HOMED_MASK: i64 = 4;
const MAX_GCODE_BYTES: u64 = 512 * 1024 * 1024;
const MAX_LINE_BYTES: u64 = 1024 * 1024;

#[derive(Clone, Copy)]
pub struct ParkPosition {
    x_mm: f64,
    y_mm: f64,
}

impl ParkPosition {
    pub fn new(x_mm: f64, y_mm: f64) -> Result<Self, ClientError> {
        Ok(Self {
            x_mm: park_coordinate("--park-x", x_mm)?,
            y_mm: park_coordinate("--park-y", y_mm)?,
        })
    }

    pub fn coordinates(self) -> (f64, f64) {
        (self.x_mm, self.y_mm)
    }
}

fn park_coordinate(flag: &str, mm: f64) -> Result<f64, ClientError> {
    if !(PARK_MIN_MM..=PARK_MAX_MM).contains(&mm) {
        return Err(ClientError::Message(format!(
            "{flag} must be finite and within {PARK_MIN_MM}..={PARK_MAX_MM} mm"
        )));
    }
    // Store the transmitted coordinate so the JSON and G-code agree.
    Ok((mm * 100.0).round().abs() / 100.0)
}

fn format_park_coordinate(mm: f64) -> String {
    format!("{mm:.2}")
        .trim_end_matches('0')
        .trim_end_matches('.')
        .into()
}

pub struct RaisePlan {
    pub part_height_mm: f64,
    pub clearance_mm: f64,
    pub target_z_mm: f64,
    pub gcode: Vec<String>,
}

impl RaisePlan {
    pub fn new(
        measured_height: Option<f64>,
        gcode_height: Option<f64>,
        clearance_mm: f64,
    ) -> Result<Self, ClientError> {
        let part_height_mm = match (measured_height, gcode_height) {
            (None, None) => return Err(message("provide --part-height-mm or --gcode-3mf")),
            (Some(height), None) | (None, Some(height)) => validate_height(height)?,
            (Some(measured), Some(gcode)) => {
                validate_height(measured)?.max(validate_height(gcode)?)
            }
        };
        if !clearance_mm.is_finite() || clearance_mm < MIN_CLEARANCE_MM {
            return Err(message("clearance must be finite and at least 10 mm"));
        }
        if Z_MAX_MM - part_height_mm < MIN_CLEARANCE_MM {
            return Err(message(
                "part is too tall to leave 10 mm clearance at Z=248 mm",
            ));
        }

        let target = (part_height_mm + clearance_mm).min(Z_MAX_MM);
        // Round the transmitted Z upward so formatting cannot reduce clearance.
        let mut cents = (target * 100.0).ceil() as u32;
        let rounded = f64::from(cents) / 100.0;
        if rounded < target || rounded - MIN_CLEARANCE_MM < part_height_mm {
            cents += 1;
        }
        let target_z_mm = f64::from(cents) / 100.0;
        Ok(Self {
            part_height_mm,
            clearance_mm: target_z_mm - part_height_mm,
            target_z_mm,
            gcode: move_gcode(target_z_mm, None),
        })
    }

    pub fn with_park(mut self, park: ParkPosition) -> Self {
        self.gcode = move_gcode(self.target_z_mm, Some(park));
        self
    }
}

fn move_gcode(target_z_mm: f64, park: Option<ParkPosition>) -> Vec<String> {
    let mut gcode = Vec::with_capacity(4);
    gcode.push("G90".into());
    // Raise Z to the safe target before any XY move.
    gcode.push(format!("G1 Z{target_z_mm:.2} F{FEEDRATE_MM_MIN}"));
    if let Some(park) = park {
        let (x, y) = park.coordinates();
        gcode.push(format!(
            "G1 X{} Y{} F6000",
            format_park_coordinate(x),
            format_park_coordinate(y)
        ));
    }
    gcode.push("M400".into());
    gcode
}

pub fn plan_for_run(
    dry_run: bool,
    measured_height: Option<f64>,
    gcode_height: Option<f64>,
    clearance_mm: f64,
) -> Result<RaisePlan, ClientError> {
    if !dry_run && gcode_height.is_none() {
        return Err(message(
            "live raise-bed requires --gcode-3mf (the sliced plate that was printed); \
             --part-height-mm alone is only allowed with --dry-run",
        ));
    }
    RaisePlan::new(measured_height, gcode_height, clearance_mm)
}

pub fn check_status(state: &str, home_flag: Option<i64>) -> Result<(), ClientError> {
    check_status_for_move(state, home_flag, false)
}

pub fn check_status_for_move(
    state: &str,
    home_flag: Option<i64>,
    park: bool,
) -> Result<(), ClientError> {
    if !["FINISH", "IDLE", "FAILED"]
        .iter()
        .any(|allowed| state.eq_ignore_ascii_case(allowed))
    {
        return Err(ClientError::Message(format!(
            "refusing to raise bed in printer state {state:?}; expected FINISH, IDLE, or FAILED"
        )));
    }
    let homed = home_flag.filter(|&flag| flag >= 0).unwrap_or(0);
    if park {
        let missing = match (homed & X_HOMED_MASK == 0, homed & Y_HOMED_MASK == 0) {
            (true, true) => Some("X and Y axes are"),
            (true, false) => Some("X axis is"),
            (false, true) => Some("Y axis is"),
            (false, false) => None,
        };
        if let Some(axes) = missing {
            return Err(ClientError::Message(format!(
                "{axes} not known to be homed. This command will not send G28."
            )));
        }
    }
    if homed & Z_HOMED_MASK == 0 {
        return Err(message(
            "Z axis is not known to be homed or the printer did not report it. \
             This command will not send G28: on a P1S, homing Z raises the bed into the nozzle \
             and would crash into the part. Lift/remove the part or home from the printer screen \
             with the bed clear.",
        ));
    }
    Ok(())
}

pub fn read_plate_height(path: &Path, plate: u32) -> Result<f64, ClientError> {
    Ok(read_plate_height_details(path, Some(plate))?.height_mm)
}

#[derive(Debug)]
pub struct PlateHeight {
    pub height_mm: f64,
    pub source_detail: &'static str,
    pub warning: Option<String>,
    pub plates_considered: Vec<u32>,
}

#[derive(Debug)]
struct GcodeHeight {
    height_mm: f64,
    source_detail: &'static str,
    warning: Option<String>,
}

pub fn read_plate_height_details(
    path: &Path,
    plate: Option<u32>,
) -> Result<PlateHeight, ClientError> {
    plate_height(File::open(path)?, plate)
}

fn plate_height(archive: impl Read + Seek, plate: Option<u32>) -> Result<PlateHeight, ClientError> {
    let mut zip = zip::ZipArchive::new(archive)
        .map_err(|err| message(&format!("cannot read --gcode-3mf archive: {err}")))?;
    let mut entries = Vec::new();
    for name in zip.file_names() {
        let basename = name.rsplit(['/', '\\']).next().unwrap_or_default();
        let lowercase = basename.to_ascii_lowercase();
        let Some(digits) = lowercase
            .strip_prefix("plate_")
            .and_then(|suffix| suffix.strip_suffix(".gcode"))
        else {
            continue;
        };
        if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
            continue;
        }
        if basename != lowercase || name.strip_prefix("Metadata/") != Some(basename) {
            return Err(message(&format!(
                "unexpected plate G-code entry {name} in --gcode-3mf"
            )));
        }
        if plate.is_none() {
            let number = digits.parse::<u32>().map_err(|err| {
                message(&format!(
                    "cannot read plate entry {name} from --gcode-3mf: {err}"
                ))
            })?;
            entries.push((number, name.to_owned()));
        }
    }
    if let Some(plate) = plate {
        entries.push((plate, format!("Metadata/plate_{plate}.gcode")));
    }
    entries.sort_unstable();
    if entries.is_empty() {
        return Err(message("no plate G-code entries found in --gcode-3mf"));
    }

    let mut height_mm: f64 = 0.0;
    let mut source_detail = "max_across_plates";
    let mut plates_considered = Vec::with_capacity(entries.len());
    let mut warnings = Vec::new();
    for (number, name) in &entries {
        let plate_error = |err: &dyn std::fmt::Display| {
            message(&format!(
                "cannot read plate {number} ({name}) from --gcode-3mf: {err}"
            ))
        };
        let entry = zip.by_name(name).map_err(|err| plate_error(&err))?;
        if entry.size() > MAX_GCODE_BYTES {
            return Err(plate_error(&"plate G-code exceeds the 512 MiB limit"));
        }
        let height = gcode_height(BufReader::new(entry)).map_err(|err| plate_error(&err))?;
        height_mm = height_mm.max(height.height_mm);
        if entries.len() == 1 {
            source_detail = height.source_detail;
        }
        if let Some(warning) = height.warning {
            warnings.push(format!("plate {number}: {warning}"));
        }
        plates_considered.push(*number);
    }
    let directory_start = zip.central_directory_start();
    let entry_count = zip.len();
    check_central_directory(zip.into_inner(), directory_start, entry_count)?;
    plates_considered.dedup();
    Ok(PlateHeight {
        height_mm,
        source_detail,
        warning: (!warnings.is_empty()).then(|| warnings.join("; ")),
        plates_considered,
    })
}

// ZipArchive indexes entries by name, so duplicate names can hide an earlier
// plate. Count central directory records before trusting the selected heights.
fn check_central_directory(
    mut archive: impl Read + Seek,
    start: u64,
    entry_count: usize,
) -> Result<(), ClientError> {
    const FILE_HEADER_SIGNATURE: [u8; 4] = *b"PK\x01\x02";
    archive.seek(SeekFrom::Start(start))?;
    let mut header = [0; 46];
    for _ in 0..entry_count {
        archive.read_exact(&mut header)?;
        if header[..4] != FILE_HEADER_SIGNATURE {
            return Err(message("invalid central directory in --gcode-3mf"));
        }
        // The variable fields are filename, extra data, and file comment.
        let variable_size: i64 = header[28..34]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|&field| i64::from(u16::from_le_bytes(field)))
            .sum();
        archive.seek(SeekFrom::Current(variable_size))?;
    }
    let mut signature = [0; 4];
    archive.read_exact(&mut signature)?;
    if signature == FILE_HEADER_SIGNATURE {
        return Err(message(
            "duplicate filenames in --gcode-3mf central directory",
        ));
    }
    Ok(())
}

fn gcode_height(reader: impl BufRead) -> Result<GcodeHeight, ClientError> {
    let mut reader = reader.take(MAX_GCODE_BYTES + 1);
    let mut line = String::new();
    let mut height: f64 = 0.0;
    let mut layers = false;
    let mut ended = false;
    let mut header_height: Option<f64> = None;
    let mut absolute = true;
    let mut orca_layer_z = None;
    let mut pending_hop: Option<(f64, f64)> = None;

    loop {
        line.clear();
        let bytes = (&mut reader)
            .take(MAX_LINE_BYTES + 1)
            .read_line(&mut line)?;
        if bytes == 0 {
            break;
        }
        if reader.limit() == 0 {
            return Err(message("plate G-code exceeds the 512 MiB limit"));
        }
        if bytes as u64 > MAX_LINE_BYTES {
            return Err(message("plate G-code contains a line longer than 1 MiB"));
        }
        if ended {
            continue;
        }

        let (code, comment) = line.split_once(';').unwrap_or((&line, ""));
        let comment = comment.trim();
        if code.trim().is_empty()
            && layers
            && matches!(
                comment,
                "filament end gcode" | "MACHINE_END_GCODE_START" | "EXECUTABLE_BLOCK_END"
            )
        {
            ended = true;
            continue;
        }
        match comment {
            "LAYER_CHANGE" | "CHANGE_LAYER" => {
                layers = true;
                orca_layer_z = None;
                if let Some((z, _)) = pending_hop.take() {
                    height = height.max(z);
                }
            }
            _ => {}
        }
        if let Some((key, value)) = comment.split_once([':', '=']) {
            match key.trim() {
                "max_z_height" if !layers => {
                    let value = validate_height(parse_z(value.trim())?)?;
                    header_height =
                        Some(header_height.map_or(value, |previous| previous.max(value)));
                }
                "Z" | "Z_HEIGHT" if layers => {
                    let z = parse_z(value.trim())?;
                    height = height.max(z);
                    if key.trim() == "Z_HEIGHT" {
                        orca_layer_z = Some(z);
                    }
                }
                _ => {}
            }
        }

        let code = code.split_once('*').map_or(code, |(code, _)| code).trim();
        // Handle optional N line numbers and compact words, such as G1X2Z3.
        let (_, code) = match code.strip_prefix(['N', 'n']) {
            Some(numbered) => split_digits(numbered.trim_start()),
            None => ("", code),
        };
        let Some(gcode) = code.trim_start().strip_prefix(['G', 'g']) else {
            continue;
        };
        let (command, arguments) = split_digits(gcode.trim_start());
        let number = command.parse::<u32>().ok();

        let has_z = arguments.contains(['Z', 'z']);
        let has_xy = arguments.contains(['X', 'Y', 'x', 'y']);
        let travel = absolute
            && matches!(number, Some(0 | 1))
            && !arguments.contains(['E', 'e'])
            && (has_xy || has_z);
        if !travel && matches!(number, Some(0..=3 | 90..=92)) {
            if let Some((z, _)) = pending_hop.take() {
                height = height.max(z);
            }
        }

        match number {
            Some(90) => absolute = true,
            Some(91) => absolute = false,
            Some(0..=3) if layers && absolute => {
                for (index, _) in arguments.match_indices(['Z', 'z']) {
                    let value = arguments[index + 1..].trim_start();
                    let end = value
                        .find(|ch: char| ch.is_ascii_whitespace() || ch.is_ascii_alphabetic())
                        .unwrap_or(value.len());
                    let z = parse_z(&value[..end])?;
                    // Orca hops can span several travel moves. A return to the
                    // layer before extrusion confirms the temporary lift.
                    let spiral = matches!(number, Some(2 | 3))
                        && arguments.split_ascii_whitespace().any(|word| word == "P1")
                        && arguments.contains(['I', 'J'])
                        && !arguments.contains(['X', 'Y', 'E', 'x', 'y', 'e']);
                    if let Some(layer_z) =
                        orca_layer_z.filter(|&layer_z| z > layer_z && (spiral || travel && has_xy))
                    {
                        let peak = pending_hop.map_or(z, |(peak, _)| z.max(peak));
                        pending_hop = Some((peak, layer_z));
                        continue;
                    }
                    if let Some((hop_z, layer_z)) = pending_hop.take() {
                        if !travel || has_xy || z != layer_z {
                            height = height.max(hop_z);
                        }
                    }
                    height = height.max(z);
                }
            }
            _ => {}
        }
    }
    if let Some((z, _)) = pending_hop {
        height = height.max(z);
    }
    let scanned_height = (height > 0.0)
        .then_some(height)
        .map(validate_height)
        .transpose()?;
    let (height_mm, source_detail, warning) = match (header_height, scanned_height) {
        (Some(header), Some(scan)) if (header - scan).abs() > 1.0 => (
            header.max(scan),
            "max_of_header_and_scan_disagreement",
            Some(format!(
                "max_z_height header ({header} mm) differs from scanned height ({scan} mm) by more than 1 mm. Used the larger value."
            )),
        ),
        (Some(header), Some(scan)) => (header.max(scan), "max_of_header_and_scan", None),
        (Some(header), None) => (header, "header", None),
        (None, Some(scan)) => (scan, "scan", None),
        (None, None) => return Err(message(
            "no positive Z height found; pass --gcode-3mf with a sliced file \
             (or --part-height-mm with --dry-run)",
        )),
    };
    Ok(GcodeHeight {
        height_mm: validate_height(height_mm)?,
        source_detail,
        warning,
    })
}

fn split_digits(text: &str) -> (&str, &str) {
    let end = text
        .find(|ch: char| !ch.is_ascii_digit())
        .unwrap_or(text.len());
    text.split_at(end)
}

fn parse_z(value: &str) -> Result<f64, ClientError> {
    match value.parse::<f64>() {
        Ok(z) if z.is_finite() => Ok(z),
        _ => Err(ClientError::Message(format!(
            "invalid Z value in plate G-code: {value:?}; pass --gcode-3mf with a valid sliced file"
        ))),
    }
}

fn validate_height(height: f64) -> Result<f64, ClientError> {
    if height.is_finite() && height > 0.0 && height <= Z_MAX_MM {
        Ok(height)
    } else {
        Err(message(
            "part height must be finite, greater than 0, and at most 248 mm",
        ))
    }
}

fn message(text: &str) -> ClientError {
    ClientError::Message(text.into())
}

#[cfg(test)]
mod tests {
    use std::io::{Cursor, Write};

    use super::*;

    const GCODE: &str = "\
; max_z_height: 16.5
G90
G1 Z230
;LAYER_CHANGE
;Z:0.2
;HEIGHT:0.2
G1 Z0.2
G91
G1 Z90
G90
N42 G01X2Z17.2F600 ; in-print hop
;LAYER_CHANGE
;Z:15
;HEIGHT:0.2
G0 Z15
; MACHINE_END_GCODE_START
G1 Z250
";

    #[test]
    fn uses_maximum_of_all_three_height_cues() {
        assert_eq!(gcode_height(GCODE.as_bytes()).unwrap().height_mm, 17.2);
        let higher_comment = GCODE.replace(";Z:15", ";Z:17.5");
        assert_eq!(
            gcode_height(higher_comment.as_bytes()).unwrap().height_mm,
            17.5
        );
        let higher_header = GCODE.replace("height: 16.5", "height: 18.2");
        assert_eq!(
            gcode_height(higher_header.as_bytes()).unwrap().height_mm,
            18.2
        );
        let no_end_marker = b"G91\n;LAYER_CHANGE\n;Z:2\nG1 Z50\nG90\nG0 Z3";
        assert_eq!(gcode_height(&no_end_marker[..]).unwrap().height_mm, 3.0);
    }

    #[test]
    fn uses_only_header_without_layer_markers() {
        let input = b"; Z_HEIGHT: 40\n; max_z_height: 10\nG1 Z230\n";
        assert_eq!(gcode_height(&input[..]).unwrap().height_mm, 10.0);
        let err = gcode_height(&b"; Z_HEIGHT: 40\nG1 Z230\n"[..]).unwrap_err();
        assert!(err.to_string().contains("--part-height-mm with --dry-run"));
    }

    #[test]
    fn stops_at_first_footer_comment_after_layers_start() {
        for marker in [
            "filament end gcode",
            "EXECUTABLE_BLOCK_END",
            "MACHINE_END_GCODE_START",
        ] {
            let input = format!(
                "; {marker}\n; filament_end_gcode = \"; filament end gcode \\n\\n\"\n\
                 ; CHANGE_LAYER\n; Z_HEIGHT: 6\nG1 Z7\n; {marker}  \n\
                 G1 Z107\n; CHANGE_LAYER\n; Z_HEIGHT: 120\n; EXECUTABLE_BLOCK_END\n"
            );
            let height = gcode_height(input.as_bytes()).unwrap();
            assert_eq!(height.height_mm, 7.0, "{marker}");
            assert_eq!(height.source_detail, "scan");
        }
    }

    #[test]
    fn reports_height_disagreement_only_above_one_mm() {
        for (scan, expected) in [(6.0, 7.0), (7.5, 7.5), (8.0, 8.0), (8.25, 8.25)] {
            let input = format!("; max_z_height: 7\n; CHANGE_LAYER\nG1 Z{scan}\n");
            let height = gcode_height(input.as_bytes()).unwrap();
            assert_eq!(height.height_mm, expected);
            if scan == 8.25 {
                assert_eq!(height.source_detail, "max_of_header_and_scan_disagreement");
                let warning = height.warning.unwrap();
                assert!(warning.contains("7 mm"));
                assert!(warning.contains("8.25 mm"));
                assert!(warning.contains("Used the larger value"));
            } else {
                assert_eq!(height.source_detail, "max_of_header_and_scan");
                assert!(height.warning.is_none());
            }
        }
    }

    #[test]
    fn parses_orca_excerpt_and_plans_move() {
        let fixture = include_bytes!("../tests/fixtures/plate05_orca_excerpt.gcode.3mf");
        let height = plate_height(Cursor::new(fixture), None).unwrap().height_mm;
        assert!((height - 7.0).abs() < 1e-9);
        let plan = plan_for_run(true, None, Some(height), DEFAULT_CLEARANCE_MM).unwrap();
        assert_eq!(plan.gcode[1], "G1 Z27.00 F600");
    }

    #[test]
    fn counts_in_print_arcs_and_ignores_outside_layer_comments() {
        for command in ["G2", "G3"] {
            let input = format!(
                ";Z:90\n; CHANGE_LAYER\n; Z_HEIGHT: 2\n{command} Z5 I1 P1\nG1 Z3\n; EXECUTABLE_BLOCK_END\n; Z_HEIGHT: 90\n"
            );
            assert_eq!(gcode_height(input.as_bytes()).unwrap().height_mm, 5.0);
        }
    }

    #[test]
    fn counts_spiral_arc_when_motion_intervenes_before_return() {
        for intervening in ["G1 X20 E2", "G91\nG1 Z1\nG90"] {
            let input =
                format!("; CHANGE_LAYER\n; Z_HEIGHT: 2\nG3 Z5 I1 P1\n{intervening}\nG1 Z2\n");
            assert_eq!(gcode_height(input.as_bytes()).unwrap().height_mm, 5.0);
        }
    }

    #[test]
    fn refuses_unusable_heights() {
        for input in [
            ";LAYER_CHANGE\n;HEIGHT:0.2\n",
            ";LAYER_CHANGE\n;Z:0.2\nG1 ZNaN\n",
            ";LAYER_CHANGE\n;Z:249\n",
            "; max_z_height: 7\n;LAYER_CHANGE\n;Z:249\n",
        ] {
            assert!(gcode_height(input.as_bytes()).is_err(), "{input}");
        }
    }

    #[test]
    fn live_requires_slice_and_measured_height_can_only_raise_it() {
        assert!(plan_for_run(false, Some(3.0), None, 20.0).is_err());
        for (dry_run, measured, sliced, expected) in [
            (false, None, Some(7.0), 7.0),
            (true, Some(3.0), None, 3.0),
            (false, Some(3.0), Some(7.0), 7.0),
            (false, Some(20.0), Some(7.0), 20.0),
        ] {
            let plan = plan_for_run(dry_run, measured, sliced, 20.0).unwrap();
            assert_eq!(plan.part_height_mm, expected);
        }
    }

    fn gcode_zip(entries: &[(&str, &str)]) -> Vec<u8> {
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        let options = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated);
        for (name, gcode) in entries {
            zip.start_file(*name, options).unwrap();
            zip.write_all(gcode.as_bytes()).unwrap();
        }
        zip.finish().unwrap().into_inner()
    }

    #[test]
    fn reads_all_plates_by_default_or_only_the_selected_plate() {
        let zip = gcode_zip(&[
            ("Metadata/plate_2.gcode", ";LAYER_CHANGE\n;Z:60\n"),
            ("Metadata/plate_1.gcode", ";LAYER_CHANGE\n;Z:5\n"),
            ("Metadata/plate_3.gcode.md5", ""),
            ("Metadata/plate_extra.gcode", ""),
        ]);
        let all = plate_height(Cursor::new(&zip), None).unwrap();
        assert_eq!(all.height_mm, 60.0);
        assert_eq!(all.plates_considered, [1, 2]);
        assert_eq!(all.source_detail, "max_across_plates");
        for (number, expected) in [(1, 5.0), (2, 60.0)] {
            let selected = plate_height(Cursor::new(&zip), Some(number)).unwrap();
            assert_eq!(selected.height_mm, expected);
            assert_eq!(selected.plates_considered, [number]);
        }
        assert!(plate_height(Cursor::new(&zip), Some(3)).is_err());
    }

    #[test]
    fn refuses_missing_or_invalid_plates_when_scanning_all() {
        let no_plates = gcode_zip(&[("Metadata/plate_1.gcode.md5", "")]);
        assert!(plate_height(Cursor::new(no_plates), None)
            .unwrap_err()
            .to_string()
            .contains("no plate G-code entries"));

        let invalid = gcode_zip(&[
            ("Metadata/plate_1.gcode", ";LAYER_CHANGE\n;Z:5\n"),
            ("Metadata/plate_2.gcode", ";LAYER_CHANGE\nG1 ZNaN\n"),
        ]);
        let error = plate_height(Cursor::new(&invalid), None)
            .unwrap_err()
            .to_string();
        assert!(error.contains("plate 2"), "{error}");
        assert!(error.contains("invalid Z value"), "{error}");
        assert_eq!(
            plate_height(Cursor::new(invalid), Some(1))
                .unwrap()
                .height_mm,
            5.0
        );
    }

    #[test]
    fn refuses_duplicate_zip_filenames_with_or_without_plate_selection() {
        let mut zip = gcode_zip(&[
            ("Metadata/plate_1.gcode", ";LAYER_CHANGE\n;Z:5\n"),
            ("Metadata/plate_2.gcode", ";LAYER_CHANGE\n;Z:60\n"),
            ("Metadata/plate_3.gcode", ";LAYER_CHANGE\n;Z:3\n"),
        ]);
        let old = b"Metadata/plate_3.gcode";
        let new = b"Metadata/plate_2.gcode";
        let offsets: Vec<_> = zip
            .windows(old.len())
            .enumerate()
            .filter_map(|(offset, bytes)| (bytes == old).then_some(offset))
            .collect();
        assert_eq!(offsets.len(), 2);
        for offset in offsets {
            zip[offset..offset + old.len()].copy_from_slice(new);
        }
        for plate in [None, Some(2)] {
            let error = plate_height(Cursor::new(&zip), plate).unwrap_err();
            assert!(error.to_string().contains("duplicate filenames"), "{error}");
        }
    }

    #[test]
    fn refuses_noncanonical_plate_gcode_names_with_or_without_plate_selection() {
        for name in [
            "metadata/plate_2.gcode",
            "Metadata/Plate_2.gcode",
            "Metadata/plate_2.GCODE",
            "x/Metadata/plate_2.gcode",
            "./Metadata/plate_3.gcode",
            r"Metadata\plate_2.gcode",
        ] {
            let zip = gcode_zip(&[
                ("Metadata/plate_1.gcode", ";LAYER_CHANGE\n;Z:5\n"),
                (name, ";LAYER_CHANGE\n;Z:60\n"),
            ]);
            for plate in [None, Some(1)] {
                let error = plate_height(Cursor::new(&zip), plate)
                    .unwrap_err()
                    .to_string();
                assert!(error.contains("unexpected plate G-code entry"), "{error}");
                assert!(error.contains(name), "{error}");
            }
        }
    }

    #[test]
    fn lower_header_cannot_reduce_clearance_above_extrusion() {
        let gcode = b"; max_z_height: 7\n;LAYER_CHANGE\nG1 Z20 E1\n;EXECUTABLE_BLOCK_END\n";
        let height = gcode_height(&gcode[..]).unwrap();
        assert_eq!(height.height_mm, 20.0);
        assert!(height.warning.is_some());
        let plan = plan_for_run(true, None, Some(height.height_mm), DEFAULT_CLEARANCE_MM).unwrap();
        assert_eq!(plan.target_z_mm, 40.0);
        assert_eq!(plan.gcode[1], "G1 Z40.00 F600");
    }

    #[test]
    fn plans_exact_commands_with_default_clearance() {
        let plan = RaisePlan::new(Some(12.5), None, DEFAULT_CLEARANCE_MM).unwrap();
        assert_eq!(plan.target_z_mm, 32.5);
        assert_eq!(plan.clearance_mm, 20.0);
        assert_eq!(plan.gcode, ["G90", "G1 Z32.50 F600", "M400"]);
        let commands = plan.gcode.join("\n");
        for forbidden in ["G28", "G29", "M84", "M18", "M17", "G91", "X", "Y"] {
            assert!(!commands.contains(forbidden));
        }
    }

    #[test]
    fn uses_custom_clearance_and_larger_height_source() {
        for (measured, sliced) in [(40.0, 50.0), (50.0, 40.0)] {
            let plan = RaisePlan::new(Some(measured), Some(sliced), 15.0).unwrap();
            assert_eq!(plan.part_height_mm, 50.0);
            assert_eq!(plan.target_z_mm, 65.0);
        }
    }

    #[test]
    fn clamps_to_maximum_when_minimum_clearance_remains() {
        for (height, clearance, expected) in [
            (238.0, 10.0, 10.0),
            (230.0, 20.0, 18.0),
            (228.01, DEFAULT_CLEARANCE_MM, 19.99),
        ] {
            let plan = RaisePlan::new(None, Some(height), clearance).unwrap();
            assert_eq!(plan.target_z_mm, 248.0);
            assert!(plan.clearance_mm >= 10.0);
            assert!((plan.clearance_mm - expected).abs() < 1e-9);
            assert_eq!(plan.gcode[1], "G1 Z248.00 F600");
        }
    }

    #[test]
    fn rejects_invalid_inputs_and_parts_too_tall() {
        for height in [
            f64::NAN,
            f64::INFINITY,
            f64::NEG_INFINITY,
            -1.0,
            0.0,
            238.001,
            246.0,
            249.0,
        ] {
            assert!(RaisePlan::new(Some(height), None, DEFAULT_CLEARANCE_MM).is_err());
        }
        for clearance in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY, -1.0, 9.999] {
            assert!(RaisePlan::new(Some(12.0), None, clearance).is_err());
        }
        assert!(RaisePlan::new(None, None, DEFAULT_CLEARANCE_MM).is_err());
        assert!(RaisePlan::new(Some(f64::NAN), Some(12.0), DEFAULT_CLEARANCE_MM).is_err());
    }

    #[test]
    fn transmitted_z_stays_within_safe_bounds() {
        for step in 1..=50_000 {
            let height = f64::from(step) * 238.0 / 50_000.0;
            for clearance in [10.0, 10.000_000_1, 12.345, 20.0, 100.0, f64::MAX] {
                let plan = RaisePlan::new(Some(height), None, clearance).unwrap();
                let z: f64 = plan.gcode[1]
                    .strip_prefix("G1 Z")
                    .unwrap()
                    .strip_suffix(" F600")
                    .unwrap()
                    .parse()
                    .unwrap();
                assert!(z >= height + MIN_CLEARANCE_MM, "height {height}, Z {z}");
                assert!(z <= Z_MAX_MM, "height {height}, Z {z}");
            }
        }
    }

    #[test]
    fn raises_before_parking_with_exact_commands() {
        let plan = RaisePlan::new(Some(12.5), None, DEFAULT_CLEARANCE_MM)
            .unwrap()
            .with_park(ParkPosition::new(250.0, 250.0).unwrap());
        assert_eq!(
            plan.gcode,
            ["G90", "G1 Z32.50 F600", "G1 X250 Y250 F6000", "M400"]
        );
    }

    #[test]
    fn park_coordinates_always_produce_xy_after_z() {
        for step in 0..=1024 {
            let x = f64::from(step) / 4.0;
            let y = f64::from((step * 683) % 1025) / 4.0;
            let plan = RaisePlan::new(Some(12.5), None, 10.0)
                .unwrap()
                .with_park(ParkPosition::new(x, y).unwrap());
            assert_eq!(
                plan.gcode,
                [
                    "G90",
                    "G1 Z22.50 F600",
                    &format!("G1 X{x} Y{y} F6000"),
                    "M400"
                ]
            );
            let commands = plan.gcode.join("\n");
            for forbidden in ["G28", "G29", "M84", "G91"] {
                assert!(!commands.contains(forbidden));
            }
        }
    }

    #[test]
    fn parking_requires_xy_as_well_as_z() {
        for (flag, axes) in [
            (None, "X and Y axes"),
            (Some(4), "X and Y axes"),
            (Some(5), "Y axis"),
            (Some(6), "X axis"),
            (Some(3), "Z axis"),
        ] {
            let error = check_status_for_move("FINISH", flag, true)
                .unwrap_err()
                .to_string();
            assert!(error.contains(axes), "{error}");
            assert!(error.contains("will not send G28"), "{error}");
        }
        assert!(check_status_for_move("FINISH", Some(7), true).is_ok());
    }

    #[test]
    fn homing_gate_requires_z_bit() {
        assert!(check_status("finish", Some(4)).is_ok());
        assert!(check_status("FINISH", Some(7)).is_ok());
        for flag in [None, Some(3), Some(-1)] {
            let error = check_status("FINISH", flag).unwrap_err().to_string();
            assert!(error.contains("Z axis is not known to be homed"));
            assert!(error.contains("will not send G28"));
        }
    }
}
