mod builtin_dsp;
mod chain;
mod clap_host;
mod deepfilter;
mod ladspa_host;
mod lv2_host;
mod protocol;
mod pw_filter;
mod stage;
mod vst3_host;

use clap_host::ClapStage;
use ladspa_host::LadspaStage;
use lv2_host::Lv2Stage;
use std::path::Path;
use vst3_host::Vst3Stage;

fn print_usage() {
    eprintln!(
        "Usage:\n  wavecontroller-dsp-host --channel <id> [--name <node_name>] [--sample-rate 48000]\n  wavecontroller-dsp-host --probe <lv2|vst3|clap|ladspa> <path> [--uri <uri>] [--label <label>]"
    );
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 2 {
        print_usage();
        std::process::exit(2);
    }

    if args[1] == "--probe" {
        if args.len() < 4 {
            print_usage();
            std::process::exit(2);
        }
        let fmt = args[2].to_ascii_lowercase();
        let path = Path::new(&args[3]);
        let mut uri: Option<String> = None;
        let mut label: Option<String> = None;
        let mut i = 4;
        while i + 1 < args.len() {
            match args[i].as_str() {
                "--uri" => uri = Some(args[i + 1].clone()),
                "--label" => label = Some(args[i + 1].clone()),
                _ => {}
            }
            i += 2;
        }
        let res = match fmt.as_str() {
            "lv2" => Lv2Stage::probe(path, uri.as_deref()),
            "vst3" => Vst3Stage::probe(path),
            "clap" => ClapStage::probe(path, uri.as_deref()),
            "ladspa" => LadspaStage::probe(path, label.as_deref()),
            other => protocol::ProbeResult {
                ok: false,
                format: other.to_uppercase(),
                name: String::new(),
                vendor: String::new(),
                version: String::new(),
                plugin_uri: String::new(),
                inputs: 0,
                outputs: 0,
                latency_samples: 0,
                parameters: Vec::new(),
                error: Some(format!("Unsupported probe format: {other}")),
            },
        };
        println!("{}", serde_json::to_string(&res).unwrap());
        std::process::exit(if res.ok { 0 } else { 1 });
    }

    let mut channel_id = String::from("mic");
    let mut node_name: Option<String> = None;
    let mut sample_rate: u32 = 48_000;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--channel" if i + 1 < args.len() => {
                channel_id = args[i + 1].clone();
                i += 2;
            }
            "--name" if i + 1 < args.len() => {
                node_name = Some(args[i + 1].clone());
                i += 2;
            }
            "--sample-rate" if i + 1 < args.len() => {
                if let Ok(sr) = args[i + 1].parse::<u32>() {
                    sample_rate = sr;
                }
                i += 2;
            }
            "--help" | "-h" => {
                print_usage();
                return;
            }
            _ => i += 1,
        }
    }

    let resolved_name = node_name.unwrap_or_else(|| format!("WaveController_fx_{channel_id}"));
    if let Err(e) = pw_filter::run_pipewire_host(channel_id, resolved_name, sample_rate) {
        eprintln!("[wavecontroller-dsp-host] Fatal error: {e}");
        std::process::exit(1);
    }
}
