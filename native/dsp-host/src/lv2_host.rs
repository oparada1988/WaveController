//! Native LV2 `.lv2` plugin host (`libloading` + pure-Rust Turtle parser).
//!
//! Requires ZERO `liblilv-dev` C headers to compile, while supporting the core
//! LV2 extensions required by modern plugins (Dragonfly Reverbs, RNNoise LV2,
//! DPF, JUCE, LSP, x42, Calf):
//! - `URID:map` and `URID:unmap`
//! - `options:options` (`sampleRate`, `maxBlockLength`, `nominalBlockLength`)
//! - `buf-size:boundedBlockLength`
//! - `worker:schedule` + `worker:interface`
//! - `log:log`
//! - `atom:AtomPort` sequence buffers
//! - `lv2:reportsLatency` live latency reporting

use crate::protocol::{ParamInfo, ProbeResult};
use crate::stage::DspStage;
use libloading::Library;
use std::collections::HashMap;
use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

// ---------------------------------------------------------------------------
// LV2 C ABI structs (LV2 1.18 standard specification)
// ---------------------------------------------------------------------------

#[repr(C)]
struct Lv2Feature {
    uri: *const c_char,
    data: *mut c_void,
}

#[repr(C)]
struct Lv2Descriptor {
    uri: *const c_char,
    instantiate: Option<
        unsafe extern "C" fn(
            descriptor: *const Lv2Descriptor,
            sample_rate: f64,
            bundle_path: *const c_char,
            features: *const *const Lv2Feature,
        ) -> *mut c_void,
    >,
    connect_port: Option<unsafe extern "C" fn(instance: *mut c_void, port: u32, data: *mut c_void)>,
    activate: Option<unsafe extern "C" fn(instance: *mut c_void)>,
    run: Option<unsafe extern "C" fn(instance: *mut c_void, sample_count: u32)>,
    deactivate: Option<unsafe extern "C" fn(instance: *mut c_void)>,
    cleanup: Option<unsafe extern "C" fn(instance: *mut c_void)>,
    extension_data: Option<unsafe extern "C" fn(uri: *const c_char) -> *const c_void>,
}

type Lv2DescriptorFn = unsafe extern "C" fn(u32) -> *const Lv2Descriptor;

#[repr(C)]
struct Lv2UridMap {
    handle: *mut c_void,
    map: unsafe extern "C" fn(handle: *mut c_void, uri: *const c_char) -> u32,
}

#[repr(C)]
struct Lv2UridUnmap {
    handle: *mut c_void,
    unmap: unsafe extern "C" fn(handle: *mut c_void, urid: u32) -> *const c_char,
}

#[repr(C)]
struct Lv2OptionsOption {
    context: u32,
    subject: u32,
    key: u32,
    size: u32,
    r#type: u32,
    value: *const c_void,
}

#[repr(C)]
struct Lv2WorkerSchedule {
    handle: *mut c_void,
    schedule_work: unsafe extern "C" fn(
        handle: *mut c_void,
        size: u32,
        data: *const c_void,
    ) -> i32,
}

type Lv2WorkerRespondFn =
    unsafe extern "C" fn(handle: *mut c_void, size: u32, data: *const c_void) -> i32;

#[repr(C)]
struct Lv2WorkerInterface {
    work: Option<
        unsafe extern "C" fn(
            instance: *mut c_void,
            respond: Lv2WorkerRespondFn,
            handle: *mut c_void,
            size: u32,
            data: *const c_void,
        ) -> i32,
    >,
    work_response: Option<
        unsafe extern "C" fn(instance: *mut c_void, size: u32, body: *const c_void) -> i32,
    >,
    end_run: Option<unsafe extern "C" fn(instance: *mut c_void) -> i32>,
}

#[repr(C)]
struct Lv2LogLog {
    handle: *mut c_void,
    printf: unsafe extern "C" fn(handle: *mut c_void, r#type: u32, fmt: *const c_char, ...) -> c_int,
    vprintf: unsafe extern "C" fn(
        handle: *mut c_void,
        r#type: u32,
        fmt: *const c_char,
        ap: *mut c_void,
    ) -> c_int,
}

#[repr(C)]
struct Lv2AtomSequenceHeader {
    size: u32,
    r#type: u32,
    unit: u32,
    pad: u32,
}

// ---------------------------------------------------------------------------
// URID Map Storage (pinned on heap for plugin lifetime)
// ---------------------------------------------------------------------------

struct UridTable {
    uri_to_id: HashMap<String, u32>,
    id_to_cstr: Vec<CString>,
}

impl UridTable {
    fn new() -> Self {
        Self {
            uri_to_id: HashMap::new(),
            id_to_cstr: Vec::new(),
        }
    }

    fn map_uri(&mut self, uri: &str) -> u32 {
        if let Some(&id) = self.uri_to_id.get(uri) {
            return id;
        }
        let id = (self.id_to_cstr.len() + 1) as u32;
        let cstr = CString::new(uri).unwrap_or_else(|_| CString::new("").unwrap());
        self.id_to_cstr.push(cstr);
        self.uri_to_id.insert(uri.to_string(), id);
        id
    }

    fn unmap_id(&self, urid: u32) -> *const c_char {
        if urid == 0 {
            return std::ptr::null();
        }
        self.id_to_cstr
            .get((urid - 1) as usize)
            .map(|c| c.as_ptr())
            .unwrap_or(std::ptr::null())
    }
}

unsafe extern "C" fn urid_map_cb(handle: *mut c_void, uri: *const c_char) -> u32 {
    if handle.is_null() || uri.is_null() {
        return 0;
    }
    let tbl = &*(handle as *const Mutex<UridTable>);
    let s = CStr::from_ptr(uri).to_string_lossy();
    tbl.lock().map(|mut g| g.map_uri(&s)).unwrap_or(0)
}

unsafe extern "C" fn urid_unmap_cb(handle: *mut c_void, urid: u32) -> *const c_char {
    if handle.is_null() {
        return std::ptr::null();
    }
    let tbl = &*(handle as *const Mutex<UridTable>);
    tbl.lock().map(|g| g.unmap_id(urid)).unwrap_or(std::ptr::null())
}

struct WorkerState {
    pending_jobs: Vec<Vec<u8>>,
    pending_responses: Vec<Vec<u8>>,
}

unsafe extern "C" fn worker_schedule_cb(
    handle: *mut c_void,
    size: u32,
    data: *const c_void,
) -> i32 {
    if handle.is_null() || data.is_null() || size == 0 {
        return 0;
    }
    let ws = &*(handle as *const Mutex<WorkerState>);
    let slice = std::slice::from_raw_parts(data as *const u8, size as usize);
    if let Ok(mut g) = ws.lock() {
        g.pending_jobs.push(slice.to_vec());
    }
    0 // LV2_WORKER_SUCCESS
}

unsafe extern "C" fn worker_respond_cb(
    handle: *mut c_void,
    size: u32,
    data: *const c_void,
) -> i32 {
    if handle.is_null() || data.is_null() || size == 0 {
        return 0;
    }
    let ws = &*(handle as *const Mutex<WorkerState>);
    let slice = std::slice::from_raw_parts(data as *const u8, size as usize);
    if let Ok(mut g) = ws.lock() {
        g.pending_responses.push(slice.to_vec());
    }
    0
}

unsafe extern "C" fn log_printf_cb(
    _handle: *mut c_void,
    _type: u32,
    _fmt: *const c_char,
    _args: ...
) -> c_int {
    0
}

unsafe extern "C" fn log_vprintf_cb(
    _handle: *mut c_void,
    _type: u32,
    _fmt: *const c_char,
    _ap: *mut c_void,
) -> c_int {
    0
}

// ---------------------------------------------------------------------------
// Minimal Pure-Rust LV2 Bundle Turtle Parser
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
enum Lv2PortKind {
    AudioIn,
    AudioOut,
    ControlIn,
    ControlOut,
    AtomIn,
    AtomOut,
}

#[derive(Clone, Debug)]
struct Lv2PortDesc {
    index: u32,
    symbol: String,
    name: String,
    kind: Lv2PortKind,
    min: f32,
    max: f32,
    default: f32,
    is_boolean: bool,
    reports_latency: bool,
    is_optional_audio: bool,
}

struct Lv2BundleInfo {
    plugin_uri: String,
    name: String,
    binary_path: PathBuf,
    ports: Vec<Lv2PortDesc>,
}

fn extract_quoted_after(text: &str, key: &str) -> Option<String> {
    let pos = text.find(key)?;
    let rest = &text[pos + key.len()..];
    let q1 = rest.find('"')?;
    let after = &rest[q1 + 1..];
    let q2 = after.find('"')?;
    Some(after[..q2].to_string())
}

fn extract_angle_after(text: &str, key: &str) -> Option<String> {
    let pos = text.find(key)?;
    let rest = &text[pos + key.len()..];
    let a1 = rest.find('<')?;
    let after = &rest[a1 + 1..];
    let a2 = after.find('>')?;
    Some(after[..a2].to_string())
}

fn extract_number_after(text: &str, key: &str) -> Option<f32> {
    let pos = text.find(key)?;
    let rest = text[pos + key.len()..].trim_start();
    let token: String = rest
        .chars()
        .take_while(|c| c.is_ascii_digit() || matches!(c, '.' | '-' | '+' | 'e' | 'E'))
        .collect();
    token.parse::<f32>().ok()
}

fn parse_ttl_prefixes(statements: &[String]) -> HashMap<String, String> {
    let mut prefixes = HashMap::new();
    for stmt in statements {
        let trimmed = stmt.trim_start();
        let rest = if let Some(r) = trimmed.strip_prefix("@prefix") {
            r
        } else if trimmed.len() >= 6 && trimmed[..6].eq_ignore_ascii_case("prefix") {
            let after = &trimmed[6..];
            if after.starts_with(char::is_whitespace) {
                after
            } else {
                continue;
            }
        } else {
            continue;
        };
        let rest = rest.trim_start();
        if let Some(colon) = rest.find(':') {
            let alias = rest[..colon].trim();
            if let Some(base) = extract_angle_after(&rest[colon + 1..], "") {
                prefixes.insert(alias.to_string(), base);
            }
        }
    }
    prefixes
}

fn resolve_ttl_subject(stmt: &str, prefixes: &HashMap<String, String>) -> String {
    let s = stmt.trim_start();
    if let Some(after_lt) = s.strip_prefix('<') {
        if let Some(end) = after_lt.find('>') {
            return after_lt[..end].to_string();
        }
        return String::new();
    }
    let token: String = s
        .chars()
        .take_while(|c| !c.is_whitespace() && !matches!(c, ';' | ','))
        .collect();
    if let Some(colon) = token.find(':') {
        let alias = &token[..colon];
        let local = &token[colon + 1..];
        if let Some(base) = prefixes.get(alias) {
            return format!("{base}{local}");
        }
    }
    String::new()
}

fn is_optional_or_sidechain_audio_port(block: &str, symbol: &str, name: &str) -> bool {
    if block.contains("lv2:connectionOptional") {
        return true;
    }
    let lower_block = block.to_ascii_lowercase();
    if lower_block.contains("pg:sidechain") || lower_block.contains("sidechain") {
        return true;
    }
    let sym_l = symbol.to_ascii_lowercase();
    let name_l = name.to_ascii_lowercase();
    matches!(
        sym_l.as_str(),
        "sc" | "sc_in" | "sc_l" | "sc_r" | "sidechain" | "sidechain_l" | "sidechain_r"
    ) || name_l.contains("sidechain")
        || name_l.contains("side-chain")
        || name_l.contains("side chain")
}

fn extract_see_also_targets(stmt: &str) -> Vec<String> {
    let mut files = Vec::new();
    let mut cursor = stmt;
    while let Some(pos) = cursor.find("rdfs:seeAlso") {
        let after = &cursor[pos + "rdfs:seeAlso".len()..];
        let clause = after.split(';').next().unwrap_or(after);
        let mut c2 = clause;
        while let Some(a1) = c2.find('<') {
            let rem = &c2[a1 + 1..];
            if let Some(a2) = rem.find('>') {
                let rel = rem[..a2].trim().to_string();
                if !rel.is_empty() && !files.contains(&rel) {
                    files.push(rel);
                }
                c2 = &rem[a2 + 1..];
            } else {
                break;
            }
        }
        cursor = after;
    }
    files
}

fn extract_plugin_ttl_section(ttl_data: &str, uri: &str) -> String {
    if uri.is_empty() {
        return ttl_data.to_string();
    }
    let stmts = split_ttl_statements(ttl_data);
    let prefixes = parse_ttl_prefixes(&stmts);
    let matched: Vec<String> = stmts
        .into_iter()
        .filter(|s| resolve_ttl_subject(s, &prefixes) == uri)
        .collect();
    if matched.is_empty() {
        ttl_data.to_string()
    } else {
        matched.join("\n")
    }
}

fn parse_lv2_bundle(bundle_dir: &Path, wanted_uri: Option<&str>) -> Result<Lv2BundleInfo, String> {
    let manifest_path = bundle_dir.join("manifest.ttl");
    let manifest = fs::read_to_string(&manifest_path)
        .map_err(|e| format!("Could not read {}: {e}", manifest_path.display()))?;

    let manifest_stmts = split_ttl_statements(&manifest);
    let manifest_prefixes = parse_ttl_prefixes(&manifest_stmts);

    let mut lv2_prefixes: Vec<String> = vec!["lv2".to_string()];
    for (alias, base) in &manifest_prefixes {
        if base.trim_end_matches(&['#', '/'][..]) == "http://lv2plug.in/ns/lv2core"
            && !lv2_prefixes.iter().any(|p| p == alias)
        {
            lv2_prefixes.push(alias.clone());
        }
    }

    // Find plugin URI blocks: `<uri> ... a lv2:Plugin` OR `plug:autogain_mono a lv2:Plugin`
    let mut plugin_uri = wanted_uri.unwrap_or("").to_string();
    let mut binary_rel = String::new();
    let mut see_also_files: Vec<String> = Vec::new();
    let mut matched_manifest_stmts: Vec<String> = Vec::new();

    for stmt in &manifest_stmts {
        let trimmed = stmt.trim_start();
        if trimmed.starts_with("@prefix")
            || (trimmed.len() >= 6 && trimmed[..6].eq_ignore_ascii_case("prefix"))
        {
            continue;
        }
        let stmt_uri = resolve_ttl_subject(stmt, &manifest_prefixes);
        let is_plugin = stmt.contains("http://lv2plug.in/ns/lv2core#Plugin")
            || lv2_prefixes
                .iter()
                .any(|p| stmt.contains(&format!("{p}:Plugin")));

        if !plugin_uri.is_empty() {
            if stmt_uri.is_empty() || stmt_uri != plugin_uri {
                continue;
            }
        } else {
            if !is_plugin {
                continue;
            }
            if !stmt_uri.is_empty() {
                plugin_uri = stmt_uri.clone();
            }
        }

        matched_manifest_stmts.push(stmt.clone());
        if binary_rel.is_empty() {
            if let Some(b) = extract_angle_after(stmt, "lv2:binary") {
                binary_rel = b;
            }
        }
        for rel in extract_see_also_targets(stmt) {
            if !see_also_files.contains(&rel) {
                see_also_files.push(rel);
            }
        }
    }

    // Prefer target plugin's own seeAlso TTL file(s) before manifest fallback so multi-plugin bundles stay isolated
    let mut plugin_ttl = String::new();
    for rel in &see_also_files {
        let p = bundle_dir.join(rel);
        if let Ok(s) = fs::read_to_string(&p) {
            let section = extract_plugin_ttl_section(&s, &plugin_uri);
            plugin_ttl.push_str(&section);
            plugin_ttl.push('\n');
        }
    }
    let manifest_context = if matched_manifest_stmts.is_empty() {
        manifest.clone()
    } else {
        matched_manifest_stmts.join("\n")
    };
    let mut combined_ttl = plugin_ttl;
    combined_ttl.push_str(&manifest_context);

    if binary_rel.is_empty() {
        if let Some(b) = extract_angle_after(&combined_ttl, "lv2:binary")
            .or_else(|| extract_angle_after(&manifest, "lv2:binary"))
        {
            binary_rel = b;
        }
    }

    let binary_path = if !binary_rel.is_empty() {
        bundle_dir.join(&binary_rel)
    } else {
        fs::read_dir(bundle_dir)
            .ok()
            .and_then(|rd| {
                rd.filter_map(|e| e.ok())
                    .map(|e| e.path())
                    .find(|p| {
                        p.extension().and_then(|s| s.to_str()) == Some("so")
                            && !p
                                .file_name()
                                .and_then(|s| s.to_str())
                                .unwrap_or("")
                                .contains("_ui")
                    })
            })
            .ok_or_else(|| format!("No LV2 binary found in {}", bundle_dir.display()))?
    };

    let name = extract_quoted_after(&combined_ttl, "doap:name").unwrap_or_else(|| {
        bundle_dir
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("LV2 Plugin")
            .to_string()
    });

    // Extract `[ ... ]` port blocks (handling nested brackets cleanly)
    let mut ports: Vec<Lv2PortDesc> = Vec::new();
    for block in extract_bracket_blocks(&combined_ttl) {
        let is_audio = block.contains("lv2:AudioPort");
        let is_control = block.contains("lv2:ControlPort");
        let is_atom = block.contains("atom:AtomPort");
        if !is_audio && !is_control && !is_atom {
            continue;
        }
        let Some(idx_f) = extract_number_after(&block, "lv2:index") else {
            continue;
        };
        let index = idx_f as u32;
        if ports.iter().any(|p| p.index == index) {
            continue;
        }
        let symbol = extract_quoted_after(&block, "lv2:symbol")
            .unwrap_or_else(|| format!("port_{index}"));
        let pname = extract_quoted_after(&block, "lv2:name").unwrap_or_else(|| symbol.clone());
        let is_in = block.contains("lv2:InputPort");
        let is_out = block.contains("lv2:OutputPort");
        let is_optional_audio =
            is_audio && is_optional_or_sidechain_audio_port(&block, &symbol, &pname);
        let kind = if is_audio {
            if is_in {
                Lv2PortKind::AudioIn
            } else {
                Lv2PortKind::AudioOut
            }
        } else if is_control {
            if is_in {
                Lv2PortKind::ControlIn
            } else {
                Lv2PortKind::ControlOut
            }
        } else if is_out {
            Lv2PortKind::AtomOut
        } else {
            Lv2PortKind::AtomIn
        };

        let mut min = extract_number_after(&block, "lv2:minimum").unwrap_or(0.0);
        let mut max = extract_number_after(&block, "lv2:maximum").unwrap_or(1.0);
        if max < min {
            std::mem::swap(&mut min, &mut max);
        }
        let default = extract_number_after(&block, "lv2:default")
            .unwrap_or(min)
            .clamp(min, max);
        let is_boolean = block.contains("lv2:toggled");
        let reports_latency = block.contains("lv2:reportsLatency")
            || symbol.eq_ignore_ascii_case("latency")
            || symbol.eq_ignore_ascii_case("lv2_latency");

        ports.push(Lv2PortDesc {
            index,
            symbol,
            name: pname,
            kind,
            min,
            max,
            default,
            is_boolean,
            reports_latency,
            is_optional_audio,
        });
    }
    ports.sort_by_key(|p| p.index);

    Ok(Lv2BundleInfo {
        plugin_uri,
        name,
        binary_path,
        ports,
    })
}

fn split_ttl_statements(src: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut in_quote = false;
    let mut in_angle = false;
    let mut in_comment = false;
    let mut prev_escape = false;
    let mut bracket_depth = 0usize;
    for ch in src.chars() {
        if in_comment {
            if ch == '\n' {
                in_comment = false;
                cur.push(ch);
            }
            continue;
        }
        if !in_quote && !in_angle && ch == '#' {
            in_comment = true;
            continue;
        }
        if ch == '"' && !in_angle && !prev_escape {
            in_quote = !in_quote;
        }
        if !in_quote {
            if ch == '<' {
                in_angle = true;
            } else if ch == '>' {
                in_angle = false;
            } else if !in_angle {
                if ch == '[' {
                    bracket_depth += 1;
                } else if ch == ']' && bracket_depth > 0 {
                    bracket_depth -= 1;
                }
            }
        }
        prev_escape = ch == '\\' && !prev_escape;
        if !in_quote && !in_angle && bracket_depth == 0 && ch == '.' {
            let trimmed = cur.trim();
            if !trimmed.is_empty() {
                out.push(trimmed.to_string());
            }
            cur.clear();
        } else {
            cur.push(ch);
        }
    }
    let trimmed = cur.trim();
    if !trimmed.is_empty() {
        out.push(trimmed.to_string());
    }
    out
}

fn extract_bracket_blocks(src: &str) -> Vec<String> {
    let mut blocks = Vec::new();
    let mut depth = 0usize;
    let mut cur = String::new();
    let mut in_quote = false;
    let mut in_comment = false;
    let mut prev_escape = false;

    for ch in src.chars() {
        if in_comment {
            if ch == '\n' {
                in_comment = false;
            }
            continue;
        }
        if !in_quote && ch == '#' {
            in_comment = true;
            continue;
        }
        if ch == '"' && !prev_escape {
            in_quote = !in_quote;
        }
        prev_escape = ch == '\\' && !prev_escape;

        if !in_quote && ch == '[' {
            if depth == 0 {
                cur.clear();
            } else {
                cur.push(ch);
            }
            depth += 1;
        } else if !in_quote && ch == ']' && depth > 0 {
            depth -= 1;
            if depth == 0 {
                blocks.push(cur.clone());
                cur.clear();
            } else {
                cur.push(ch);
            }
        } else if depth > 0 {
            cur.push(ch);
        }
    }
    blocks
}

// ---------------------------------------------------------------------------
// Live LV2 Host Stage
// ---------------------------------------------------------------------------

struct Lv2HostFeatures {
    _urid_table: Box<Mutex<UridTable>>,
    _worker_state: Box<Mutex<WorkerState>>,
    _urid_map: Box<Lv2UridMap>,
    _urid_unmap: Box<Lv2UridUnmap>,
    _worker_schedule: Box<Lv2WorkerSchedule>,
    _log: Box<Lv2LogLog>,
    _opt_sr: Box<f32>,
    _opt_max_block: Box<i32>,
    _opt_nom_block: Box<i32>,
    _options: Box<[Lv2OptionsOption]>,
    _feature_uris: Vec<CString>,
    _features: Vec<Box<Lv2Feature>>,
    feature_ptrs: Vec<*const Lv2Feature>,
    atom_sequence_urid: u32,
}

impl Lv2HostFeatures {
    fn new(sample_rate: u32, max_block: i32) -> Self {
        let mut tbl = UridTable::new();
        let urid_int = tbl.map_uri("http://lv2plug.in/ns/ext/atom#Int");
        let urid_float = tbl.map_uri("http://lv2plug.in/ns/ext/atom#Float");
        let atom_sequence_urid = tbl.map_uri("http://lv2plug.in/ns/ext/atom#Sequence");
        let key_sr = tbl.map_uri("http://lv2plug.in/ns/ext/parameters#sampleRate");
        let key_max = tbl.map_uri("http://lv2plug.in/ns/ext/buf-size#maxBlockLength");
        let key_nom = tbl.map_uri("http://lv2plug.in/ns/ext/buf-size#nominalBlockLength");

        let urid_table = Box::new(Mutex::new(tbl));
        let worker_state = Box::new(Mutex::new(WorkerState {
            pending_jobs: Vec::new(),
            pending_responses: Vec::new(),
        }));

        let urid_map = Box::new(Lv2UridMap {
            handle: (&*urid_table) as *const Mutex<UridTable> as *mut c_void,
            map: urid_map_cb,
        });
        let urid_unmap = Box::new(Lv2UridUnmap {
            handle: (&*urid_table) as *const Mutex<UridTable> as *mut c_void,
            unmap: urid_unmap_cb,
        });
        let worker_schedule = Box::new(Lv2WorkerSchedule {
            handle: (&*worker_state) as *const Mutex<WorkerState> as *mut c_void,
            schedule_work: worker_schedule_cb,
        });
        let log = Box::new(Lv2LogLog {
            handle: std::ptr::null_mut(),
            printf: log_printf_cb,
            vprintf: log_vprintf_cb,
        });

        let opt_sr = Box::new(sample_rate as f32);
        let opt_max_block = Box::new(max_block);
        let opt_nom_block = Box::new(512_i32.min(max_block));
        let options = vec![
            Lv2OptionsOption {
                context: 0,
                subject: 0,
                key: key_sr,
                size: std::mem::size_of::<f32>() as u32,
                r#type: urid_float,
                value: (&*opt_sr) as *const f32 as *const c_void,
            },
            Lv2OptionsOption {
                context: 0,
                subject: 0,
                key: key_max,
                size: std::mem::size_of::<i32>() as u32,
                r#type: urid_int,
                value: (&*opt_max_block) as *const i32 as *const c_void,
            },
            Lv2OptionsOption {
                context: 0,
                subject: 0,
                key: key_nom,
                size: std::mem::size_of::<i32>() as u32,
                r#type: urid_int,
                value: (&*opt_nom_block) as *const i32 as *const c_void,
            },
            Lv2OptionsOption {
                context: 0,
                subject: 0,
                key: 0,
                size: 0,
                r#type: 0,
                value: std::ptr::null(),
            },
        ]
        .into_boxed_slice();

        let defs: [(&str, *mut c_void); 6] = [
            (
                "http://lv2plug.in/ns/ext/urid#map",
                (&*urid_map) as *const Lv2UridMap as *mut c_void,
            ),
            (
                "http://lv2plug.in/ns/ext/urid#unmap",
                (&*urid_unmap) as *const Lv2UridUnmap as *mut c_void,
            ),
            (
                "http://lv2plug.in/ns/ext/options#options",
                options.as_ptr() as *mut c_void,
            ),
            (
                "http://lv2plug.in/ns/ext/buf-size#boundedBlockLength",
                std::ptr::null_mut(),
            ),
            (
                "http://lv2plug.in/ns/ext/worker#schedule",
                (&*worker_schedule) as *const Lv2WorkerSchedule as *mut c_void,
            ),
            (
                "http://lv2plug.in/ns/ext/log#log",
                (&*log) as *const Lv2LogLog as *mut c_void,
            ),
        ];

        let mut feature_uris = Vec::with_capacity(defs.len());
        let mut features = Vec::with_capacity(defs.len());
        let mut feature_ptrs = Vec::with_capacity(defs.len() + 1);

        for (uri, data) in defs {
            let c = CString::new(uri).unwrap();
            let f = Box::new(Lv2Feature {
                uri: c.as_ptr(),
                data,
            });
            feature_ptrs.push((&*f) as *const Lv2Feature);
            feature_uris.push(c);
            features.push(f);
        }
        feature_ptrs.push(std::ptr::null());

        Self {
            _urid_table: urid_table,
            _worker_state: worker_state,
            _urid_map: urid_map,
            _urid_unmap: urid_unmap,
            _worker_schedule: worker_schedule,
            _log: log,
            _opt_sr: opt_sr,
            _opt_max_block: opt_max_block,
            _opt_nom_block: opt_nom_block,
            _options: options,
            _feature_uris: feature_uris,
            _features: features,
            feature_ptrs,
            atom_sequence_urid,
        }
    }
}

pub struct Lv2Stage {
    _lib: Library,
    _features: Lv2HostFeatures,
    desc: *const Lv2Descriptor,
    worker_iface: *const Lv2WorkerInterface,
    handles: Vec<*mut c_void>,
    plugin_name: String,
    plugin_uri: String,
    audio_in_ports: Vec<u32>,
    extra_audio_in_ports: Vec<u32>,
    audio_out_ports: Vec<u32>,
    extra_audio_out_ports: Vec<u32>,
    control_ports: Vec<Lv2PortDesc>,
    control_values: Box<[f32]>,
    latency_slot: Option<usize>,
    _atom_in_bufs: Vec<Box<[u8; 4096]>>,
    atom_out_bufs: Vec<Box<[u8; 4096]>>,
    scratch_l: Vec<f32>,
    scratch_r: Vec<f32>,
    sidechain_zero: Vec<f32>,
    out_l: Vec<f32>,
    out_r: Vec<f32>,
    discard_out: Vec<f32>,
}

unsafe impl Send for Lv2Stage {}

impl Lv2Stage {
    pub fn load(
        bundle_path: &Path,
        wanted_uri: Option<&str>,
        sample_rate: u32,
        intensity: f32,
    ) -> Result<Self, String> {
        let info = parse_lv2_bundle(bundle_path, wanted_uri)?;
        let features = Lv2HostFeatures::new(sample_rate, 4096);

        unsafe {
            let lib = Library::new(&info.binary_path).map_err(|e| {
                format!("Failed to load LV2 binary {}: {e}", info.binary_path.display())
            })?;
            let get_desc: libloading::Symbol<Lv2DescriptorFn> = lib
                .get(b"lv2_descriptor\0")
                .map_err(|e| format!("Missing lv2_descriptor symbol: {e}"))?;

            let mut desc: *const Lv2Descriptor = std::ptr::null();
            let mut matched_exact = false;
            let mut resolved_uri = info.plugin_uri.clone();
            // Scan up to 1024 descriptors to support large multi-plugin packs (e.g. LSP Plugins ~150+ plugins)
            for idx in 0..1024 {
                let d = get_desc(idx);
                if d.is_null() {
                    break;
                }
                if desc.is_null() && info.plugin_uri.is_empty() {
                    desc = d;
                }
                if !(*d).uri.is_null() {
                    let u = CStr::from_ptr((*d).uri).to_string_lossy();
                    if info.plugin_uri.is_empty() || u == info.plugin_uri {
                        desc = d;
                        resolved_uri = u.into_owned();
                        matched_exact = true;
                        break;
                    }
                }
            }
            if desc.is_null() || (!info.plugin_uri.is_empty() && !matched_exact) {
                return Err(format!(
                    "No matching LV2 descriptor for URI '{}' in {}",
                    info.plugin_uri,
                    info.binary_path.display()
                ));
            }

            let d = &*desc;
            let instantiate = d
                .instantiate
                .ok_or_else(|| "LV2 descriptor missing instantiate()".to_string())?;
            let connect_port = d
                .connect_port
                .ok_or_else(|| "LV2 descriptor missing connect_port()".to_string())?;

            let mut audio_in_ports = Vec::new();
            let mut extra_audio_in_ports = Vec::new();
            let mut audio_out_ports = Vec::new();
            let mut extra_audio_out_ports = Vec::new();
            let mut control_ports = Vec::new();
            let mut control_vals = Vec::new();
            let mut latency_slot = None;
            let mut atom_in_ports = Vec::new();
            let mut atom_out_ports = Vec::new();

            for p in &info.ports {
                match p.kind {
                    Lv2PortKind::AudioIn => {
                        if p.is_optional_audio {
                            extra_audio_in_ports.push(p.index);
                        } else {
                            audio_in_ports.push(p.index);
                        }
                    }
                    Lv2PortKind::AudioOut => {
                        if p.is_optional_audio {
                            extra_audio_out_ports.push(p.index);
                        } else {
                            audio_out_ports.push(p.index);
                        }
                    }
                    Lv2PortKind::ControlIn | Lv2PortKind::ControlOut => {
                        let slot = control_vals.len();
                        control_vals.push(p.default);
                        if matches!(p.kind, Lv2PortKind::ControlOut) && p.reports_latency {
                            latency_slot = Some(slot);
                        }
                        control_ports.push(p.clone());
                    }
                    Lv2PortKind::AtomIn => atom_in_ports.push(p.index),
                    Lv2PortKind::AtomOut => atom_out_ports.push(p.index),
                }
            }

            if audio_in_ports.is_empty() && !extra_audio_in_ports.is_empty() {
                audio_in_ports = std::mem::take(&mut extra_audio_in_ports);
            }
            if audio_out_ports.is_empty() && !extra_audio_out_ports.is_empty() {
                audio_out_ports = std::mem::take(&mut extra_audio_out_ports);
            }

            if audio_in_ports.is_empty() || audio_out_ports.is_empty() {
                return Err(format!("LV2 plugin '{}' has no audio ports", info.name));
            }

            // Route any extra primary ports beyond stereo (e.g. mandatory sidechain/aux buses) to silent/discard buffers
            if audio_in_ports.len() > 2 {
                extra_audio_in_ports.extend(audio_in_ports.drain(2..));
            }
            if audio_out_ports.len() > 2 {
                extra_audio_out_ports.extend(audio_out_ports.drain(2..));
            }

            let bundle_str = format!("{}/", bundle_path.to_string_lossy().trim_end_matches('/'));
            let bundle_cstr = CString::new(bundle_str).unwrap();

            let num_instances = if audio_in_ports.len() == 1 && audio_out_ports.len() == 1 {
                2
            } else {
                1
            };

            let mut control_values = control_vals.into_boxed_slice();
            let mut atom_in_bufs: Vec<Box<[u8; 4096]>> = (0..atom_in_ports.len())
                .map(|_| Box::new([0u8; 4096]))
                .collect();
            let mut atom_out_bufs: Vec<Box<[u8; 4096]>> = (0..atom_out_ports.len())
                .map(|_| Box::new([0u8; 4096]))
                .collect();

            // Initialize atom sequence headers cleanly
            for buf in &mut atom_in_bufs {
                let hdr = &mut *(buf.as_mut_ptr() as *mut Lv2AtomSequenceHeader);
                hdr.size = 8; // body size = sizeof(unit) + sizeof(pad)
                hdr.r#type = features.atom_sequence_urid;
                hdr.unit = 0;
                hdr.pad = 0;
            }
            for buf in &mut atom_out_bufs {
                let hdr = &mut *(buf.as_mut_ptr() as *mut Lv2AtomSequenceHeader);
                hdr.size = (4096 - 8) as u32;
                hdr.r#type = features.atom_sequence_urid;
                hdr.unit = 0;
                hdr.pad = 0;
            }

            let worker_iface = if let Some(ext_fn) = d.extension_data {
                let w_uri = CString::new("http://lv2plug.in/ns/ext/worker#interface").unwrap();
                ext_fn(w_uri.as_ptr()) as *const Lv2WorkerInterface
            } else {
                std::ptr::null()
            };

            let mut handles = Vec::with_capacity(num_instances);
            for _ in 0..num_instances {
                let h = instantiate(
                    desc,
                    sample_rate as f64,
                    bundle_cstr.as_ptr(),
                    features.feature_ptrs.as_ptr(),
                );
                if h.is_null() {
                    for prev in handles {
                        if let Some(deact) = d.deactivate {
                            deact(prev);
                        }
                        if let Some(clean) = d.cleanup {
                            clean(prev);
                        }
                    }
                    return Err(format!("LV2 instantiate() failed for '{}'", info.name));
                }
                for (slot, cp) in control_ports.iter().enumerate() {
                    connect_port(h, cp.index, &mut control_values[slot] as *mut f32 as *mut c_void);
                }
                for (i, &pidx) in atom_in_ports.iter().enumerate() {
                    connect_port(h, pidx, atom_in_bufs[i].as_mut_ptr() as *mut c_void);
                }
                for (i, &pidx) in atom_out_ports.iter().enumerate() {
                    connect_port(h, pidx, atom_out_bufs[i].as_mut_ptr() as *mut c_void);
                }
                if let Some(act) = d.activate {
                    act(h);
                }
                handles.push(h);
            }

            let mut stage = Self {
                _lib: lib,
                _features: features,
                desc,
                worker_iface,
                handles,
                plugin_name: info.name,
                plugin_uri: resolved_uri,
                audio_in_ports,
                extra_audio_in_ports,
                audio_out_ports,
                extra_audio_out_ports,
                control_ports,
                control_values,
                latency_slot,
                _atom_in_bufs: atom_in_bufs,
                atom_out_bufs,
                scratch_l: vec![0.0; 4096],
                scratch_r: vec![0.0; 4096],
                sidechain_zero: vec![0.0; 4096],
                out_l: vec![0.0; 4096],
                out_r: vec![0.0; 4096],
                discard_out: vec![0.0; 4096],
            };
            stage.set_intensity(intensity);
            Ok(stage)
        }
    }

    pub fn probe(bundle_path: &Path, wanted_uri: Option<&str>) -> ProbeResult {
        match Self::load(bundle_path, wanted_uri, 48_000, 50.0) {
            Ok(mut stage) => {
                // Run one silent block so plugins that compute latency inside run() populate it
                let mut l = [0.0_f32; 64];
                let mut r = [0.0_f32; 64];
                stage.process(&mut l, &mut r);

                let params = stage
                    .control_ports
                    .iter()
                    .filter(|c| matches!(c.kind, Lv2PortKind::ControlIn))
                    .map(|c| ParamInfo {
                        id: c.symbol.clone(),
                        name: c.name.clone(),
                        min_value: c.min,
                        max_value: c.max,
                        default_value: c.default,
                        unit: String::new(),
                        is_boolean: c.is_boolean,
                    })
                    .collect();

                ProbeResult {
                    ok: true,
                    format: "LV2".into(),
                    name: stage.plugin_name.clone(),
                    vendor: "LV2".into(),
                    version: "1.0.0".into(),
                    plugin_uri: stage.plugin_uri.clone(),
                    inputs: stage.audio_in_ports.len(),
                    outputs: stage.audio_out_ports.len(),
                    latency_samples: stage.latency_samples(),
                    parameters: params,
                    error: None,
                }
            }
            Err(e) => ProbeResult {
                ok: false,
                format: "LV2".into(),
                name: String::new(),
                vendor: String::new(),
                version: String::new(),
                plugin_uri: wanted_uri.unwrap_or("").into(),
                inputs: 0,
                outputs: 0,
                latency_samples: 0,
                parameters: Vec::new(),
                error: Some(e),
            },
        }
    }

    unsafe fn flush_worker(&self, handle: *mut c_void) {
        if self.worker_iface.is_null() {
            return;
        }
        let wi = &*self.worker_iface;
        let ws_ptr = (&*self._features._worker_state) as *const Mutex<WorkerState> as *mut c_void;
        let jobs: Vec<Vec<u8>> = self
            ._features
            ._worker_state
            .lock()
            .map(|mut g| std::mem::take(&mut g.pending_jobs))
            .unwrap_or_default();
        if let Some(work_fn) = wi.work {
            for job in &jobs {
                work_fn(
                    handle,
                    worker_respond_cb,
                    ws_ptr,
                    job.len() as u32,
                    job.as_ptr() as *const c_void,
                );
            }
        }
        let responses: Vec<Vec<u8>> = self
            ._features
            ._worker_state
            .lock()
            .map(|mut g| std::mem::take(&mut g.pending_responses))
            .unwrap_or_default();
        if let Some(resp_fn) = wi.work_response {
            for resp in &responses {
                resp_fn(handle, resp.len() as u32, resp.as_ptr() as *const c_void);
            }
        }
        if let Some(end_fn) = wi.end_run {
            end_fn(handle);
        }
    }
}

impl DspStage for Lv2Stage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        let n = left.len().min(right.len());
        if n == 0 {
            return;
        }
        if self.scratch_l.len() < n {
            self.scratch_l.resize(n, 0.0);
            self.scratch_r.resize(n, 0.0);
            self.sidechain_zero.resize(n, 0.0);
            self.out_l.resize(n, 0.0);
            self.out_r.resize(n, 0.0);
            self.discard_out.resize(n, 0.0);
        }
        self.scratch_l[..n].copy_from_slice(&left[..n]);
        self.scratch_r[..n].copy_from_slice(&right[..n]);

        unsafe {
            let d = &*self.desc;
            let (Some(connect_port), Some(run)) = (d.connect_port, d.run) else {
                return;
            };
            let reset_atoms = |bufs: &mut [Box<[u8; 4096]>], seq_urid: u32| {
                for buf in bufs {
                    let hdr = &mut *(buf.as_mut_ptr() as *mut Lv2AtomSequenceHeader);
                    hdr.size = (4096 - 8) as u32;
                    hdr.r#type = seq_urid;
                }
            };
            if self.handles.len() == 2 {
                reset_atoms(&mut self.atom_out_bufs, self._features.atom_sequence_urid);
                connect_port(self.handles[0], self.audio_in_ports[0], self.scratch_l.as_mut_ptr() as *mut c_void);
                for &extra_in in &self.extra_audio_in_ports {
                    connect_port(self.handles[0], extra_in, self.sidechain_zero.as_mut_ptr() as *mut c_void);
                }
                connect_port(self.handles[0], self.audio_out_ports[0], self.out_l.as_mut_ptr() as *mut c_void);
                for &extra_out in &self.extra_audio_out_ports {
                    connect_port(self.handles[0], extra_out, self.discard_out.as_mut_ptr() as *mut c_void);
                }
                run(self.handles[0], n as u32);
                self.flush_worker(self.handles[0]);

                reset_atoms(&mut self.atom_out_bufs, self._features.atom_sequence_urid);
                connect_port(self.handles[1], self.audio_in_ports[0], self.scratch_r.as_mut_ptr() as *mut c_void);
                for &extra_in in &self.extra_audio_in_ports {
                    connect_port(self.handles[1], extra_in, self.sidechain_zero.as_mut_ptr() as *mut c_void);
                }
                connect_port(self.handles[1], self.audio_out_ports[0], self.out_r.as_mut_ptr() as *mut c_void);
                for &extra_out in &self.extra_audio_out_ports {
                    connect_port(self.handles[1], extra_out, self.discard_out.as_mut_ptr() as *mut c_void);
                }
                run(self.handles[1], n as u32);
                self.flush_worker(self.handles[1]);
            } else {
                reset_atoms(&mut self.atom_out_bufs, self._features.atom_sequence_urid);
                let h = self.handles[0];
                connect_port(h, self.audio_in_ports[0], self.scratch_l.as_mut_ptr() as *mut c_void);
                if self.audio_in_ports.len() >= 2 {
                    connect_port(h, self.audio_in_ports[1], self.scratch_r.as_mut_ptr() as *mut c_void);
                }
                for &extra_in in &self.extra_audio_in_ports {
                    connect_port(h, extra_in, self.sidechain_zero.as_mut_ptr() as *mut c_void);
                }
                connect_port(h, self.audio_out_ports[0], self.out_l.as_mut_ptr() as *mut c_void);
                if self.audio_out_ports.len() >= 2 {
                    connect_port(h, self.audio_out_ports[1], self.out_r.as_mut_ptr() as *mut c_void);
                }
                for &extra_out in &self.extra_audio_out_ports {
                    connect_port(h, extra_out, self.discard_out.as_mut_ptr() as *mut c_void);
                }
                run(h, n as u32);
                self.flush_worker(h);
                if self.audio_out_ports.len() == 1 {
                    self.out_r[..n].copy_from_slice(&self.out_l[..n]);
                }
            }
        }
        left[..n].copy_from_slice(&self.out_l[..n]);
        right[..n].copy_from_slice(&self.out_r[..n]);
    }

    fn latency_samples(&self) -> usize {
        if let Some(slot) = self.latency_slot {
            let v = self.control_values[slot];
            if v.is_finite() && v > 0.0 {
                return v.round() as usize;
            }
        }
        0
    }

    fn set_intensity(&mut self, intensity: f32) {
        let i = intensity.clamp(0.0, 100.0);
        let is_dragonfly = self.plugin_name.to_ascii_lowercase().contains("dragonfly")
            || self.plugin_uri.to_ascii_lowercase().contains("dragonfly");
        let interp = |gentle: f32, default: f32, strong: f32| -> f32 {
            if i <= 50.0 {
                gentle + (default - gentle) * (i / 50.0)
            } else {
                default + (strong - default) * ((i - 50.0) / 50.0)
            }
        };

        for (slot, cp) in self.control_ports.iter().enumerate() {
            if !matches!(cp.kind, Lv2PortKind::ControlIn) {
                continue;
            }
            let sym = cp.symbol.to_ascii_lowercase();
            let nam = cp.name.to_ascii_lowercase();
            if is_dragonfly {
                let v = match sym.as_str() {
                    "dry_level" => Some(interp(95.0, cp.default, 65.0)),
                    "early_level" => Some(interp(0.0, cp.default, 25.0)),
                    "late_level" => Some(interp(5.0, cp.default, 45.0)),
                    "decay" => Some(interp(cp.default, cp.default, cp.default * 1.35)),
                    "size" => Some(interp(cp.default, cp.default, cp.default * 1.2)),
                    _ => None,
                };
                if let Some(val) = v {
                    self.control_values[slot] = val.clamp(cp.min, cp.max);
                }
            } else if ["wet", "mix", "amount", "depth", "vad", "threshold"]
                .iter()
                .any(|tok| sym.contains(tok) || nam.contains(tok))
            {
                let val = interp(cp.min, cp.default, cp.max);
                self.control_values[slot] = val.clamp(cp.min, cp.max);
            }
        }
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let needle = param.to_ascii_lowercase();
        for (slot, cp) in self.control_ports.iter().enumerate() {
            if matches!(cp.kind, Lv2PortKind::ControlIn)
                && (cp.symbol.eq_ignore_ascii_case(param)
                    || cp.name.eq_ignore_ascii_case(param)
                    || cp.name.to_ascii_lowercase().contains(&needle))
            {
                self.control_values[slot] = value.clamp(cp.min, cp.max);
                return true;
            }
        }
        false
    }

    fn reset(&mut self) {
        unsafe {
            let d = &*self.desc;
            for &h in &self.handles {
                if let Some(deact) = d.deactivate {
                    deact(h);
                }
                if let Some(act) = d.activate {
                    act(h);
                }
            }
        }
    }
}

impl Drop for Lv2Stage {
    fn drop(&mut self) {
        unsafe {
            let d = &*self.desc;
            for &h in &self.handles {
                if let Some(deact) = d.deactivate {
                    deact(h);
                }
                if let Some(clean) = d.cleanup {
                    clean(h);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_and_processes_installed_lv2_if_present() {
        let home = std::env::var("HOME").unwrap_or_default();
        let path = PathBuf::from(home).join(".lv2/DragonflyRoomReverb.lv2");
        if !path.is_dir() {
            return;
        }
        let probe = Lv2Stage::probe(&path, None);
        assert!(probe.ok, "LV2 probe failed: {:?}", probe.error);
        assert!(probe.inputs >= 2 && probe.outputs >= 2);
        assert!(!probe.parameters.is_empty());

        let mut st = Lv2Stage::load(&path, None, 48_000, 60.0).expect("load DragonflyRoomReverb.lv2");
        let mut l = vec![0.1_f32; 256];
        let mut r = vec![0.1_f32; 256];
        st.process(&mut l, &mut r);
        assert!(l.iter().all(|x| x.is_finite()));
        assert!(r.iter().all(|x| x.is_finite()));
    }

    #[test]
    fn parses_lsp_prefixed_multi_plugin_manifest_and_separates_optional_sidechain() {
        let tmp = std::env::temp_dir().join(format!(
            "wc_lv2_lsp_test_{}.lv2",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        fs::write(
            tmp.join("manifest.ttl"),
            r#"
@prefix lv2:  <http://lv2plug.in/ns/lv2core#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix plug: <http://lsp-plug.in/plugins/lv2/> .

plug:autogain_mono
    a lv2:Plugin, lv2:DynamicsPlugin ;
    lv2:binary <lsp-plugins-lv2.so> ;
    rdfs:seeAlso <autogain_mono.ttl> .

plug:autogain_stereo
    a lv2:Plugin, lv2:DynamicsPlugin ;
    lv2:binary <lsp-plugins-lv2.so> ;
    rdfs:seeAlso <autogain_stereo.ttl> .
"#,
        )
        .unwrap();

        fs::write(
            tmp.join("autogain_mono.ttl"),
            r#"
@prefix doap: <http://usefulinc.com/ns/doap#> .
@prefix lv2:  <http://lv2plug.in/ns/lv2core#> .
@prefix plug: <http://lsp-plug.in/plugins/lv2/> .
@prefix rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

plug:autogain_mono
    a lv2:DynamicsPlugin, lv2:Plugin ;
    doap:name "LSP Autogain Mono" ;
    lv2:port [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 0 ;
        lv2:symbol "in" ;
        lv2:name "Input" ;
    ] , [
        a lv2:OutputPort, lv2:AudioPort ;
        lv2:index 1 ;
        lv2:symbol "out" ;
        lv2:name "Output" ;
    ] , [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 2 ;
        lv2:symbol "sc" ;
        lv2:name "Sidechain input" ;
        lv2:portProperty lv2:connectionOptional ;
    ] , [
        a lv2:InputPort, lv2:ControlPort ;
        lv2:index 3 ;
        lv2:symbol "enabled" ;
        lv2:name "Enabled" ;
        lv2:portProperty lv2:toggled ;
        lv2:minimum 0 ;
        lv2:maximum 1 ;
        lv2:default 1 ;
        lv2:scalePoint [ rdfs:label "Off" ; rdf:value 0 ] , [ rdfs:label "On" ; rdf:value 1 ] ;
    ] .
"#,
        )
        .unwrap();

        fs::write(
            tmp.join("autogain_stereo.ttl"),
            r#"
@prefix doap: <http://usefulinc.com/ns/doap#> .
@prefix lv2:  <http://lv2plug.in/ns/lv2core#> .
@prefix plug: <http://lsp-plug.in/plugins/lv2/> .

plug:autogain_stereo
    a lv2:DynamicsPlugin, lv2:Plugin ;
    doap:name "LSP Autogain Stereo" ;
    lv2:port [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 0 ;
        lv2:symbol "in_l" ;
        lv2:name "Input L" ;
    ] , [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 1 ;
        lv2:symbol "in_r" ;
        lv2:name "Input R" ;
    ] , [
        a lv2:OutputPort, lv2:AudioPort ;
        lv2:index 2 ;
        lv2:symbol "out_l" ;
        lv2:name "Output L" ;
    ] , [
        a lv2:OutputPort, lv2:AudioPort ;
        lv2:index 3 ;
        lv2:symbol "out_r" ;
        lv2:name "Output R" ;
    ] .
"#,
        )
        .unwrap();

        let mono = parse_lv2_bundle(&tmp, Some("http://lsp-plug.in/plugins/lv2/autogain_mono"))
            .expect("parse autogain_mono");
        assert_eq!(mono.plugin_uri, "http://lsp-plug.in/plugins/lv2/autogain_mono");
        assert_eq!(mono.name, "LSP Autogain Mono");
        let primary_in: Vec<_> = mono
            .ports
            .iter()
            .filter(|p| matches!(p.kind, Lv2PortKind::AudioIn) && !p.is_optional_audio)
            .collect();
        let opt_in: Vec<_> = mono
            .ports
            .iter()
            .filter(|p| matches!(p.kind, Lv2PortKind::AudioIn) && p.is_optional_audio)
            .collect();
        let primary_out: Vec<_> = mono
            .ports
            .iter()
            .filter(|p| matches!(p.kind, Lv2PortKind::AudioOut) && !p.is_optional_audio)
            .collect();
        assert_eq!(primary_in.len(), 1);
        assert_eq!(opt_in.len(), 1);
        assert_eq!(opt_in[0].symbol, "sc");
        assert_eq!(primary_out.len(), 1);
        assert!(mono.ports.iter().any(|p| p.symbol == "enabled" && p.is_boolean));

        let stereo = parse_lv2_bundle(&tmp, Some("http://lsp-plug.in/plugins/lv2/autogain_stereo"))
            .expect("parse autogain_stereo");
        assert_eq!(stereo.name, "LSP Autogain Stereo");
        assert_eq!(
            stereo.ports.iter().filter(|p| matches!(p.kind, Lv2PortKind::AudioIn)).count(),
            2
        );
        assert_eq!(
            stereo.ports.iter().filter(|p| matches!(p.kind, Lv2PortKind::AudioOut)).count(),
            2
        );

        let _ = fs::remove_dir_all(&tmp);
    }
}
