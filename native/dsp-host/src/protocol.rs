use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::io::{self, Write};
use std::sync::{Arc, Mutex};

/// Specification for a single DSP stage in a channel's insert rack.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct StageSpec {
    /// Unique identifier within the channel chain (e.g. "dsp_highpass", "lv2.dragonfly...", "vst3.rnnoise").
    pub id: String,
    /// Human-readable name for telemetry & fault reporting.
    #[serde(default)]
    pub name: String,
    /// Stage backend kind: "builtin", "deepfilter", "rnnoise", "lv2", "vst3", "clap", "ladspa".
    pub kind: String,
    /// Sub-kind for built-in stages ("highpass", "noise_gate", "equalizer", "compressor", "deesser", "limiter").
    #[serde(default)]
    pub builtin: Option<String>,
    /// Filesystem path to plugin bundle or `.so` / `.clap` binary.
    #[serde(default)]
    pub path: Option<String>,
    /// Resolved binary `.so` path (if known by scanner).
    #[serde(default)]
    pub binary_path: Option<String>,
    /// LV2 plugin URI or LADSPA plugin label.
    #[serde(default)]
    pub plugin_uri: Option<String>,
    /// LADSPA descriptor label (e.g. "noise_suppressor_mono").
    #[serde(default)]
    pub label: Option<String>,
    /// Whether this stage is active (false = soft-bypassed without destroying state).
    #[serde(default = "default_true")]
    pub enabled: bool,
    /// Normalized WaveController intensity slider (0..100, default 50).
    #[serde(default = "default_intensity")]
    pub intensity: f32,
    /// Explicit per-parameter overrides (symbol/id -> float value).
    #[serde(default)]
    pub params: HashMap<String, f32>,
}

fn default_true() -> bool {
    true
}

fn default_intensity() -> f32 {
    50.0
}

/// Incoming JSONL command on stdin.
#[derive(Debug, Deserialize)]
pub struct Request {
    #[serde(default)]
    pub id: u64,
    pub cmd: String,
    #[serde(default)]
    pub stages: Option<Vec<StageSpec>>,
    #[serde(default)]
    pub stage_id: Option<String>,
    #[serde(default)]
    pub enabled: Option<bool>,
    #[serde(default)]
    pub bypassed: Option<bool>,
    #[serde(default)]
    pub intensity: Option<f32>,
    #[serde(default)]
    pub param: Option<String>,
    #[serde(default)]
    pub value: Option<f32>,
}

/// Outgoing JSONL RPC response.
#[derive(Debug, Serialize)]
pub struct Response {
    pub id: u64,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Live telemetry snapshot for a single stage in the insert chain.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StageTelemetry {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub enabled: bool,
    pub bypassed: bool,
    pub faulted: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fault_reason: Option<String>,
    pub latency_samples: usize,
    pub latency_ms: f64,
    pub avg_cpu_us: f64,
}

/// Full DSP chain status snapshot.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChainStatus {
    pub channel_id: String,
    pub node_name: String,
    pub running: bool,
    pub master_bypass: bool,
    pub sample_rate: u32,
    pub total_latency_samples: usize,
    pub total_latency_ms: f64,
    pub stages: Vec<StageTelemetry>,
}

/// Parameter metadata returned by `--probe`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ParamInfo {
    pub id: String,
    pub name: String,
    pub min_value: f32,
    pub max_value: f32,
    pub default_value: f32,
    pub unit: String,
    pub is_boolean: bool,
}

/// Plugin metadata returned by `--probe`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProbeResult {
    pub ok: bool,
    pub format: String,
    pub name: String,
    pub vendor: String,
    pub version: String,
    pub plugin_uri: String,
    pub inputs: usize,
    pub outputs: usize,
    pub latency_samples: usize,
    pub parameters: Vec<ParamInfo>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Clone)]
pub struct StdoutWriter {
    lock: Arc<Mutex<()>>,
}

impl StdoutWriter {
    pub fn new() -> Self {
        Self {
            lock: Arc::new(Mutex::new(())),
        }
    }

    pub fn send_response(&self, resp: &Response) {
        if let Ok(line) = serde_json::to_string(resp) {
            let _g = self.lock.lock().unwrap();
            let mut out = io::stdout().lock();
            let _ = writeln!(out, "{line}");
            let _ = out.flush();
        }
    }

    pub fn send_event(&self, event: &str, mut payload: serde_json::Value) {
        if let Some(obj) = payload.as_object_mut() {
            obj.insert("event".into(), serde_json::Value::String(event.to_string()));
        }
        if let Ok(line) = serde_json::to_string(&payload) {
            let _g = self.lock.lock().unwrap();
            let mut out = io::stdout().lock();
            let _ = writeln!(out, "{line}");
            let _ = out.flush();
        }
    }
}
