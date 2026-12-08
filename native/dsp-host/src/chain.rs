//! Channel DSP Insert Chain Manager.
//!
//! Instantiates built-in, DeepFilterNet 3, LV2, VST3, CLAP, and LADSPA stages
//! inside `IsolatedStage` wrappers, applies live glitch-free parameter updates,
//! tracks aggregate latency, and emits structured fault/status telemetry.

use crate::builtin_dsp::create_builtin_stage;
use crate::clap_host::ClapStage;
use crate::deepfilter::DeepFilterNet3Stage;
use crate::ladspa_host::LadspaStage;
use crate::lv2_host::Lv2Stage;
use crate::protocol::{ChainStatus, StageSpec, StageTelemetry};
use crate::stage::{DspStage, IsolatedStage};
use crate::vst3_host::Vst3Stage;
use std::path::Path;

pub struct DspChain {
    pub channel_id: String,
    pub node_name: String,
    pub sample_rate: u32,
    pub master_bypass: bool,
    pub stages: Vec<IsolatedStage>,
}

impl DspChain {
    pub fn new(channel_id: String, node_name: String, sample_rate: u32) -> Self {
        Self {
            channel_id,
            node_name,
            sample_rate: sample_rate.max(8000),
            master_bypass: false,
            stages: Vec::new(),
        }
    }

    pub fn build_stages(specs: &[StageSpec], sample_rate: u32) -> Vec<IsolatedStage> {
        let mut out = Vec::with_capacity(specs.len());
        for spec in specs {
            let display_name = if spec.name.is_empty() {
                spec.id.clone()
            } else {
                spec.name.clone()
            };
            let built: Result<Box<dyn DspStage>, String> = match spec.kind.to_ascii_lowercase().as_str() {
                "builtin" => {
                    let key = spec.builtin.as_deref().unwrap_or(&spec.id);
                    create_builtin_stage(key, sample_rate, spec.intensity)
                        .ok_or_else(|| format!("Unknown built-in DSP stage: {key}"))
                }
                "deepfilter" | "deepfilternet3" | "df3" => {
                    DeepFilterNet3Stage::new(sample_rate, spec.intensity)
                        .map(|s| Box::new(s) as Box<dyn DspStage>)
                }
                "rnnoise" | "ladspa" => {
                    let p = spec
                        .binary_path
                        .as_deref()
                        .or(spec.path.as_deref())
                        .ok_or_else(|| "LADSPA stage missing binary path".to_string());
                    p.and_then(|path_str| {
                        LadspaStage::load(
                            Path::new(path_str),
                            spec.label.as_deref(),
                            sample_rate,
                            spec.intensity,
                        )
                        .map(|s| Box::new(s) as Box<dyn DspStage>)
                    })
                }
                "lv2" => {
                    let p = spec
                        .path
                        .as_deref()
                        .ok_or_else(|| "LV2 stage missing bundle path".to_string());
                    p.and_then(|path_str| {
                        Lv2Stage::load(
                            Path::new(path_str),
                            spec.plugin_uri.as_deref(),
                            sample_rate,
                            spec.intensity,
                        )
                        .map(|s| Box::new(s) as Box<dyn DspStage>)
                    })
                }
                "vst3" => {
                    let p = spec
                        .path
                        .as_deref()
                        .or(spec.binary_path.as_deref())
                        .ok_or_else(|| "VST3 stage missing bundle path".to_string());
                    p.and_then(|path_str| {
                        Vst3Stage::load(Path::new(path_str), sample_rate, spec.intensity)
                            .map(|s| Box::new(s) as Box<dyn DspStage>)
                    })
                }
                "clap" => {
                    let p = spec
                        .binary_path
                        .as_deref()
                        .or(spec.path.as_deref())
                        .ok_or_else(|| "CLAP stage missing plugin path".to_string());
                    p.and_then(|path_str| {
                        ClapStage::load(
                            Path::new(path_str),
                            spec.plugin_uri.as_deref(),
                            sample_rate,
                            spec.intensity,
                        )
                        .map(|s| Box::new(s) as Box<dyn DspStage>)
                    })
                }
                other => Err(format!("Unsupported DSP stage kind: {other}")),
            };

            let mut iso = match built {
                Ok(mut stage) => {
                    for (k, &v) in &spec.params {
                        let _ = stage.set_param(k, v);
                    }
                    IsolatedStage::new(
                        spec.id.clone(),
                        display_name,
                        spec.kind.clone(),
                        spec.enabled,
                        stage,
                    )
                }
                Err(reason) => {
                    eprintln!(
                        "[wavecontroller-dsp-host] Stage '{}' failed to load (auto-bypassed): {}",
                        spec.id, reason
                    );
                    IsolatedStage::load_failed(
                        spec.id.clone(),
                        display_name,
                        spec.kind.clone(),
                        reason,
                    )
                }
            };
            if !spec.enabled {
                iso.set_enabled(false);
            }
            out.push(iso);
        }
        out
    }

    /// Processes a stereo audio block through all active isolated stages.
    /// Returns `true` if any stage tripped a new fault during this block.
    pub fn process_block(&mut self, left: &mut [f32], right: &mut [f32]) -> bool {
        if self.master_bypass {
            return false;
        }
        let mut any_new_fault = false;
        for st in &mut self.stages {
            st.process_isolated(left, right);
            if st.newly_faulted {
                any_new_fault = true;
            }
        }
        any_new_fault
    }

    pub fn take_new_faults(&mut self) -> Vec<StageTelemetry> {
        let mut out = Vec::new();
        for st in &mut self.stages {
            if st.newly_faulted {
                st.newly_faulted = false;
                out.push(st.telemetry(self.sample_rate));
            }
        }
        out
    }

    pub fn total_latency_samples(&self) -> usize {
        if self.master_bypass {
            return 0;
        }
        self.stages.iter().map(|s| s.latency_samples()).sum()
    }

    pub fn set_stage_enabled(&mut self, stage_id: &str, enabled: bool) -> bool {
        if let Some(st) = self.stages.iter_mut().find(|s| s.id == stage_id) {
            st.set_enabled(enabled);
            true
        } else {
            false
        }
    }

    pub fn set_stage_intensity(&mut self, stage_id: &str, intensity: f32) -> bool {
        if let Some(st) = self.stages.iter_mut().find(|s| s.id == stage_id) {
            st.set_intensity(intensity);
            true
        } else {
            false
        }
    }

    pub fn set_stage_param(&mut self, stage_id: &str, param: &str, value: f32) -> bool {
        if let Some(st) = self.stages.iter_mut().find(|s| s.id == stage_id) {
            st.set_param(param, value)
        } else {
            false
        }
    }

    pub fn reset_all(&mut self) {
        for st in &mut self.stages {
            st.reset();
        }
    }

    pub fn status(&self, running: bool) -> ChainStatus {
        let total_lat = self.total_latency_samples();
        let sr = self.sample_rate.max(1) as f64;
        ChainStatus {
            channel_id: self.channel_id.clone(),
            node_name: self.node_name.clone(),
            running,
            master_bypass: self.master_bypass,
            sample_rate: self.sample_rate,
            total_latency_samples: total_lat,
            total_latency_ms: ((total_lat as f64) * 1000.0 / sr * 100.0).round() / 100.0,
            stages: self
                .stages
                .iter()
                .map(|s| s.telemetry(self.sample_rate))
                .collect(),
        }
    }
}
