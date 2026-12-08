//! Native DeepFilterNet 3 real-time AI noise suppression stage (`deep-filter-rt`).
//!
//! Runs the embedded 48 kHz DeepFilterNet 3 neural network completely in pure Rust
//! with fixed pre-allocated FIFOs to adapt arbitrary PipeWire quanta (64..1024)
//! to DF3's 480-sample (10 ms) hop size, and reports exact algorithmic + framing
//! latency in samples.

use crate::stage::DspStage;
use deep_filter_rt::tract::{DfParams, DfTract, RuntimeParams};
use ndarray::Array2;

pub struct DeepFilterNet3Stage {
    df: DfTract,
    hop: usize,
    sample_rate: u32,
    atten_lim_db: f32,
    // Fixed-capacity circular FIFOs (zero heap allocations during RT audio processing)
    in_buf: Vec<f32>,
    in_len: usize,
    out_buf: Vec<f32>,
    out_read: usize,
    out_write: usize,
    out_count: usize,
    // Pre-allocated scratch arrays for DfTract::process
    noisy_frame: Array2<f32>,
    enh_frame: Array2<f32>,
}

fn intensity_to_atten_db(intensity: f32) -> f32 {
    let i = intensity.clamp(0.0, 100.0);
    if i <= 50.0 {
        // 0% -> 6 dB (subtle), 50% -> 35 dB (clean studio vocal preservation)
        6.0 + (35.0 - 6.0) * (i / 50.0)
    } else {
        // 50% -> 35 dB, 100% -> 100 dB (maximum aggressive suppression)
        35.0 + (100.0 - 35.0) * ((i - 50.0) / 50.0)
    }
}

impl DeepFilterNet3Stage {
    pub fn new(sample_rate: u32, intensity: f32) -> Result<Self, String> {
        let atten_lim_db = intensity_to_atten_db(intensity);
        let rp = RuntimeParams::default_with_ch(1)
            .with_atten_lim(atten_lim_db)
            .with_post_filter(0.02);
        let df = DfTract::new(DfParams::default(), &rp)
            .map_err(|e| format!("DeepFilterNet3 init failed: {e}"))?;
        let hop = df.hop_size.max(480);
        let ring_cap = (hop * 8).max(4096);

        // Pre-seed one hop of silence into out_buf so any non-multiple quantum
        // (e.g. 128, 256, 512, 1024) drains smoothly with constant deterministic latency
        let out_buf = vec![0.0_f32; ring_cap];

        Ok(Self {
            df,
            hop,
            sample_rate,
            atten_lim_db,
            in_buf: vec![0.0_f32; hop],
            in_len: 0,
            out_buf,
            out_read: 0,
            out_write: hop,
            out_count: hop,
            noisy_frame: Array2::<f32>::zeros((1, hop)),
            enh_frame: Array2::<f32>::zeros((1, hop)),
        })
    }

    fn push_out(&mut self, sample: f32) {
        let cap = self.out_buf.len();
        self.out_buf[self.out_write] = sample;
        self.out_write = (self.out_write + 1) % cap;
        if self.out_count < cap {
            self.out_count += 1;
        } else {
            self.out_read = (self.out_read + 1) % cap;
        }
    }

    fn pop_out(&mut self) -> f32 {
        if self.out_count == 0 {
            return 0.0;
        }
        let cap = self.out_buf.len();
        let v = self.out_buf[self.out_read];
        self.out_read = (self.out_read + 1) % cap;
        self.out_count -= 1;
        v
    }
}

impl DspStage for DeepFilterNet3Stage {
    fn process(&mut self, left: &mut [f32], right: &mut [f32]) {
        // DeepFilterNet 3 is trained strictly at 48 kHz; bypass cleanly on exotic rates
        if self.sample_rate != 48_000 {
            return;
        }

        let n = left.len().min(right.len());
        for i in 0..n {
            // Microphone voice is mono-correlated; summing L+R preserves full dynamic range
            // while running 1 neural inference stream instead of 2 (50% CPU savings)
            let mono_in = 0.5 * (left[i] + right[i]);
            self.in_buf[self.in_len] = mono_in;
            self.in_len += 1;

            if self.in_len == self.hop {
                if let Some(slice) = self.noisy_frame.as_slice_mut() {
                    slice.copy_from_slice(&self.in_buf[..self.hop]);
                }
                let ok = self
                    .df
                    .process(self.noisy_frame.view(), self.enh_frame.view_mut())
                    .is_ok();
                if ok {
                    for idx in 0..self.hop {
                        let s = self.enh_frame[[0, idx]];
                        self.push_out(s);
                    }
                } else {
                    for idx in 0..self.hop {
                        let s = self.in_buf[idx];
                        self.push_out(s);
                    }
                }
                self.in_len = 0;
            }

            let y = self.pop_out();
            left[i] = y;
            right[i] = y;
        }
    }

    fn latency_samples(&self) -> usize {
        if self.sample_rate != 48_000 {
            return 0;
        }
        // Algorithmic STFT/lookahead delay + 1 hop framing FIFO
        self.df.delay() + self.hop
    }

    fn set_intensity(&mut self, intensity: f32) {
        self.atten_lim_db = intensity_to_atten_db(intensity);
        self.df.set_atten_lim(self.atten_lim_db);
    }

    fn set_param(&mut self, param: &str, value: f32) -> bool {
        let p = param.to_ascii_lowercase();
        if p.contains("atten") || p.contains("limit") {
            self.atten_lim_db = value.clamp(0.0, 100.0);
            self.df.set_atten_lim(self.atten_lim_db);
            true
        } else if p.contains("post_filter") || p.contains("beta") {
            self.df.set_pf_beta(value.clamp(0.0, 0.05));
            true
        } else {
            false
        }
    }

    fn reset(&mut self) {
        self.in_buf.fill(0.0);
        self.in_len = 0;
        self.out_buf.fill(0.0);
        self.out_read = 0;
        self.out_write = self.hop;
        self.out_count = self.hop;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deepfilternet3_initializes_processes_arbitrary_quanta_and_reports_latency() {
        let mut stage = DeepFilterNet3Stage::new(48_000, 50.0).expect("DF3 init");
        assert!(stage.latency_samples() >= 960, "expected algorithmic + framing latency");
        // Process 4 blocks of 512 samples (non-multiple of 480 hop)
        for _ in 0..4 {
            let mut l = vec![0.01_f32; 512];
            let mut r = vec![0.01_f32; 512];
            stage.process(&mut l, &mut r);
            assert!(l.iter().all(|x| x.is_finite()));
            assert!(r.iter().all(|x| x.is_finite()));
        }
        stage.set_intensity(80.0);
    }
}
