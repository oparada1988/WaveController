//! Native CLAP `.clap` plugin host (`clap-sys` 0.6 + `libloading`).
//!
//! Loads standard Linux `.clap` shared libraries via `clap_entry`, negotiates
//! audio ports, enumerates & automates `CLAP_EXT_PARAMS` via `clap_input_events`,
//! and queries exact latency via `CLAP_EXT_LATENCY`.

use crate::protocol::{ParamInfo, ProbeResult};
use crate::stage::DspStage;
use clap_sys::audio_buffer::clap_audio_buffer;
use clap_sys::entry::clap_plugin_entry;
use clap_sys::events::{
    clap_event_header, clap_event_param_value, clap_input_events, clap_output_events,
    CLAP_CORE_EVENT_SPACE_ID, CLAP_EVENT_PARAM_VALUE,
};
use clap_sys::ext::audio_ports::{clap_audio_port_info, clap_plugin_audio_ports, CLAP_EXT_AUDIO_PORTS};
use clap_sys::ext::latency::{clap_host_latency, clap_plugin_latency, CLAP_EXT_LATENCY};
use clap_sys::ext::log::{clap_host_log, clap_log_severity, CLAP_EXT_LOG};
use clap_sys::ext::params::{
    clap_host_params, clap_param_info, clap_plugin_params, CLAP_EXT_PARAMS, CLAP_PARAM_IS_READONLY,
    CLAP_PARAM_IS_STEPPED,
};
use clap_sys::factory::plugin_factory::{clap_plugin_factory, CLAP_PLUGIN_FACTORY_ID};
use clap_sys::host::clap_host;
use clap_sys::id::clap_id;
use clap_sys::plugin::{clap_plugin, clap_plugin_descriptor};
use clap_sys::process::clap_process;
use clap_sys::version::CLAP_VERSION;
use libloading::Library;
use std::ffi::{c_char, c_void, CStr, CString};
use std::path::Path;

// ---------------------------------------------------------------------------
// CLAP Host Extension Callbacks
// ---------------------------------------------------------------------------

unsafe extern "C" fn host_log_cb(
    _host: *const clap_host,
    _severity: clap_log_severity,
    _msg: *const c_char,
) {
}

static HOST_LOG_EXT: clap_host_log = clap_host_log {
    log: Some(host_log_cb),
};

unsafe extern "C" fn host_latency_changed(_host: *const clap_host) {}

static HOST_LATENCY_EXT: clap_host_latency = clap_host_latency {
    changed: Some(host_latency_changed),
};

unsafe extern "C" fn host_params_rescan(_host: *const clap_host, _flags: u32) {}
unsafe extern "C" fn host_params_clear(_host: *const clap_host, _param_id: clap_id, _flags: u32) {}
unsafe extern "C" fn host_params_request_flush(_host: *const clap_host) {}

static HOST_PARAMS_EXT: clap_host_params = clap_host_params {
    rescan: Some(host_params_rescan),
    clear: Some(host_params_clear),
    request_flush: Some(host_params_request_flush),
};

unsafe extern "C" fn host_get_extension(
    _host: *const clap_host,
    extension_id: *const c_char,
) -> *const c_void {
    if extension_id.is_null() {
        return std::ptr::null();
    }
    let ext = CStr::from_ptr(extension_id);
    if ext == CLAP_EXT_LOG {
        (&HOST_LOG_EXT as *const clap_host_log) as *const c_void
    } else if ext == CLAP_EXT_LATENCY {
        (&HOST_LATENCY_EXT as *const clap_host_latency) as *const c_void
    } else if ext == CLAP_EXT_PARAMS {
        (&HOST_PARAMS_EXT as *const clap_host_params) as *const c_void
    } else {
        std::ptr::null()
    }
}

unsafe extern "C" fn host_request_restart(_host: *const clap_host) {}
unsafe extern "C" fn host_request_process(_host: *const clap_host) {}
unsafe extern "C" fn host_request_callback(_host: *const clap_host) {}

// ---------------------------------------------------------------------------
// Input/Output Event Lists for CLAP process()
// ---------------------------------------------------------------------------

struct PendingParamEvents {
    events: Vec<clap_event_param_value>,
}

unsafe extern "C" fn in_events_size(list: *const clap_input_events) -> u32 {
    if list.is_null() || (*list).ctx.is_null() {
        return 0;
    }
    let pending = &*((*list).ctx as *const PendingParamEvents);
    pending.events.len() as u32
}

unsafe extern "C" fn in_events_get(
    list: *const clap_input_events,
    index: u32,
) -> *const clap_event_header {
    if list.is_null() || (*list).ctx.is_null() {
        return std::ptr::null();
    }
    let pending = &*((*list).ctx as *const PendingParamEvents);
    pending
        .events
        .get(index as usize)
        .map(|ev| &ev.header as *const clap_event_header)
        .unwrap_or(std::ptr::null())
}

unsafe extern "C" fn out_events_try_push(
    _list: *const clap_output_events,
    _event: *const clap_event_header,
) -> bool {
    true
}

fn cstr_from_buf(buf: &[c_char]) -> String {
    let bytes: Vec<u8> = buf
        .iter()
        .take_while(|&&c| c != 0)
        .map(|&c| c as u8)
        .collect();
    String::from_utf8_lossy(&bytes).into_owned()
}

#[derive(Clone)]
struct ClapParamMeta {
    id: clap_id,
    cookie: *mut c_void,
    name: String,
    min: f64,
    max: f64,
    default: f64,
    is_boolean: bool,
    readonly: bool,
}

unsafe impl Send for ClapParamMeta {}

// ---------------------------------------------------------------------------
// Live CLAP Host Stage
// ---------------------------------------------------------------------------

pub struct ClapStage {
    entry: *const clap_plugin_entry,
    _host_name: CString,
    _host_vendor: CString,
    _host_url: CString,
    _host_version: CString,
    _host: Box<clap_host>,
    plugin: *const clap_plugin,
    ext_latency: *const clap_plugin_latency,
    cached_latency: usize,
    plugin_name: String,
    vendor: String,
    version: String,
    plugin_id: String,
    in_channels: usize,
    out_channels: usize,
    params: Vec<ClapParamMeta>,
    pending_events: Box<PendingParamEvents>,
    steady_time: i64,
    in_l: Vec<f32>,
    in_r: Vec<f32>,
    out_l: Vec<f32>,
    out_r: Vec<f32>,
    _lib: Library,
}

unsafe impl Send for ClapStage {}

impl ClapStage {
    pub fn load(
        path: &Path,
        wanted_id: Option<&str>,
        sample_rate: u32,
        intensity: f32,
    ) -> Result<Self, String> {
        unsafe {
            let lib = Library::new(path)
                .map_err(|e| format!("Failed to load CLAP {}: {e}", path.display()))?;
            let entry_sym: libloading::Symbol<*const clap_plugin_entry> = lib
                .get(b"clap_entry\0")
                .map_err(|e| format!("CLAP missing clap_entry symbol: {e}"))?;
            let entry: *const clap_plugin_entry = *entry_sym;
            if entry.is_null() {
                return Err("CLAP clap_entry is null".into());
            }

            let path_cstr = CString::new(path.to_string_lossy().as_bytes())
                .map_err(|_| "Invalid CLAP path".to_string())?;
            if let Some(init_fn) = (*entry).init {
                if !init_fn(path_cstr.as_ptr()) {
                    return Err(format!("clap_entry.init failed for {}", path.display()));
                }
            }

            let get_factory = (*entry)
                .get_factory
                .ok_or_else(|| "CLAP missing get_factory".to_string())?;
            let factory = get_factory(CLAP_PLUGIN_FACTORY_ID.as_ptr()) as *const clap_plugin_factory;
            if factory.is_null() {
                return Err("CLAP plugin factory not found".into());
            }

            let count = (*factory)
                .get_plugin_count
                .map(|f| f(factory))
                .unwrap_or(0);
            if count == 0 {
                return Err("CLAP bundle exports 0 plugins".into());
            }

            let get_desc = (*factory)
                .get_plugin_descriptor
                .ok_or_else(|| "CLAP factory missing get_plugin_descriptor".to_string())?;
            let mut chosen_desc: *const clap_plugin_descriptor = std::ptr::null();
            for idx in 0..count {
                let d = get_desc(factory, idx);
                if d.is_null() {
                    continue;
                }
                if chosen_desc.is_null() {
                    chosen_desc = d;
                }
                if let Some(wid) = wanted_id {
                    if !(*d).id.is_null() && CStr::from_ptr((*d).id).to_string_lossy() == wid {
                        chosen_desc = d;
                        break;
                    }
                } else {
                    break;
                }
            }
            if chosen_desc.is_null() {
                return Err("No valid CLAP descriptor found".into());
            }

            let plugin_id = CStr::from_ptr((*chosen_desc).id).to_string_lossy().into_owned();
            let plugin_name = if !(*chosen_desc).name.is_null() {
                CStr::from_ptr((*chosen_desc).name).to_string_lossy().into_owned()
            } else {
                plugin_id.clone()
            };
            let vendor = if !(*chosen_desc).vendor.is_null() {
                CStr::from_ptr((*chosen_desc).vendor).to_string_lossy().into_owned()
            } else {
                "CLAP".into()
            };
            let version = if !(*chosen_desc).version.is_null() {
                CStr::from_ptr((*chosen_desc).version).to_string_lossy().into_owned()
            } else {
                "1.0.0".into()
            };

            let host_name = CString::new("WaveController DSP Host").unwrap();
            let host_vendor = CString::new("WaveController").unwrap();
            let host_url = CString::new("https://github.com/oparada1988/WaveController").unwrap();
            let host_version = CString::new("1.0.0").unwrap();
            let host = Box::new(clap_host {
                clap_version: CLAP_VERSION,
                host_data: std::ptr::null_mut(),
                name: host_name.as_ptr(),
                vendor: host_vendor.as_ptr(),
                url: host_url.as_ptr(),
                version: host_version.as_ptr(),
                get_extension: Some(host_get_extension),
                request_restart: Some(host_request_restart),
                request_process: Some(host_request_process),
                request_callback: Some(host_request_callback),
            });

            let create_plugin = (*factory)
                .create_plugin
                .ok_or_else(|| "CLAP factory missing create_plugin".to_string())?;
            let plugin = create_plugin(factory, &*host as *const clap_host, (*chosen_desc).id);
            if plugin.is_null() {
                return Err(format!("CLAP create_plugin failed for '{plugin_name}'"));
            }

            if let Some(init_fn) = (*plugin).init {
                if !init_fn(plugin) {
                    return Err(format!("CLAP plugin.init() failed for '{plugin_name}'"));
                }
            }

            // Query audio ports extension
            let mut in_channels = 2usize;
            let mut out_channels = 2usize;
            if let Some(get_ext) = (*plugin).get_extension {
                let ap = get_ext(plugin, CLAP_EXT_AUDIO_PORTS.as_ptr()) as *const clap_plugin_audio_ports;
                if !ap.is_null() {
                    if let Some(get_fn) = (*ap).get {
                        let mut info: clap_audio_port_info = std::mem::zeroed();
                        if get_fn(plugin, 0, true, &mut info) && info.channel_count > 0 {
                            in_channels = (info.channel_count as usize).clamp(1, 2);
                        }
                        let mut oinfo: clap_audio_port_info = std::mem::zeroed();
                        if get_fn(plugin, 0, false, &mut oinfo) && oinfo.channel_count > 0 {
                            out_channels = (oinfo.channel_count as usize).clamp(1, 2);
                        }
                    }
                }
            }

            // Query params extension
            let mut params = Vec::new();
            if let Some(get_ext) = (*plugin).get_extension {
                let pp = get_ext(plugin, CLAP_EXT_PARAMS.as_ptr()) as *const clap_plugin_params;
                if !pp.is_null() {
                    let pcount = (*pp).count.map(|f| f(plugin)).unwrap_or(0);
                    if let Some(get_info) = (*pp).get_info {
                        for idx in 0..pcount {
                            let mut info: clap_param_info = std::mem::zeroed();
                            if get_info(plugin, idx, &mut info) {
                                let is_bool = (info.flags & CLAP_PARAM_IS_STEPPED) != 0
                                    && (info.max_value - info.min_value).abs() <= 1.001;
                                params.push(ClapParamMeta {
                                    id: info.id,
                                    cookie: info.cookie,
                                    name: cstr_from_buf(&info.name),
                                    min: info.min_value,
                                    max: info.max_value,
                                    default: info.default_value,
                                    is_boolean: is_bool,
                                    readonly: (info.flags & CLAP_PARAM_IS_READONLY) != 0,
                                });
                            }
                        }
                    }
                }
            }

            let ext_latency = (*plugin)
                .get_extension
                .map(|f| f(plugin, CLAP_EXT_LATENCY.as_ptr()) as *const clap_plugin_latency)
                .unwrap_or(std::ptr::null());

            if let Some(activate) = (*plugin).activate {
                if !activate(plugin, sample_rate as f64, 16, 4096) {
                    return Err(format!("CLAP activate() failed for '{plugin_name}'"));
                }
            }
            if let Some(start_proc) = (*plugin).start_processing {
                let _ = start_proc(plugin);
            }

            let cached_latency = if !ext_latency.is_null() {
                (*ext_latency)
                    .get
                    .map(|get_lat| get_lat(plugin) as usize)
                    .unwrap_or(0)
            } else {
                0
            };

            let mut stage = Self {
                entry,
                _host_name: host_name,
                _host_vendor: host_vendor,
                _host_url: host_url,
                _host_version: host_version,
                _host: host,
                plugin,
                ext_latency,
                cached_latency,
                plugin_name,
                vendor,
                version,
                plugin_id,
                in_channels,
                out_channels,
                params,
                pending_events: Box::new(PendingParamEvents { events: Vec::new() }),
                steady_time: 0,
                in_l: vec![0.0; 4096],
                in_r: vec![0.0; 4096],
                out_l: vec![0.0; 4096],
                out_r: vec![0.0; 4096],
                _lib: lib,
            };
            stage.set_intensity(intensity);
            Ok(stage)
        }
    }

    fn refresh_latency(&mut self) {
        unsafe {
            if !self.ext_latency.is_null() {
                if let Some(get_lat) = (*self.ext_latency).get {
                    self.cached_latency = get_lat(self.plugin) as usize;
                }
            }
        }
    }

    pub fn probe(path: &Path, wanted_id: Option<&str>) -> ProbeResult {
        match Self::load(path, wanted_id, 48_000, 50.0) {
            Ok(mut stage) => {
                let mut l = [0.0_f32; 64];
                let mut r = [0.0_f32; 64];
                stage.process(&mut l, &mut r);
                stage.refresh_latency();

                let parameters = stage
                    .params
                    .iter()
                    .filter(|p| !p.readonly)
                    .map(|p| ParamInfo {
                        id: p.id.to_string(),
                        name: p.name.clone(),
                        min_value: p.min as f32,
                        max_value: p.max as f32,
                        default_value: p.default as f32,
                        unit: String::new(),
                        is_boolean: p.is_boolean,
                    })
                    .collect();

                ProbeResult {
                    ok: true,
                    format: "CLAP".into(),
                    name: stage.plugin_name.clone(),
                    vendor: stage.vendor.clone(),
                    version: stage.version.clone(),
                    plugin_uri: stage.plugin_id.clone(),
                    inputs: stage.in_channels,
                    outputs: stage.out_channels,
                    latency_samples: stage.latency_samples(),
                    parameters,
                    error: None,
                }
            }
            Err(e) => ProbeResult {
                ok: false,
                format: "CLAP".into(),
                name: String::new(),
                vendor: String::new(),
                version: String::new(),
                plugin_uri: String::new(),
                inputs: 0,
                outputs: 0,
                latency_samples: 0,
                parameters: Vec::new(),
                error: Some(e),
            },
        }
    }

    fn queue_param(&mut self, p: &ClapParamMeta, value: f64) {
        self.pending_events.events.push(clap_event_param_value {
            header: clap_event_header {
                size: std::mem::size_of::<clap_event_param_value>() as u32,
                time: 0,
                space_id: CLAP_CORE_EVENT_SPACE_ID,
                type_: CLAP_EVENT_PARAM_VALUE,
                flags: 0,
            },
            param_id: p.id,
            cookie: p.cookie,
            note_id: -1,
            port_index: -1,
            channel: -1,
            key: -1,
            value: value.clamp(p.min, p.max),
        });
    }
}

impl DspStage for ClapStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        let n = left.len().min(right.len());
        if n == 0 {
            return;
        }
        if self.in_l.len() < n {
            self.in_l.resize(n, 0.0);
            self.in_r.resize(n, 0.0);
            self.out_l.resize(n, 0.0);
            self.out_r.resize(n, 0.0);
        }
        self.in_l[..n].copy_from_slice(&left[..n]);
        self.in_r[..n].copy_from_slice(&right[..n]);
        self.out_l[..n].fill(0.0);
        self.out_r[..n].fill(0.0);

        let mut in_ptrs = [self.in_l.as_mut_ptr(), self.in_r.as_mut_ptr()];
        let mut out_ptrs = [self.out_l.as_mut_ptr(), self.out_r.as_mut_ptr()];

        let in_buf = clap_audio_buffer {
            data32: in_ptrs.as_mut_ptr(),
            data64: std::ptr::null_mut(),
            channel_count: self.in_channels as u32,
            latency: 0,
            constant_mask: 0,
        };
        let mut out_buf = clap_audio_buffer {
            data32: out_ptrs.as_mut_ptr(),
            data64: std::ptr::null_mut(),
            channel_count: self.out_channels as u32,
            latency: 0,
            constant_mask: 0,
        };

        let in_events = clap_input_events {
            ctx: (&*self.pending_events as *const PendingParamEvents) as *mut c_void,
            size: Some(in_events_size),
            get: Some(in_events_get),
        };
        let out_events = clap_output_events {
            ctx: std::ptr::null_mut(),
            try_push: Some(out_events_try_push),
        };

        let proc_ctx = clap_process {
            steady_time: self.steady_time,
            frames_count: n as u32,
            transport: std::ptr::null(),
            audio_inputs: &in_buf,
            audio_outputs: &mut out_buf,
            audio_inputs_count: 1,
            audio_outputs_count: 1,
            in_events: &in_events,
            out_events: &out_events,
        };

        unsafe {
            if let Some(process_fn) = (*self.plugin).process {
                let _ = process_fn(self.plugin, &proc_ctx);
            }
        }
        self.pending_events.events.clear();
        self.steady_time += n as i64;

        left[..n].copy_from_slice(&self.out_l[..n]);
        if self.out_channels == 1 {
            right[..n].copy_from_slice(&self.out_l[..n]);
        } else {
            right[..n].copy_from_slice(&self.out_r[..n]);
        }
    }

    fn latency_samples(&self) -> usize {
        // CLAP_EXT_LATENCY::get() is [main-thread] only; return value cached on load/reset.
        self.cached_latency
    }

    fn set_intensity(&mut self, intensity: f32) {
        let frac = (intensity.clamp(0.0, 100.0) / 100.0) as f64;
        let matching: Vec<(ClapParamMeta, f64)> = self
            .params
            .iter()
            .filter(|p| !p.readonly)
            .filter_map(|p| {
                let nlow = p.name.to_ascii_lowercase();
                if ["wet", "mix", "amount", "depth", "vad", "threshold"]
                    .iter()
                    .any(|tok| nlow.contains(tok))
                {
                    let val = p.min + (p.max - p.min) * frac;
                    Some((p.clone(), val))
                } else {
                    None
                }
            })
            .collect();
        for (p, v) in matching {
            self.queue_param(&p, v);
        }
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let parsed_id = param.parse::<clap_id>().ok();
        let needle = param.to_ascii_lowercase();
        let found = self
            .params
            .iter()
            .find(|p| {
                !p.readonly
                    && (parsed_id == Some(p.id)
                        || p.name.eq_ignore_ascii_case(param)
                        || p.name.to_ascii_lowercase().contains(&needle))
            })
            .cloned();
        if let Some(p) = found {
            self.queue_param(&p, value as f64);
            true
        } else {
            false
        }
    }

    fn reset(&mut self) {
        unsafe {
            if let Some(reset_fn) = (*self.plugin).reset {
                reset_fn(self.plugin);
            }
        }
        self.refresh_latency();
    }
}

impl Drop for ClapStage {
    fn drop(&mut self) {
        unsafe {
            if let Some(stop_fn) = (*self.plugin).stop_processing {
                stop_fn(self.plugin);
            }
            if let Some(deact_fn) = (*self.plugin).deactivate {
                deact_fn(self.plugin);
            }
            if let Some(destroy_fn) = (*self.plugin).destroy {
                destroy_fn(self.plugin);
            }
            if !self.entry.is_null() {
                if let Some(deinit_fn) = (*self.entry).deinit {
                    deinit_fn();
                }
            }
        }
    }
}
