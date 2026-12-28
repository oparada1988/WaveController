//! Native LADSPA `.so` plugin host (`libloading`).
//!
//! Powers ultra-low-latency RNNoise (`librnnoise_ladspa.so`) as well as any
//! user-installed mono or stereo LADSPA plugin cleanly inside the DSP host.

use crate::protocol::{ParamInfo, ProbeResult};
use crate::stage::DspStage;
use libloading::Library;
use std::ffi::{c_char, c_int, c_ulong, c_void, CStr};
use std::path::Path;

const LADSPA_PORT_INPUT: c_int = 0x1;
const LADSPA_PORT_OUTPUT: c_int = 0x2;
const LADSPA_PORT_CONTROL: c_int = 0x4;
const LADSPA_PORT_AUDIO: c_int = 0x8;

const LADSPA_HINT_BOUNDED_BELOW: c_int = 0x1;
const LADSPA_HINT_BOUNDED_ABOVE: c_int = 0x2;
const LADSPA_HINT_TOGGLED: c_int = 0x4;
const LADSPA_HINT_SAMPLE_RATE: c_int = 0x8;
const LADSPA_HINT_DEFAULT_MASK: c_int = 0x3C0;
const LADSPA_HINT_DEFAULT_MINIMUM: c_int = 0x40;
const LADSPA_HINT_DEFAULT_LOW: c_int = 0x80;
const LADSPA_HINT_DEFAULT_MIDDLE: c_int = 0xC0;
const LADSPA_HINT_DEFAULT_HIGH: c_int = 0x100;
const LADSPA_HINT_DEFAULT_MAXIMUM: c_int = 0x140;
const LADSPA_HINT_DEFAULT_0: c_int = 0x200;
const LADSPA_HINT_DEFAULT_1: c_int = 0x240;
const LADSPA_HINT_DEFAULT_100: c_int = 0x280;
const LADSPA_HINT_DEFAULT_440: c_int = 0x2C0;

#[repr(C)]
struct LadspaPortRangeHint {
    hint_descriptor: c_int,
    lower_bound: f32,
    upper_bound: f32,
}

#[repr(C)]
struct LadspaDescriptor {
    unique_id: c_ulong,
    label: *const c_char,
    properties: c_int,
    name: *const c_char,
    maker: *const c_char,
    copyright: *const c_char,
    port_count: c_ulong,
    port_descriptors: *const c_int,
    port_names: *const *const c_char,
    port_range_hints: *const LadspaPortRangeHint,
    implementation_data: *mut c_void,
    instantiate: Option<unsafe extern "C" fn(*const LadspaDescriptor, c_ulong) -> *mut c_void>,
    connect_port: Option<unsafe extern "C" fn(*mut c_void, c_ulong, *mut f32)>,
    activate: Option<unsafe extern "C" fn(*mut c_void)>,
    run: Option<unsafe extern "C" fn(*mut c_void, c_ulong)>,
    run_adding: Option<unsafe extern "C" fn(*mut c_void, c_ulong)>,
    set_run_adding_gain: Option<unsafe extern "C" fn(*mut c_void, f32)>,
    deactivate: Option<unsafe extern "C" fn(*mut c_void)>,
    cleanup: Option<unsafe extern "C" fn(*mut c_void)>,
}

type LadspaDescriptorFn = unsafe extern "C" fn(c_ulong) -> *const LadspaDescriptor;

#[derive(Clone)]
struct ControlPortMeta {
    port_idx: usize,
    name: String,
    min: f32,
    max: f32,
    default: f32,
    is_boolean: bool,
    is_output: bool,
}

pub struct LadspaStage {
    _lib: Library,
    desc: *const LadspaDescriptor,
    handles: Vec<*mut c_void>,
    audio_in_ports: Vec<usize>,
    audio_out_ports: Vec<usize>,
    controls: Vec<ControlPortMeta>,
    // Heap-pinned control value slots (addresses never move while plugin is connected)
    control_values: Box<[f32]>,
    latency_port_slot: Option<usize>,
    fallback_latency: usize,
    plugin_name: String,
    scratch_l: Vec<f32>,
    scratch_r: Vec<f32>,
    out_l: Vec<f32>,
    out_r: Vec<f32>,
}

unsafe impl Send for LadspaStage {}

fn default_from_hint(h: &LadspaPortRangeHint, sr: f32) -> (f32, f32, f32) {
    let scale = if (h.hint_descriptor & LADSPA_HINT_SAMPLE_RATE) != 0 {
        sr
    } else {
        1.0
    };
    let mut min = if (h.hint_descriptor & LADSPA_HINT_BOUNDED_BELOW) != 0 {
        h.lower_bound * scale
    } else {
        0.0
    };
    let mut max = if (h.hint_descriptor & LADSPA_HINT_BOUNDED_ABOVE) != 0 {
        h.upper_bound * scale
    } else {
        min.max(1.0)
    };
    if max < min {
        std::mem::swap(&mut min, &mut max);
    }
    let def = match h.hint_descriptor & LADSPA_HINT_DEFAULT_MASK {
        LADSPA_HINT_DEFAULT_MINIMUM => min,
        LADSPA_HINT_DEFAULT_LOW => min + 0.25 * (max - min),
        LADSPA_HINT_DEFAULT_MIDDLE => min + 0.5 * (max - min),
        LADSPA_HINT_DEFAULT_HIGH => min + 0.75 * (max - min),
        LADSPA_HINT_DEFAULT_MAXIMUM => max,
        LADSPA_HINT_DEFAULT_0 => 0.0,
        LADSPA_HINT_DEFAULT_1 => 1.0,
        LADSPA_HINT_DEFAULT_100 => 100.0,
        LADSPA_HINT_DEFAULT_440 => 440.0,
        _ => min,
    };
    (min, max, def.clamp(min, max))
}

unsafe fn find_descriptor(
    lib: &Library,
    wanted_label: Option<&str>,
) -> Result<*const LadspaDescriptor, String> {
    let getter: libloading::Symbol<LadspaDescriptorFn> = lib
        .get(b"ladspa_descriptor\0")
        .map_err(|e| format!("Missing ladspa_descriptor symbol: {e}"))?;

    let mut first: Option<*const LadspaDescriptor> = None;
    for idx in 0..128 {
        let d = getter(idx);
        if d.is_null() {
            break;
        }
        if first.is_none() {
            first = Some(d);
        }
        if let Some(target) = wanted_label {
            if !(*d).label.is_null() {
                let lbl = CStr::from_ptr((*d).label).to_string_lossy();
                if lbl.eq_ignore_ascii_case(target) {
                    return Ok(d);
                }
            }
        } else {
            return Ok(d);
        }
    }
    first.ok_or_else(|| "No LADSPA descriptors found in library".into())
}

impl LadspaStage {
    pub fn load(
        path: &Path,
        label: Option<&str>,
        sample_rate: u32,
        intensity: f32,
    ) -> Result<Self, String> {
        unsafe {
            let lib =
                Library::new(path).map_err(|e| format!("Failed to load LADSPA {}: {e}", path.display()))?;
            let desc = find_descriptor(&lib, label)?;
            let d = &*desc;
            let plugin_name = if !d.name.is_null() {
                CStr::from_ptr(d.name).to_string_lossy().into_owned()
            } else {
                path.file_stem()
                    .and_then(|s| s.to_str())
                    .unwrap_or("LADSPA")
                    .to_string()
            };

            let port_count = d.port_count as usize;
            let mut audio_in_ports = Vec::new();
            let mut audio_out_ports = Vec::new();
            let mut controls = Vec::new();
            let mut control_vals = Vec::new();
            let mut latency_port_slot = None;

            for i in 0..port_count {
                let pdesc = *d.port_descriptors.add(i);
                let pname = if !d.port_names.is_null() && !(*d.port_names.add(i)).is_null() {
                    CStr::from_ptr(*d.port_names.add(i))
                        .to_string_lossy()
                        .into_owned()
                } else {
                    format!("port_{i}")
                };

                if (pdesc & LADSPA_PORT_AUDIO) != 0 {
                    if (pdesc & LADSPA_PORT_INPUT) != 0 {
                        audio_in_ports.push(i);
                    } else if (pdesc & LADSPA_PORT_OUTPUT) != 0 {
                        audio_out_ports.push(i);
                    }
                } else if (pdesc & LADSPA_PORT_CONTROL) != 0 {
                    let hint = &*d.port_range_hints.add(i);
                    let (min, max, def) = default_from_hint(hint, sample_rate as f32);
                    let is_output = (pdesc & LADSPA_PORT_OUTPUT) != 0;
                    let slot = control_vals.len();
                    control_vals.push(def);
                    if is_output && pname.to_ascii_lowercase().contains("latency") {
                        latency_port_slot = Some(slot);
                    }
                    controls.push(ControlPortMeta {
                        port_idx: i,
                        name: pname,
                        min,
                        max,
                        default: def,
                        is_boolean: (hint.hint_descriptor & LADSPA_HINT_TOGGLED) != 0,
                        is_output,
                    });
                }
            }

            if audio_in_ports.is_empty() || audio_out_ports.is_empty() {
                return Err(format!("LADSPA plugin '{plugin_name}' has no audio I/O ports"));
            }

            let instantiate = d
                .instantiate
                .ok_or_else(|| "LADSPA descriptor missing instantiate()".to_string())?;
            let connect_port = d
                .connect_port
                .ok_or_else(|| "LADSPA descriptor missing connect_port()".to_string())?;

            // Mono plugins get 2 independent handles (L + R) so stereo mics/tracks process cleanly
            let num_instances = if audio_in_ports.len() == 1 && audio_out_ports.len() == 1 {
                2
            } else {
                1
            };

            let mut control_values = control_vals.into_boxed_slice();
            let mut handles = Vec::with_capacity(num_instances);
            for _ in 0..num_instances {
                let h = instantiate(desc, sample_rate as c_ulong);
                if h.is_null() {
                    for prev in handles {
                        if let Some(deact) = d.deactivate {
                            deact(prev);
                        }
                        if let Some(clean) = d.cleanup {
                            clean(prev);
                        }
                    }
                    return Err(format!("LADSPA instantiate() failed for '{plugin_name}'"));
                }
                for (slot, meta) in controls.iter().enumerate() {
                    connect_port(h, meta.port_idx as c_ulong, &mut control_values[slot] as *mut f32);
                }
                if let Some(act) = d.activate {
                    act(h);
                }
                handles.push(h);
            }

            // RNNoise LADSPA uses 480-sample (10 ms @ 48 kHz) frames without exporting a latency port
            let fallback_latency = if plugin_name.to_ascii_lowercase().contains("noise suppressor") {
                480
            } else {
                0
            };

            let mut stage = Self {
                _lib: lib,
                desc,
                handles,
                audio_in_ports,
                audio_out_ports,
                controls,
                control_values,
                latency_port_slot,
                fallback_latency,
                plugin_name,
                scratch_l: vec![0.0; 4096],
                scratch_r: vec![0.0; 4096],
                out_l: vec![0.0; 4096],
                out_r: vec![0.0; 4096],
            };
            stage.set_intensity(intensity);
            Ok(stage)
        }
    }

    pub fn probe(path: &Path, label: Option<&str>) -> ProbeResult {
        match Self::load(path, label, 48_000, 50.0) {
            Ok(stage) => {
                let params = stage
                    .controls
                    .iter()
                    .filter(|c| !c.is_output)
                    .map(|c| ParamInfo {
                        id: c.name.clone(),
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
                    format: "LADSPA".into(),
                    name: stage.plugin_name.clone(),
                    vendor: "LADSPA".into(),
                    version: "1.0.0".into(),
                    plugin_uri: String::new(),
                    inputs: stage.audio_in_ports.len(),
                    outputs: stage.audio_out_ports.len(),
                    latency_samples: stage.latency_samples(),
                    parameters: params,
                    error: None,
                }
            }
            Err(e) => ProbeResult {
                ok: false,
                format: "LADSPA".into(),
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
}

impl DspStage for LadspaStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        let n = left.len().min(right.len());
        if n == 0 {
            return;
        }
        if self.scratch_l.len() < n {
            self.scratch_l.resize(n, 0.0);
            self.scratch_r.resize(n, 0.0);
            self.out_l.resize(n, 0.0);
            self.out_r.resize(n, 0.0);
        }
        self.scratch_l[..n].copy_from_slice(&left[..n]);
        self.scratch_r[..n].copy_from_slice(&right[..n]);

        unsafe {
            let d = &*self.desc;
            let (Some(connect_port), Some(run)) = (d.connect_port, d.run) else {
                return;
            };
            if self.handles.len() == 2 {
                connect_port(self.handles[0], self.audio_in_ports[0] as c_ulong, self.scratch_l.as_mut_ptr());
                connect_port(self.handles[0], self.audio_out_ports[0] as c_ulong, self.out_l.as_mut_ptr());
                run(self.handles[0], n as c_ulong);

                connect_port(self.handles[1], self.audio_in_ports[0] as c_ulong, self.scratch_r.as_mut_ptr());
                connect_port(self.handles[1], self.audio_out_ports[0] as c_ulong, self.out_r.as_mut_ptr());
                run(self.handles[1], n as c_ulong);
            } else {
                let h = self.handles[0];
                connect_port(h, self.audio_in_ports[0] as c_ulong, self.scratch_l.as_mut_ptr());
                if self.audio_in_ports.len() >= 2 {
                    connect_port(h, self.audio_in_ports[1] as c_ulong, self.scratch_r.as_mut_ptr());
                }
                connect_port(h, self.audio_out_ports[0] as c_ulong, self.out_l.as_mut_ptr());
                if self.audio_out_ports.len() >= 2 {
                    connect_port(h, self.audio_out_ports[1] as c_ulong, self.out_r.as_mut_ptr());
                }
                run(h, n as c_ulong);
                if self.audio_out_ports.len() == 1 {
                    self.out_r[..n].copy_from_slice(&self.out_l[..n]);
                }
            }
        }
        left[..n].copy_from_slice(&self.out_l[..n]);
        right[..n].copy_from_slice(&self.out_r[..n]);
    }

    fn latency_samples(&self) -> usize {
        if let Some(slot) = self.latency_port_slot {
            let v = self.control_values[slot];
            if v.is_finite() && v > 0.0 {
                return v.round() as usize;
            }
        }
        self.fallback_latency
    }

    fn set_intensity(&mut self, intensity: f32) {
        let i = intensity.clamp(0.0, 100.0);
        for (slot, meta) in self.controls.iter().enumerate() {
            if meta.is_output {
                continue;
            }
            let nlow = meta.name.to_ascii_lowercase();
            if nlow.contains("vad threshold") {
                // Match WaveController's tuned RNNoise VAD curve: 20% -> 50% -> 80%
                let val = if i <= 50.0 {
                    20.0 + (50.0 - 20.0) * (i / 50.0)
                } else {
                    50.0 + (80.0 - 50.0) * ((i - 50.0) / 50.0)
                };
                self.control_values[slot] = val.clamp(meta.min, meta.max);
            } else if nlow.contains("wet") || nlow.contains("mix") || nlow.contains("amount") {
                let val = meta.min + (meta.max - meta.min) * (i / 100.0);
                self.control_values[slot] = val.clamp(meta.min, meta.max);
            }
        }
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let needle = param.to_ascii_lowercase();
        for (slot, meta) in self.controls.iter().enumerate() {
            if !meta.is_output
                && (meta.name.eq_ignore_ascii_case(param)
                    || meta.name.to_ascii_lowercase().contains(&needle))
            {
                self.control_values[slot] = value.clamp(meta.min, meta.max);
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

impl Drop for LadspaStage {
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
