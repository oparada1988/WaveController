//! Native VST3 `.vst3` plugin host (`vst3` 0.3 COM ABI + `libloading`).
//!
//! Supports Linux x86_64 `.vst3` bundles (`Contents/x86_64-linux/*.so`) with:
//! - Full `ModuleEntry` / `GetPluginFactory` / `ModuleExit` lifecycle
//! - `IHostApplication` host context
//! - `IComponent` + `IAudioProcessor` + `IEditController` (single-component or paired)
//! - Stereo & mono bus negotiation (`setBusArrangements` + `activateBus`)
//! - Live parameter automation via `IParameterChanges` / `IParamValueQueue`
//! - Exact plugin latency reporting via `IAudioProcessor::getLatencySamples()`

use crate::protocol::{ParamInfo, ProbeResult};
use crate::stage::DspStage;
use libloading::Library;
use std::cell::{Cell, RefCell};
use std::ffi::{c_char, c_void};
use std::fs;
use std::path::{Path, PathBuf};
use vst3::Steinberg::Vst::{
    AudioBusBuffers, AudioBusBuffers__type0, BusDirections_, BusInfo, IAudioProcessor,
    IAudioProcessorTrait, IComponent, IComponentTrait, IEditController, IEditControllerTrait,
    IHostApplication, IHostApplicationTrait, IParamValueQueue, IParamValueQueueTrait,
    IParameterChanges, IParameterChangesTrait, MediaTypes_, ParamID, ParamValue, ParameterInfo,
    ProcessContext, ProcessData, ProcessModes_, ProcessSetup, SpeakerArr, SymbolicSampleSizes_,
    String128,
};
use vst3::Steinberg::{
    int32, kResultFalse, kResultOk, tresult, FUnknown, IPluginBaseTrait, IPluginFactory,
    IPluginFactoryTrait, PClassInfo, PFactoryInfo, TUID,
};
use vst3::{Class, ComPtr, ComWrapper, Interface};

type ModuleEntryFn = unsafe extern "C" fn(*mut c_void) -> bool;
type ModuleExitFn = unsafe extern "C" fn() -> bool;
type GetPluginFactoryFn = unsafe extern "C" fn() -> *mut IPluginFactory;

// ---------------------------------------------------------------------------
// Host COM Implementations (IHostApplication, IParameterChanges, IParamValueQueue)
// ---------------------------------------------------------------------------

struct WaveHostApplication;

impl Class for WaveHostApplication {
    type Interfaces = (IHostApplication,);
}

impl IHostApplicationTrait for WaveHostApplication {
    unsafe fn getName(&self, name: *mut String128) -> tresult {
        if name.is_null() {
            return kResultFalse;
        }
        let s = "WaveController DSP Host";
        let buf = &mut *name;
        buf.fill(0);
        for (i, ch) in s.encode_utf16().take(127).enumerate() {
            buf[i] = ch;
        }
        kResultOk
    }

    unsafe fn createInstance(
        &self,
        _cid: *mut TUID,
        _iid: *mut TUID,
        obj: *mut *mut c_void,
    ) -> tresult {
        if !obj.is_null() {
            *obj = std::ptr::null_mut();
        }
        kResultFalse
    }
}

struct SingleParamQueue {
    id: Cell<ParamID>,
    value: Cell<ParamValue>,
}

impl Class for SingleParamQueue {
    type Interfaces = (IParamValueQueue,);
}

impl IParamValueQueueTrait for SingleParamQueue {
    unsafe fn getParameterId(&self) -> ParamID {
        self.id.get()
    }

    unsafe fn getPointCount(&self) -> int32 {
        1
    }

    unsafe fn getPoint(
        &self,
        index: int32,
        sample_offset: *mut int32,
        value: *mut ParamValue,
    ) -> tresult {
        if index != 0 {
            return kResultFalse;
        }
        if !sample_offset.is_null() {
            *sample_offset = 0;
        }
        if !value.is_null() {
            *value = self.value.get();
        }
        kResultOk
    }

    unsafe fn addPoint(
        &self,
        _sample_offset: int32,
        value: ParamValue,
        index: *mut int32,
    ) -> tresult {
        self.value.set(value);
        if !index.is_null() {
            *index = 0;
        }
        kResultOk
    }
}

struct HostParamChanges {
    /// Pre-allocated pool of parameter queues reused across blocks (0 RT allocs/frees).
    queues: RefCell<Vec<ComWrapper<SingleParamQueue>>>,
    active_count: Cell<usize>,
}

impl HostParamChanges {
    fn new(prealloc: usize) -> Self {
        let mut pool = Vec::with_capacity(prealloc);
        for _ in 0..prealloc {
            pool.push(ComWrapper::new(SingleParamQueue {
                id: Cell::new(0),
                value: Cell::new(0.0),
            }));
        }
        Self {
            queues: RefCell::new(pool),
            active_count: Cell::new(0),
        }
    }

    fn clear(&self) {
        self.active_count.set(0);
    }

    fn push(&self, id: ParamID, val: ParamValue) {
        let mut qs = self.queues.borrow_mut();
        let active = self.active_count.get();
        for q in &qs[..active] {
            if q.id.get() == id {
                q.value.set(val);
                return;
            }
        }
        if active < qs.len() {
            qs[active].id.set(id);
            qs[active].value.set(val);
        } else {
            qs.push(ComWrapper::new(SingleParamQueue {
                id: Cell::new(id),
                value: Cell::new(val),
            }));
        }
        self.active_count.set(active + 1);
    }
}

impl Class for HostParamChanges {
    type Interfaces = (IParameterChanges,);
}

impl IParameterChangesTrait for HostParamChanges {
    unsafe fn getParameterCount(&self) -> int32 {
        self.active_count.get() as int32
    }

    unsafe fn getParameterData(&self, index: int32) -> *mut IParamValueQueue {
        let active = self.active_count.get();
        if index < 0 || (index as usize) >= active {
            return std::ptr::null_mut();
        }
        let qs = self.queues.borrow();
        qs[index as usize]
            .as_com_ref::<IParamValueQueue>()
            .map(|r| r.as_ptr())
            .unwrap_or(std::ptr::null_mut())
    }

    unsafe fn addParameterData(&self, id: *const ParamID, index: *mut int32) -> *mut IParamValueQueue {
        if id.is_null() {
            return std::ptr::null_mut();
        }
        let pid = *id;
        let mut qs = self.queues.borrow_mut();
        let idx = self.active_count.get();
        if idx < qs.len() {
            qs[idx].id.set(pid);
            qs[idx].value.set(0.0);
        } else {
            qs.push(ComWrapper::new(SingleParamQueue {
                id: Cell::new(pid),
                value: Cell::new(0.0),
            }));
        }
        self.active_count.set(idx + 1);
        if !index.is_null() {
            *index = idx as int32;
        }
        qs[idx]
            .as_com_ref::<IParamValueQueue>()
            .map(|r| r.as_ptr())
            .unwrap_or(std::ptr::null_mut())
    }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

fn cstr_from_array(arr: &[c_char]) -> String {
    let bytes: Vec<u8> = arr
        .iter()
        .take_while(|&&c| c != 0)
        .map(|&c| c as u8)
        .collect();
    String::from_utf8_lossy(&bytes).into_owned()
}

fn utf16_to_string(arr: &[u16]) -> String {
    let units: Vec<u16> = arr.iter().copied().take_while(|&c| c != 0).collect();
    String::from_utf16_lossy(&units)
}

fn resolve_vst3_binary(path: &Path) -> Result<PathBuf, String> {
    if path.is_file() {
        return Ok(path.to_path_buf());
    }
    let arch_dirs = [
        path.join("Contents/x86_64-linux"),
        path.join("Contents/aarch64-linux"),
        path.to_path_buf(),
    ];
    for dir in &arch_dirs {
        if let Ok(rd) = fs::read_dir(dir) {
            for entry in rd.flatten() {
                let p = entry.path();
                if p.extension().and_then(|s| s.to_str()) == Some("so") {
                    return Ok(p);
                }
            }
        }
    }
    Err(format!("No Linux .so binary found inside VST3 bundle {}", path.display()))
}

#[derive(Clone)]
struct Vst3ParamMeta {
    id: ParamID,
    name: String,
    units: String,
    default_norm: f64,
    step_count: i32,
}

// ---------------------------------------------------------------------------
// Live VST3 Host Stage
// ---------------------------------------------------------------------------

pub struct Vst3Stage {
    // Field drop order matters: plugin COM pointers MUST be released BEFORE
    // `_host_app` / `ModuleExit()` / `lib` teardown.
    controller: Option<ComPtr<IEditController>>,
    separate_controller: bool,
    processor: Option<ComPtr<IAudioProcessor>>,
    component: Option<ComPtr<IComponent>>,
    factory: Option<ComPtr<IPluginFactory>>,
    _host_app: ComWrapper<WaveHostApplication>,
    param_changes: ComWrapper<HostParamChanges>,
    out_param_changes: ComWrapper<HostParamChanges>,
    plugin_name: String,
    vendor: String,
    in_channels: usize,
    out_channels: usize,
    params: Vec<Vst3ParamMeta>,
    process_context: ProcessContext,
    in_l: Vec<f32>,
    in_r: Vec<f32>,
    out_l: Vec<f32>,
    out_r: Vec<f32>,
    lib: Library,
}

unsafe impl Send for Vst3Stage {}

impl Vst3Stage {
    pub fn load(bundle_or_so: &Path, sample_rate: u32, intensity: f32) -> Result<Self, String> {
        let binary_path = resolve_vst3_binary(bundle_or_so)?;

        unsafe {
            let lib = Library::new(&binary_path)
                .map_err(|e| format!("Failed to load VST3 {}: {e}", binary_path.display()))?;

            if let Ok(entry) = lib.get::<ModuleEntryFn>(b"ModuleEntry\0") {
                let _ = entry(std::ptr::null_mut());
            }

            let host_app = ComWrapper::new(WaveHostApplication);
            let host_unk = host_app
                .as_com_ref::<IHostApplication>()
                .unwrap()
                .as_ptr() as *mut FUnknown;

            let get_factory: libloading::Symbol<GetPluginFactoryFn> = lib
                .get(b"GetPluginFactory\0")
                .map_err(|e| format!("VST3 missing GetPluginFactory: {e}"))?;
            let factory_raw = get_factory();
            let factory = ComPtr::from_raw(factory_raw)
                .ok_or_else(|| "GetPluginFactory returned null".to_string())?;

            let mut finfo: PFactoryInfo = std::mem::zeroed();
            let vendor = if factory.getFactoryInfo(&mut finfo) == kResultOk {
                cstr_from_array(&finfo.vendor)
            } else {
                "VST3".into()
            };

            let class_count = factory.countClasses();
            let mut audio_cid: Option<TUID> = None;
            let mut plugin_name = bundle_or_so
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("VST3 Plugin")
                .to_string();

            for i in 0..class_count {
                let mut cinfo: PClassInfo = std::mem::zeroed();
                if factory.getClassInfo(i, &mut cinfo) == kResultOk {
                    let cat = cstr_from_array(&cinfo.category);
                    if cat == "Audio Module Class" {
                        audio_cid = Some(cinfo.cid);
                        let cname = cstr_from_array(&cinfo.name);
                        if !cname.is_empty() {
                            plugin_name = cname;
                        }
                        break;
                    }
                }
            }

            let cid = audio_cid
                .ok_or_else(|| format!("No 'Audio Module Class' found in {}", binary_path.display()))?;

            let mut comp_raw: *mut c_void = std::ptr::null_mut();
            let cres = factory.createInstance(
                cid.as_ptr() as *const c_char,
                IComponent::IID.as_ptr() as *const c_char,
                &mut comp_raw,
            );
            if cres != kResultOk || comp_raw.is_null() {
                return Err(format!("VST3 createInstance(IComponent) failed for '{plugin_name}'"));
            }
            let component = ComPtr::<IComponent>::from_raw(comp_raw as *mut IComponent)
                .ok_or_else(|| "Null IComponent pointer".to_string())?;

            if component.initialize(host_unk) != kResultOk {
                return Err(format!("VST3 IComponent::initialize failed for '{plugin_name}'"));
            }

            let processor = component
                .cast::<IAudioProcessor>()
                .ok_or_else(|| format!("VST3 '{plugin_name}' does not implement IAudioProcessor"))?;

            // Determine audio bus counts & channel layouts
            let k_audio = MediaTypes_::kAudio as int32;
            let k_in = BusDirections_::kInput as int32;
            let k_out = BusDirections_::kOutput as int32;
            let n_in_buses = component.getBusCount(k_audio, k_in);
            let n_out_buses = component.getBusCount(k_audio, k_out);
            if n_in_buses < 1 || n_out_buses < 1 {
                return Err(format!("VST3 '{plugin_name}' has no stereo/mono audio effect buses"));
            }

            let mut in_bus_info: BusInfo = std::mem::zeroed();
            let mut out_bus_info: BusInfo = std::mem::zeroed();
            let _ = component.getBusInfo(k_audio, k_in, 0, &mut in_bus_info);
            let _ = component.getBusInfo(k_audio, k_out, 0, &mut out_bus_info);

            let in_channels = (in_bus_info.channelCount.clamp(1, 2)) as usize;
            let out_channels = (out_bus_info.channelCount.clamp(1, 2)) as usize;

            let mut in_arr = if in_channels == 1 { SpeakerArr::kMono } else { SpeakerArr::kStereo };
            let mut out_arr = if out_channels == 1 { SpeakerArr::kMono } else { SpeakerArr::kStereo };
            let _ = processor.setBusArrangements(&mut in_arr, 1, &mut out_arr, 1);
            let _ = component.activateBus(k_audio, k_in, 0, 1);
            let _ = component.activateBus(k_audio, k_out, 0, 1);

            let mut setup = ProcessSetup {
                processMode: ProcessModes_::kRealtime as int32,
                symbolicSampleSize: SymbolicSampleSizes_::kSample32 as int32,
                maxSamplesPerBlock: 4096,
                sampleRate: sample_rate as f64,
            };
            if processor.setupProcessing(&mut setup) != kResultOk {
                return Err(format!("VST3 setupProcessing failed for '{plugin_name}'"));
            }

            // Obtain IEditController (single-component or separate controller CID)
            let mut separate_controller = false;
            let controller = if let Some(ctrl) = component.cast::<IEditController>() {
                Some(ctrl)
            } else {
                let mut ctrl_cid: TUID = [0; 16];
                if component.getControllerClassId(&mut ctrl_cid) == kResultOk {
                    let mut ctrl_raw: *mut c_void = std::ptr::null_mut();
                    if factory.createInstance(
                        ctrl_cid.as_ptr() as *const c_char,
                        IEditController::IID.as_ptr() as *const c_char,
                        &mut ctrl_raw,
                    ) == kResultOk
                        && !ctrl_raw.is_null()
                    {
                        if let Some(ctrl) =
                            ComPtr::<IEditController>::from_raw(ctrl_raw as *mut IEditController)
                        {
                            let _ = ctrl.initialize(host_unk);
                            separate_controller = true;
                            Some(ctrl)
                        } else {
                            None
                        }
                    } else {
                        None
                    }
                } else {
                    None
                }
            };

            let mut params = Vec::new();
            if let Some(ref ctrl) = controller {
                let pcount = ctrl.getParameterCount();
                for i in 0..pcount {
                    let mut pinfo: ParameterInfo = std::mem::zeroed();
                    if ctrl.getParameterInfo(i, &mut pinfo) == kResultOk {
                        params.push(Vst3ParamMeta {
                            id: pinfo.id,
                            name: utf16_to_string(&pinfo.title),
                            units: utf16_to_string(&pinfo.units),
                            default_norm: pinfo.defaultNormalizedValue,
                            step_count: pinfo.stepCount,
                        });
                    }
                }
            }

            if component.setActive(1) != kResultOk {
                return Err(format!("VST3 setActive(true) failed for '{plugin_name}'"));
            }
            let _ = processor.setProcessing(1);

            let mut process_context: ProcessContext = std::mem::zeroed();
            process_context.sampleRate = sample_rate as f64;
            process_context.tempo = 120.0;

            let mut stage = Self {
                controller,
                separate_controller,
                processor: Some(processor),
                component: Some(component),
                factory: Some(factory),
                _host_app: host_app,
                param_changes: ComWrapper::new(HostParamChanges::new(16)),
                out_param_changes: ComWrapper::new(HostParamChanges::new(16)),
                plugin_name,
                vendor,
                in_channels,
                out_channels,
                params,
                process_context,
                in_l: vec![0.0; 4096],
                in_r: vec![0.0; 4096],
                out_l: vec![0.0; 4096],
                out_r: vec![0.0; 4096],
                lib,
            };
            stage.set_intensity(intensity);
            Ok(stage)
        }
    }

    pub fn probe(bundle_or_so: &Path) -> ProbeResult {
        match Self::load(bundle_or_so, 48_000, 50.0) {
            Ok(mut stage) => {
                // Run one silent block to ensure latency calculation is finalized
                let mut l = [0.0_f32; 64];
                let mut r = [0.0_f32; 64];
                stage.process(&mut l, &mut r);

                let parameters = stage
                    .params
                    .iter()
                    .map(|p| ParamInfo {
                        id: p.id.to_string(),
                        name: p.name.clone(),
                        min_value: 0.0,
                        max_value: 1.0,
                        default_value: p.default_norm as f32,
                        unit: p.units.clone(),
                        is_boolean: p.step_count == 1,
                    })
                    .collect();

                ProbeResult {
                    ok: true,
                    format: "VST3".into(),
                    name: stage.plugin_name.clone(),
                    vendor: stage.vendor.clone(),
                    version: "1.0.0".into(),
                    plugin_uri: String::new(),
                    inputs: stage.in_channels,
                    outputs: stage.out_channels,
                    latency_samples: stage.latency_samples(),
                    parameters,
                    error: None,
                }
            }
            Err(e) => ProbeResult {
                ok: false,
                format: "VST3".into(),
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

impl DspStage for Vst3Stage {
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

        let mut in_bus = AudioBusBuffers {
            numChannels: self.in_channels as int32,
            silenceFlags: 0,
            __field0: AudioBusBuffers__type0 {
                channelBuffers32: in_ptrs.as_mut_ptr(),
            },
        };
        let mut out_bus = AudioBusBuffers {
            numChannels: self.out_channels as int32,
            silenceFlags: 0,
            __field0: AudioBusBuffers__type0 {
                channelBuffers32: out_ptrs.as_mut_ptr(),
            },
        };

        self.out_param_changes.clear();
        let in_pc = self
            .param_changes
            .as_com_ref::<IParameterChanges>()
            .map(|r| r.as_ptr())
            .unwrap_or(std::ptr::null_mut());
        let out_pc = self
            .out_param_changes
            .as_com_ref::<IParameterChanges>()
            .map(|r| r.as_ptr())
            .unwrap_or(std::ptr::null_mut());

        let mut data = ProcessData {
            processMode: ProcessModes_::kRealtime as int32,
            symbolicSampleSize: SymbolicSampleSizes_::kSample32 as int32,
            numSamples: n as int32,
            numInputs: 1,
            numOutputs: 1,
            inputs: &mut in_bus,
            outputs: &mut out_bus,
            inputParameterChanges: in_pc,
            outputParameterChanges: out_pc,
            inputEvents: std::ptr::null_mut(),
            outputEvents: std::ptr::null_mut(),
            processContext: &mut self.process_context,
        };

        unsafe {
            if let Some(ref processor) = self.processor {
                let _ = processor.process(&mut data);
            }
        }
        self.param_changes.clear();
        self.process_context.projectTimeSamples += n as i64;

        left[..n].copy_from_slice(&self.out_l[..n]);
        if self.out_channels == 1 {
            right[..n].copy_from_slice(&self.out_l[..n]);
        } else {
            right[..n].copy_from_slice(&self.out_r[..n]);
        }
    }

    fn latency_samples(&self) -> usize {
        unsafe {
            self.processor
                .as_ref()
                .map(|p| p.getLatencySamples() as usize)
                .unwrap_or(0)
        }
    }

    fn set_intensity(&mut self, intensity: f32) {
        let i = (intensity.clamp(0.0, 100.0) / 100.0) as f64;
        let is_dragonfly = self.plugin_name.to_ascii_lowercase().contains("dragonfly");

        for p in &self.params {
            let nlow = p.name.to_ascii_lowercase();
            let target = if is_dragonfly {
                if nlow.contains("dry") {
                    Some((0.95 - i * 0.30).clamp(0.0, 1.0))
                } else if nlow.contains("early") {
                    Some((i * 0.25).clamp(0.0, 1.0))
                } else if nlow.contains("late") {
                    Some((0.05 + i * 0.40).clamp(0.0, 1.0))
                } else {
                    None
                }
            } else if ["wet", "mix", "amount", "depth", "vad", "threshold"]
                .iter()
                .any(|tok| nlow.contains(tok))
            {
                Some(i)
            } else {
                None
            };
            if let Some(norm) = target {
                self.param_changes.push(p.id, norm);
                if let Some(ref ctrl) = self.controller {
                    unsafe {
                        let _ = ctrl.setParamNormalized(p.id, norm);
                    }
                }
            }
        }
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let norm = (value as f64).clamp(0.0, 1.0);
        let parsed_id = param.parse::<ParamID>().ok();
        let needle = param.to_ascii_lowercase();
        for p in &self.params {
            if parsed_id == Some(p.id)
                || p.name.eq_ignore_ascii_case(param)
                || p.name.to_ascii_lowercase().contains(&needle)
            {
                self.param_changes.push(p.id, norm);
                if let Some(ref ctrl) = self.controller {
                    unsafe {
                        let _ = ctrl.setParamNormalized(p.id, norm);
                    }
                }
                return true;
            }
        }
        false
    }

    fn reset(&mut self) {
        unsafe {
            if let Some(ref processor) = self.processor {
                let _ = processor.setProcessing(0);
            }
            if let Some(ref component) = self.component {
                let _ = component.setActive(0);
                let _ = component.setActive(1);
            }
            if let Some(ref processor) = self.processor {
                let _ = processor.setProcessing(1);
            }
        }
    }
}

impl Drop for Vst3Stage {
    fn drop(&mut self) {
        unsafe {
            if let Some(ref processor) = self.processor {
                let _ = processor.setProcessing(0);
            }
            if let Some(ref component) = self.component {
                let _ = component.setActive(0);
            }
            if self.separate_controller {
                if let Some(ref ctrl) = self.controller {
                    let _ = ctrl.terminate();
                }
            }
            if let Some(ref component) = self.component {
                let _ = component.terminate();
            }
            // Release ALL plugin COM references BEFORE invoking ModuleExit() and unloading `.so`
            drop(self.controller.take());
            drop(self.processor.take());
            drop(self.component.take());
            drop(self.factory.take());
            if let Ok(exit_fn) = self.lib.get::<ModuleExitFn>(b"ModuleExit\0") {
                let _ = exit_fn();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_and_processes_installed_vst3_if_present() {
        let home = std::env::var("HOME").unwrap_or_default();
        for bundle in ["DragonflyRoomReverb.vst3", "rnnoise.vst3"] {
            let path = PathBuf::from(&home).join(".vst3").join(bundle);
            if !path.exists() {
                continue;
            }
            let probe = Vst3Stage::probe(&path);
            assert!(probe.ok, "VST3 probe failed for {bundle}: {:?}", probe.error);
            assert!(probe.inputs >= 1 && probe.outputs >= 1);

            let mut st = Vst3Stage::load(&path, 48_000, 60.0)
                .unwrap_or_else(|e| panic!("VST3 load failed for {bundle}: {e}"));
            let mut l = vec![0.05_f32; 256];
            let mut r = vec![0.05_f32; 256];
            st.process(&mut l, &mut r);
            assert!(l.iter().all(|x| x.is_finite()));
            assert!(r.iter().all(|x| x.is_finite()));
        }
    }
}
