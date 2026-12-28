use crate::protocol::StageTelemetry;
use std::borrow::Cow;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::time::Instant;

/// Common interface implemented by all DSP backends (Built-in, DeepFilterNet 3,
/// LV2, VST3, CLAP, and LADSPA).
pub trait DspStage: Send {
    /// Process planar stereo audio buffers in-place (equal length `n_samples`).
    fn process(&mut self, left: &mut [f32], right: &mut [f32]);

    /// Algorithmic latency introduced by this stage in samples at the active sample rate.
    fn latency_samples(&self) -> usize {
        0
    }

    /// Adjusts WaveController's 0..=100 intensity macro smoothly without restarting.
    fn set_intensity(&mut self, _intensity: f32) {}

    /// Sets a named or ID-indexed plugin parameter live.
    fn set_param(&mut self, _param: &str, _value: f32) -> bool {
        false
    }

    /// Resets internal filter/delay state (e.g., on bypass transition or discontinuity).
    fn reset(&mut self) {}
}

const MAX_SAFE_SAMPLE: f32 = 16.0; // +24 dBFS runaway explosion guard
const MAX_CONSECUTIVE_FAULTS: u32 = 3;

/// Wraps any `DspStage` with panic catching, NaN/Inf/runaway explosion protection,
/// automatic fault bypass, and per-stage latency/CPU telemetry.
pub struct IsolatedStage {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub enabled: bool,
    pub faulted: bool,
    pub fault_reason: Option<Cow<'static, str>>,
    pub newly_faulted: bool,
    consecutive_bad_blocks: u32,
    avg_cpu_us: f64,
    dry_l: Vec<f32>,
    dry_r: Vec<f32>,
    inner: Box<dyn DspStage>,
}

impl IsolatedStage {
    pub fn new(
        id: String,
        name: String,
        kind: String,
        enabled: bool,
        inner: Box<dyn DspStage>,
    ) -> Self {
        Self {
            id,
            name,
            kind,
            enabled,
            faulted: false,
            fault_reason: None,
            newly_faulted: false,
            consecutive_bad_blocks: 0,
            avg_cpu_us: 0.0,
            dry_l: Vec::with_capacity(4096),
            dry_r: Vec::with_capacity(4096),
            inner,
        }
    }

    /// Creates a pre-faulted placeholder stage (e.g. when a plugin failed to load)
    /// so the rest of the chain runs cleanly with transparent bypass and accurate telemetry.
    pub fn load_failed(id: String, name: String, kind: String, reason: String) -> Self {
        struct PassthroughStage;
        impl DspStage for PassthroughStage {
            fn process(&mut self, _l: &mut [f32], _r: &mut [f32]) {}
        }
        Self {
            id,
            name,
            kind,
            enabled: false,
            faulted: true,
            fault_reason: Some(Cow::Owned(reason)),
            newly_faulted: true,
            consecutive_bad_blocks: MAX_CONSECUTIVE_FAULTS,
            avg_cpu_us: 0.0,
            dry_l: Vec::new(),
            dry_r: Vec::new(),
            inner: Box::new(PassthroughStage),
        }
    }

    pub fn is_active(&self) -> bool {
        self.enabled && !self.faulted
    }

    pub fn latency_samples(&self) -> usize {
        if self.is_active() {
            self.inner.latency_samples()
        } else {
            0
        }
    }

    pub fn set_enabled(&mut self, enabled: bool) {
        if self.enabled != enabled {
            self.enabled = enabled;
            if enabled && !self.faulted {
                self.inner.reset();
            }
        }
    }

    pub fn set_intensity(&mut self, intensity: f32) {
        if !self.faulted {
            let clamped = intensity.clamp(0.0, 100.0);
            let _ = catch_unwind(AssertUnwindSafe(|| {
                self.inner.set_intensity(clamped);
            }));
        }
    }

    pub fn set_param(&mut self, param: &str, value: f32) -> bool {
        if self.faulted || !value.is_finite() {
            return false;
        }
        catch_unwind(AssertUnwindSafe(|| self.inner.set_param(param, value))).unwrap_or(false)
    }

    pub fn reset(&mut self) {
        if !self.faulted {
            let _ = catch_unwind(AssertUnwindSafe(|| self.inner.reset()));
        }
    }

    /// Runs the wrapped stage with full crash/NaN/Inf isolation.
    /// If the stage panics or produces non-finite/exploding audio, the dry audio for
    /// this block is immediately restored so the user hears clean bypass with zero blast.
    pub fn process_isolated(&mut self, left: &mut [f32], right: &mut [f32]) {
        if !self.is_active() || left.is_empty() {
            return;
        }
        let n = left.len().min(right.len());

        // Snapshot dry audio into pre-allocated scratch buffers (0 allocs once warmed)
        self.dry_l.clear();
        self.dry_r.clear();
        self.dry_l.extend_from_slice(&left[..n]);
        self.dry_r.extend_from_slice(&right[..n]);

        let t0 = Instant::now();
        let res = catch_unwind(AssertUnwindSafe(|| {
            self.inner.process(&mut left[..n], &mut right[..n]);
        }));
        let elapsed_us = t0.elapsed().as_secs_f64() * 1_000_000.0;
        self.avg_cpu_us = if self.avg_cpu_us == 0.0 {
            elapsed_us
        } else {
            self.avg_cpu_us * 0.9 + elapsed_us * 0.1
        };

        if res.is_err() {
            left[..n].copy_from_slice(&self.dry_l[..n]);
            right[..n].copy_from_slice(&self.dry_r[..n]);
            self.trip_fault(Cow::Borrowed("Plugin panicked during audio processing"));
            return;
        }

        let mut bad_output = false;
        for i in 0..n {
            let l = left[i];
            let r = right[i];
            if !l.is_finite() || !r.is_finite() || l.abs() > MAX_SAFE_SAMPLE || r.abs() > MAX_SAFE_SAMPLE {
                bad_output = true;
                break;
            }
        }

        if bad_output {
            // Immediately restore clean dry signal so no NaN/Inf or speaker-damaging spike escapes
            left[..n].copy_from_slice(&self.dry_l[..n]);
            right[..n].copy_from_slice(&self.dry_r[..n]);
            self.consecutive_bad_blocks += 1;
            if self.consecutive_bad_blocks >= MAX_CONSECUTIVE_FAULTS {
                self.trip_fault(Cow::Borrowed(
                    "Plugin emitted non-finite or runaway audio samples",
                ));
            }
        } else {
            self.consecutive_bad_blocks = 0;
        }
    }

    fn trip_fault(&mut self, reason: Cow<'static, str>) {
        self.faulted = true;
        self.fault_reason = Some(reason);
        self.newly_faulted = true;
    }

    pub fn telemetry(&self, sample_rate: u32) -> StageTelemetry {
        let lat = self.latency_samples();
        let sr = sample_rate.max(1) as f64;
        StageTelemetry {
            id: self.id.clone(),
            name: self.name.clone(),
            kind: self.kind.clone(),
            enabled: self.enabled,
            bypassed: !self.enabled || self.faulted,
            faulted: self.faulted,
            fault_reason: self.fault_reason.as_deref().map(str::to_string),
            latency_samples: lat,
            latency_ms: ((lat as f64) * 1000.0 / sr * 100.0).round() / 100.0,
            avg_cpu_us: (self.avg_cpu_us * 10.0).round() / 10.0,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct NanEmitter;
    impl DspStage for NanEmitter {
        fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
            left[0] = f32::NAN;
            right[0] = f32::INFINITY;
        }
    }

    struct PanicStage;
    impl DspStage for PanicStage {
        fn process(&mut self, _left: &mut [f32], _right: &mut [f32]) {
            panic!("simulated third-party crash");
        }
    }

    #[test]
    fn nan_stage_restores_dry_and_auto_bypasses() {
        let mut st = IsolatedStage::new(
            "bad".into(),
            "Bad Plugin".into(),
            "vst3".into(),
            true,
            Box::new(NanEmitter),
        );
        for _ in 0..3 {
            let mut l = [0.25_f32; 64];
            let mut r = [-0.25_f32; 64];
            st.process_isolated(&mut l, &mut r);
            assert_eq!(l[0], 0.25);
            assert_eq!(r[0], -0.25);
        }
        assert!(st.faulted);
        assert!(st.fault_reason.is_some());
        assert_eq!(st.latency_samples(), 0);
    }

    #[test]
    fn panicking_stage_is_caught_and_bypassed_cleanly() {
        let mut st = IsolatedStage::new(
            "panic".into(),
            "Panic Plugin".into(),
            "clap".into(),
            true,
            Box::new(PanicStage),
        );
        let mut l = [0.5_f32; 32];
        let mut r = [0.5_f32; 32];
        st.process_isolated(&mut l, &mut r);
        assert!(st.faulted);
        assert_eq!(l[0], 0.5);
        assert_eq!(r[0], 0.5);
    }
}
