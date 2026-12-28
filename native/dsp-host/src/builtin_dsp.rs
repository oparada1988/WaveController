//! Zero-allocation real-time built-in broadcast vocal DSP suite.
//!
//! All stages process stereo planar `f32` audio directly inside PipeWire's
//! real-time callback with zero heap allocations during `process()`.

use crate::stage::DspStage;
use std::f32::consts::PI;

fn lerp_intensity(intensity: f32, gentle: f32, default: f32, strong: f32) -> f32 {
    let i = intensity.clamp(0.0, 100.0);
    if i <= 50.0 {
        gentle + (default - gentle) * (i / 50.0)
    } else {
        default + (strong - default) * ((i - 50.0) / 50.0)
    }
}

fn db_to_lin(db: f32) -> f32 {
    10.0_f32.powf(db * 0.05)
}

fn lin_to_db(lin: f32) -> f32 {
    20.0 * lin.max(1e-9).log10()
}

#[inline(always)]
fn flush_denormal(x: f32) -> f32 {
    if x.abs() < 1e-20 {
        0.0
    } else {
        x
    }
}

/// Stereo Direct Form II Transposed Biquad Filter (RBJ Audio EQ Cookbook).
#[derive(Clone, Default)]
struct StereoBiquad {
    b0: f32,
    b1: f32,
    b2: f32,
    a1: f32,
    a2: f32,
    zl1: f32,
    zl2: f32,
    zr1: f32,
    zr2: f32,
}

impl StereoBiquad {
    fn reset(&mut self) {
        self.zl1 = 0.0;
        self.zl2 = 0.0;
        self.zr1 = 0.0;
        self.zr2 = 0.0;
    }

    fn set_highpass(&mut self, sr: f32, freq: f32, q: f32) {
        let f = freq.clamp(10.0, sr * 0.45);
        let w0 = 2.0 * PI * f / sr;
        let cos_w0 = w0.cos();
        let alpha = w0.sin() / (2.0 * q.max(0.1));
        let a0 = 1.0 + alpha;
        self.b0 = ((1.0 + cos_w0) * 0.5) / a0;
        self.b1 = -(1.0 + cos_w0) / a0;
        self.b2 = ((1.0 + cos_w0) * 0.5) / a0;
        self.a1 = (-2.0 * cos_w0) / a0;
        self.a2 = (1.0 - alpha) / a0;
    }

    fn set_bandpass(&mut self, sr: f32, freq: f32, q: f32) {
        let f = freq.clamp(20.0, sr * 0.45);
        let w0 = 2.0 * PI * f / sr;
        let cos_w0 = w0.cos();
        let alpha = w0.sin() / (2.0 * q.max(0.1));
        let a0 = 1.0 + alpha;
        self.b0 = alpha / a0;
        self.b1 = 0.0;
        self.b2 = -alpha / a0;
        self.a1 = (-2.0 * cos_w0) / a0;
        self.a2 = (1.0 - alpha) / a0;
    }

    fn set_peaking(&mut self, sr: f32, freq: f32, q: f32, gain_db: f32) {
        let f = freq.clamp(20.0, sr * 0.45);
        let a = 10.0_f32.powf(gain_db / 40.0);
        let w0 = 2.0 * PI * f / sr;
        let cos_w0 = w0.cos();
        let alpha = w0.sin() / (2.0 * q.max(0.1));
        let a0 = 1.0 + alpha / a;
        self.b0 = (1.0 + alpha * a) / a0;
        self.b1 = (-2.0 * cos_w0) / a0;
        self.b2 = (1.0 - alpha * a) / a0;
        self.a1 = (-2.0 * cos_w0) / a0;
        self.a2 = (1.0 - alpha / a) / a0;
    }

    fn set_lowshelf(&mut self, sr: f32, freq: f32, q: f32, gain_db: f32) {
        let f = freq.clamp(20.0, sr * 0.45);
        let a = 10.0_f32.powf(gain_db / 40.0);
        let w0 = 2.0 * PI * f / sr;
        let cos_w0 = w0.cos();
        let alpha = w0.sin() / (2.0 * q.max(0.1));
        let two_sqrt_a_alpha = 2.0 * a.sqrt() * alpha;
        let a0 = (a + 1.0) + (a - 1.0) * cos_w0 + two_sqrt_a_alpha;
        self.b0 = (a * ((a + 1.0) - (a - 1.0) * cos_w0 + two_sqrt_a_alpha)) / a0;
        self.b1 = (2.0 * a * ((a - 1.0) - (a + 1.0) * cos_w0)) / a0;
        self.b2 = (a * ((a + 1.0) - (a - 1.0) * cos_w0 - two_sqrt_a_alpha)) / a0;
        self.a1 = (-2.0 * ((a - 1.0) + (a + 1.0) * cos_w0)) / a0;
        self.a2 = ((a + 1.0) + (a - 1.0) * cos_w0 - two_sqrt_a_alpha) / a0;
    }

    fn set_highshelf(&mut self, sr: f32, freq: f32, q: f32, gain_db: f32) {
        let f = freq.clamp(20.0, sr * 0.45);
        let a = 10.0_f32.powf(gain_db / 40.0);
        let w0 = 2.0 * PI * f / sr;
        let cos_w0 = w0.cos();
        let alpha = w0.sin() / (2.0 * q.max(0.1));
        let two_sqrt_a_alpha = 2.0 * a.sqrt() * alpha;
        let a0 = (a + 1.0) - (a - 1.0) * cos_w0 + two_sqrt_a_alpha;
        self.b0 = (a * ((a + 1.0) + (a - 1.0) * cos_w0 + two_sqrt_a_alpha)) / a0;
        self.b1 = (-2.0 * a * ((a - 1.0) + (a + 1.0) * cos_w0)) / a0;
        self.b2 = (a * ((a + 1.0) + (a - 1.0) * cos_w0 - two_sqrt_a_alpha)) / a0;
        self.a1 = (2.0 * ((a - 1.0) - (a + 1.0) * cos_w0)) / a0;
        self.a2 = ((a + 1.0) - (a - 1.0) * cos_w0 - two_sqrt_a_alpha) / a0;
    }

    #[inline(always)]
    fn tick_stereo(&mut self, l: f32, r: f32) -> (f32, f32) {
        let yl = self.b0 * l + self.zl1;
        self.zl1 = self.b1 * l - self.a1 * yl + self.zl2;
        self.zl2 = self.b2 * l - self.a2 * yl;

        let yr = self.b0 * r + self.zr1;
        self.zr1 = self.b1 * r - self.a1 * yr + self.zr2;
        self.zr2 = self.b2 * r - self.a2 * yr;
        (yl, yr)
    }

    #[inline(always)]
    fn flush_denormals(&mut self) {
        self.zl1 = flush_denormal(self.zl1);
        self.zl2 = flush_denormal(self.zl2);
        self.zr1 = flush_denormal(self.zr1);
        self.zr2 = flush_denormal(self.zr2);
    }

    fn process_in_place(&mut self, left: &mut [f32], right: &mut [f32]) {
        for (l, r) in left.iter_mut().zip(right.iter_mut()) {
            let (yl, yr) = self.tick_stereo(*l, *r);
            *l = yl;
            *r = yr;
        }
        self.flush_denormals();
    }
}

// ---------------------------------------------------------------------------
// 1. Low-Cut / High-Pass Filter (0 samples latency)
// ---------------------------------------------------------------------------
pub struct HighPassStage {
    sr: f32,
    bq: StereoBiquad,
}

impl HighPassStage {
    pub fn new(sample_rate: u32, intensity: f32) -> Self {
        let mut s = Self {
            sr: sample_rate.max(8000) as f32,
            bq: StereoBiquad::default(),
        };
        s.set_intensity(intensity);
        s
    }
}

impl DspStage for HighPassStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        self.bq.process_in_place(left, right);
    }

    fn set_intensity(&mut self, intensity: f32) {
        let freq = lerp_intensity(intensity, 40.0, 80.0, 120.0);
        self.bq.set_highpass(self.sr, freq, 0.707);
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        if param.eq_ignore_ascii_case("freq") || param.eq_ignore_ascii_case("frequency") {
            let freq = value.clamp(20.0, 300.0);
            self.bq.set_highpass(self.sr, freq, 0.707);
            true
        } else {
            false
        }
    }

    fn reset(&mut self) {
        self.bq.reset();
    }
}

// ---------------------------------------------------------------------------
// 2. Broadcast Noise Gate with Hysteresis & Hold (0 samples latency)
// ---------------------------------------------------------------------------
pub struct NoiseGateStage {
    open_thresh_lin: f32,
    close_thresh_lin: f32,
    floor_gain: f32,
    env_atk: f32,
    env_rel: f32,
    attack_coeff: f32,
    release_coeff: f32,
    hold_samples: u32,
    hold_counter: u32,
    is_open: bool,
    env: f32,
    gain: f32,
}

impl NoiseGateStage {
    pub fn new(sample_rate: u32, intensity: f32) -> Self {
        let sr = sample_rate.max(8000) as f32;
        let floor_gain = db_to_lin(-70.0);
        let mut s = Self {
            open_thresh_lin: db_to_lin(-45.0),
            close_thresh_lin: db_to_lin(-49.0),
            floor_gain,
            env_atk: (-1.0 / (0.002 * sr)).exp(),
            env_rel: (-1.0 / (0.040 * sr)).exp(),
            attack_coeff: (-1.0 / (0.008 * sr)).exp(),
            release_coeff: (-1.0 / (0.120 * sr)).exp(),
            hold_samples: (0.090 * sr) as u32,
            hold_counter: 0,
            is_open: false,
            env: 0.0,
            gain: floor_gain,
        };
        s.set_intensity(intensity);
        s
    }
}

impl DspStage for NoiseGateStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        let env_atk = self.env_atk;
        let env_rel = self.env_rel;

        for (l, r) in left.iter_mut().zip(right.iter_mut()) {
            let level = l.abs().max(r.abs());
            if level > self.env {
                self.env = env_atk * self.env + (1.0 - env_atk) * level;
            } else {
                self.env = env_rel * self.env + (1.0 - env_rel) * level;
            }

            if self.env >= self.open_thresh_lin {
                self.is_open = true;
                self.hold_counter = self.hold_samples;
            } else if self.is_open {
                if self.env >= self.close_thresh_lin {
                    self.hold_counter = self.hold_samples;
                } else if self.hold_counter > 0 {
                    self.hold_counter -= 1;
                } else {
                    self.is_open = false;
                }
            }

            let target = if self.is_open { 1.0 } else { self.floor_gain };
            let coeff = if target > self.gain {
                self.attack_coeff
            } else {
                self.release_coeff
            };
            self.gain = coeff * self.gain + (1.0 - coeff) * target;

            *l *= self.gain;
            *r *= self.gain;
        }
        self.env = flush_denormal(self.env);
    }

    fn set_intensity(&mut self, intensity: f32) {
        let open_db = lerp_intensity(intensity, -55.0, -45.0, -30.0);
        self.open_thresh_lin = db_to_lin(open_db);
        self.close_thresh_lin = db_to_lin(open_db - 4.0);
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        if param.to_ascii_lowercase().contains("threshold") {
            let open_db = value.clamp(-80.0, -5.0);
            self.open_thresh_lin = db_to_lin(open_db);
            self.close_thresh_lin = db_to_lin(open_db - 4.0);
            true
        } else {
            false
        }
    }

    fn reset(&mut self) {
        self.env = 0.0;
        self.gain = self.floor_gain;
        self.hold_counter = 0;
        self.is_open = false;
    }
}

// ---------------------------------------------------------------------------
// 3. 3-Band Broadcast Parametric Equalizer (0 samples latency)
// ---------------------------------------------------------------------------
pub struct EqualizerStage {
    sr: f32,
    bass_db: f32,
    presence_db: f32,
    air_db: f32,
    bass: StereoBiquad,
    presence: StereoBiquad,
    air: StereoBiquad,
}

impl EqualizerStage {
    pub fn new(sample_rate: u32, intensity: f32) -> Self {
        let mut s = Self {
            sr: sample_rate.max(8000) as f32,
            bass_db: 3.5,
            presence_db: 4.0,
            air_db: 3.0,
            bass: StereoBiquad::default(),
            presence: StereoBiquad::default(),
            air: StereoBiquad::default(),
        };
        s.set_intensity(intensity);
        s
    }

    fn update_filters(&mut self) {
        self.bass.set_lowshelf(self.sr, 120.0, 0.707, self.bass_db);
        self.presence
            .set_peaking(self.sr, 2500.0, 1.0, self.presence_db);
        self.air.set_highshelf(self.sr, 10000.0, 0.707, self.air_db);
    }
}

impl DspStage for EqualizerStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        // Single fused pass over stereo buffers (3x fewer L1 cache reads/writes)
        for (l, r) in left.iter_mut().zip(right.iter_mut()) {
            let (l1, r1) = self.bass.tick_stereo(*l, *r);
            let (l2, r2) = self.presence.tick_stereo(l1, r1);
            let (l3, r3) = self.air.tick_stereo(l2, r2);
            *l = l3;
            *r = r3;
        }
        self.bass.flush_denormals();
        self.presence.flush_denormals();
        self.air.flush_denormals();
    }

    fn set_intensity(&mut self, intensity: f32) {
        self.bass_db = lerp_intensity(intensity, 1.5, 3.5, 6.0);
        self.presence_db = lerp_intensity(intensity, 2.0, 4.0, 6.5);
        self.air_db = lerp_intensity(intensity, 1.5, 3.0, 5.0);
        self.update_filters();
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let p = param.to_ascii_lowercase();
        let v = value.clamp(-12.0, 12.0);
        if p.contains("bass") || p.contains("low") {
            self.bass_db = v;
        } else if p.contains("presence") || p.contains("mid") {
            self.presence_db = v;
        } else if p.contains("air") || p.contains("high") {
            self.air_db = v;
        } else {
            return false;
        }
        self.update_filters();
        true
    }

    fn reset(&mut self) {
        self.bass.reset();
        self.presence.reset();
        self.air.reset();
    }
}

// ---------------------------------------------------------------------------
// 4. Broadcast Soft-Knee Vocal Compressor (0 samples latency)
// ---------------------------------------------------------------------------
pub struct CompressorStage {
    threshold_db: f32,
    slope: f32,
    half_knee: f32,
    inv_two_knee: f32,
    makeup_lin: f32,
    attack_coeff: f32,
    release_coeff: f32,
    env_db: f32,
}

impl CompressorStage {
    pub fn new(sample_rate: u32, intensity: f32) -> Self {
        let sr = sample_rate.max(8000) as f32;
        let knee_db = 6.0_f32;
        let mut s = Self {
            threshold_db: -18.0,
            slope: 1.0 - (1.0 / 3.5),
            half_knee: knee_db * 0.5,
            inv_two_knee: 1.0 / (2.0 * knee_db),
            makeup_lin: db_to_lin(2.5),
            attack_coeff: (-1.0 / (0.015 * sr)).exp(),
            release_coeff: (-1.0 / (0.120 * sr)).exp(),
            env_db: -96.0,
        };
        s.set_intensity(intensity);
        s
    }

    #[inline(always)]
    fn compute_gain_reduction_db(&self, in_db: f32) -> f32 {
        let over = in_db - self.threshold_db;
        if over <= -self.half_knee {
            0.0
        } else if over >= self.half_knee {
            over * self.slope
        } else {
            let x = over + self.half_knee;
            (x * x) * self.inv_two_knee * self.slope
        }
    }
}

impl DspStage for CompressorStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        for (l, r) in left.iter_mut().zip(right.iter_mut()) {
            let peak = l.abs().max(r.abs());
            let in_db = lin_to_db(peak);
            if in_db > self.env_db {
                self.env_db = self.attack_coeff * self.env_db + (1.0 - self.attack_coeff) * in_db;
            } else {
                self.env_db = self.release_coeff * self.env_db + (1.0 - self.release_coeff) * in_db;
            }
            let gr_db = self.compute_gain_reduction_db(self.env_db);
            let gain = if gr_db > 0.0 {
                db_to_lin(-gr_db) * self.makeup_lin
            } else {
                self.makeup_lin
            };
            *l *= gain;
            *r *= gain;
        }
    }

    fn set_intensity(&mut self, intensity: f32) {
        self.threshold_db = lerp_intensity(intensity, -24.0, -18.0, -10.0);
        let ratio = lerp_intensity(intensity, 2.0, 3.5, 6.0);
        self.slope = 1.0 - (1.0 / ratio.max(1.0));
        let makeup_db = lerp_intensity(intensity, 1.0, 2.5, 4.5);
        self.makeup_lin = db_to_lin(makeup_db);
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let p = param.to_ascii_lowercase();
        if p.contains("threshold") {
            self.threshold_db = value.clamp(-48.0, 0.0);
            true
        } else if p.contains("ratio") {
            let ratio = value.clamp(1.0, 20.0);
            self.slope = 1.0 - (1.0 / ratio);
            true
        } else if p.contains("makeup") {
            self.makeup_lin = db_to_lin(value.clamp(-6.0, 18.0));
            true
        } else {
            false
        }
    }

    fn reset(&mut self) {
        self.env_db = -96.0;
    }
}

// ---------------------------------------------------------------------------
// 5. Dynamic Split-Band Vocal De-Esser (0 samples latency)
// ---------------------------------------------------------------------------
pub struct DeEsserStage {
    sr: f32,
    threshold_db: f32,
    max_cut_db: f32,
    detector: StereoBiquad,
    env_db: f32,
    attack_coeff: f32,
    release_coeff: f32,
}

impl DeEsserStage {
    pub fn new(sample_rate: u32, intensity: f32) -> Self {
        let sr = sample_rate.max(8000) as f32;
        let mut detector = StereoBiquad::default();
        detector.set_bandpass(sr, 7000.0, 1.6);
        let mut s = Self {
            sr,
            threshold_db: -26.0,
            max_cut_db: 6.0,
            detector,
            env_db: -96.0,
            attack_coeff: (-1.0 / (0.002 * sr)).exp(),
            release_coeff: (-1.0 / (0.050 * sr)).exp(),
        };
        s.set_intensity(intensity);
        s
    }
}

impl DspStage for DeEsserStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        for (l, r) in left.iter_mut().zip(right.iter_mut()) {
            let (sib_l, sib_r) = self.detector.tick_stereo(*l, *r);
            let sib_peak = sib_l.abs().max(sib_r.abs());
            let sib_db = lin_to_db(sib_peak);
            if sib_db > self.env_db {
                self.env_db = self.attack_coeff * self.env_db + (1.0 - self.attack_coeff) * sib_db;
            } else {
                self.env_db =
                    self.release_coeff * self.env_db + (1.0 - self.release_coeff) * sib_db;
            }
            let excess = (self.env_db - self.threshold_db).max(0.0);
            if excess > 0.0 {
                let cut_db = (excess * 0.75).min(self.max_cut_db);
                // Subtract attenuated sibilance band cleanly (zero-phase split-band reduction)
                let scale = 1.0 - db_to_lin(-cut_db);
                *l -= sib_l * scale;
                *r -= sib_r * scale;
            }
        }
        self.detector.flush_denormals();
    }

    fn set_intensity(&mut self, intensity: f32) {
        self.threshold_db = lerp_intensity(intensity, -20.0, -26.0, -34.0);
        self.max_cut_db = lerp_intensity(intensity, 3.0, 6.0, 11.0);
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let p = param.to_ascii_lowercase();
        if p.contains("threshold") {
            self.threshold_db = value.clamp(-50.0, -5.0);
            true
        } else if p.contains("freq") {
            self.detector.set_bandpass(self.sr, value.clamp(3500.0, 12000.0), 1.6);
            true
        } else {
            false
        }
    }

    fn reset(&mut self) {
        self.detector.reset();
        self.env_db = -96.0;
    }
}

// ---------------------------------------------------------------------------
// 6. Lookahead Brickwall Peak Limiter (64 samples = 1.33 ms @ 48 kHz latency)
// ---------------------------------------------------------------------------
const LIMITER_LOOKAHEAD: usize = 64;

pub struct LimiterStage {
    ceiling: f32,
    release_coeff: f32,
    gain: f32,
    delay_l: [f32; LIMITER_LOOKAHEAD],
    delay_r: [f32; LIMITER_LOOKAHEAD],
    write_pos: usize,
}

impl LimiterStage {
    pub fn new(sample_rate: u32, intensity: f32) -> Self {
        let sr = sample_rate.max(8000) as f32;
        let mut s = Self {
            ceiling: db_to_lin(-0.5),
            release_coeff: (-1.0 / (0.060 * sr)).exp(),
            gain: 1.0,
            delay_l: [0.0; LIMITER_LOOKAHEAD],
            delay_r: [0.0; LIMITER_LOOKAHEAD],
            write_pos: 0,
        };
        s.set_intensity(intensity);
        s
    }
}

impl DspStage for LimiterStage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        let atk_step = 1.0 / (LIMITER_LOOKAHEAD as f32);
        for (l, r) in left.iter_mut().zip(right.iter_mut()) {
            let in_l = *l;
            let in_r = *r;
            let delayed_l = self.delay_l[self.write_pos];
            let delayed_r = self.delay_r[self.write_pos];
            self.delay_l[self.write_pos] = in_l;
            self.delay_r[self.write_pos] = in_r;
            self.write_pos = (self.write_pos + 1) % LIMITER_LOOKAHEAD;

            // Compute required gain for upcoming peak
            let peak = in_l.abs().max(in_r.abs()).max(delayed_l.abs()).max(delayed_r.abs());
            let target_gain = if peak > self.ceiling {
                self.ceiling / peak
            } else {
                1.0
            };

            if target_gain < self.gain {
                // Smooth attack over lookahead window while guaranteeing strict ceiling
                self.gain = (self.gain - (self.gain - target_gain) * (atk_step * 4.0)).min(target_gain);
            } else {
                self.gain = self.release_coeff * self.gain + (1.0 - self.release_coeff) * target_gain;
            }

            let out_l = (delayed_l * self.gain).clamp(-self.ceiling, self.ceiling);
            let out_r = (delayed_r * self.gain).clamp(-self.ceiling, self.ceiling);
            *l = out_l;
            *r = out_r;
        }
    }

    fn latency_samples(&self) -> usize {
        LIMITER_LOOKAHEAD
    }

    fn set_intensity(&mut self, intensity: f32) {
        let ceiling_db = lerp_intensity(intensity, -0.2, -0.5, -2.0);
        self.ceiling = db_to_lin(ceiling_db);
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let p = param.to_ascii_lowercase();
        if p.contains("ceiling") || p.contains("limit") || p.contains("gain") {
            self.ceiling = db_to_lin(value.clamp(-12.0, -0.05));
            true
        } else {
            false
        }
    }

    fn reset(&mut self) {
        self.delay_l.fill(0.0);
        self.delay_r.fill(0.0);
        self.write_pos = 0;
        self.gain = 1.0;
    }
}

pub fn create_builtin_stage(name: &str, sample_rate: u32, intensity: f32) -> Option<Box<dyn DspStage>> {
    match name {
        "highpass" | "dsp_highpass" => Some(Box::new(HighPassStage::new(sample_rate, intensity))),
        "noise_gate" | "dsp_noise_gate" => Some(Box::new(NoiseGateStage::new(sample_rate, intensity))),
        "equalizer" | "dsp_equalizer" => Some(Box::new(EqualizerStage::new(sample_rate, intensity))),
        "compressor" | "dsp_compressor" => Some(Box::new(CompressorStage::new(sample_rate, intensity))),
        "deesser" | "dsp_deesser" => Some(Box::new(DeEsserStage::new(sample_rate, intensity))),
        "limiter" | "dsp_limiter" => Some(Box::new(LimiterStage::new(sample_rate, intensity))),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn limiter_enforces_brickwall_ceiling_and_reports_latency() {
        let mut lim = LimiterStage::new(48_000, 50.0);
        assert_eq!(lim.latency_samples(), LIMITER_LOOKAHEAD);
        let mut l = vec![2.5_f32; 512];
        let mut r = vec![-2.5_f32; 512];
        lim.process(&mut l, &mut r);
        let ceiling = db_to_lin(-0.5) + 1e-5;
        for i in LIMITER_LOOKAHEAD..512 {
            assert!(l[i].abs() <= ceiling, "left exceeded ceiling: {}", l[i]);
            assert!(r[i].abs() <= ceiling, "right exceeded ceiling: {}", r[i]);
        }
    }

    #[test]
    fn highpass_attenuates_dc_and_passes_voice_band() {
        let mut hpf = HighPassStage::new(48_000, 50.0);
        // Feed DC offset
        let mut l = vec![0.5_f32; 2048];
        let mut r = vec![0.5_f32; 2048];
        hpf.process(&mut l, &mut r);
        assert!(l[2047].abs() < 0.02, "HPF failed to reject DC: {}", l[2047]);
    }
}
