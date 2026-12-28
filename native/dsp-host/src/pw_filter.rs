//! Native PipeWire RT Filter Node (`pw_filter`) for WaveController DSP Host.
//!
//! Creates a zero-overhead planar `f32` PipeWire filter node:
//!   - Node name: `WaveController_fx_{channel_id}`
//!   - Input ports:  `WaveController_fx_{channel_id}:input_FL`, `:input_FR`
//!   - Output ports: `WaveController_fx_{channel_id}:output_FL`, `:output_FR`
//!
//! Runs audio processing directly inside PipeWire's RT callback (`PW_FILTER_FLAG_RT_PROCESS`),
//! never blocks on control-plane updates (`try_lock` falls back to clean dry passthrough during
//! microsecond stage swaps), and publishes exact aggregate latency via `SPA_PARAM_ProcessLatency`.

use crate::chain::DspChain;
use crate::protocol::{Request, Response, StdoutWriter};
use libspa::pod::serialize::PodSerializer;
use libspa::pod::{Object, Property, PropertyFlags, Value};
use libspa_sys as spa_sys;
use pipewire::main_loop::MainLoopRc;
use pipewire_sys as pw_sys;
use serde_json::json;
use std::ffi::{c_char, c_void, CStr, CString};
use std::io::{self, BufRead, Cursor};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

enum StdinMsg {
    Req(Request),
    Eof,
}

struct FilterRtData {
    port_in_l: *mut c_void,
    port_in_r: *mut c_void,
    port_out_l: *mut c_void,
    port_out_r: *mut c_void,
    chain: Arc<Mutex<DspChain>>,
    master_bypass: Arc<AtomicBool>,
    fault_pending: Arc<AtomicBool>,
    filter_error: Arc<AtomicBool>,
    last_reported_latency: Arc<AtomicUsize>,
    wake_tx: pipewire::channel::Sender<()>,
}

/// Builds an 8-byte-aligned `SPA_PARAM_ProcessLatency` POD reporting `latency_samples` to PipeWire.
fn build_process_latency_pod(latency_samples: usize) -> Vec<u64> {
    let obj = Value::Object(Object {
        type_: spa_sys::SPA_TYPE_OBJECT_ParamProcessLatency,
        id: spa_sys::SPA_PARAM_ProcessLatency,
        properties: vec![
            Property {
                key: spa_sys::SPA_PARAM_PROCESS_LATENCY_quantum,
                flags: PropertyFlags::empty(),
                value: Value::Float(0.0),
            },
            Property {
                key: spa_sys::SPA_PARAM_PROCESS_LATENCY_rate,
                flags: PropertyFlags::empty(),
                value: Value::Int(latency_samples as i32),
            },
            Property {
                key: spa_sys::SPA_PARAM_PROCESS_LATENCY_ns,
                flags: PropertyFlags::empty(),
                value: Value::Long(0),
            },
        ],
    });
    let mut buf = Cursor::new(Vec::<u8>::with_capacity(128));
    let _ = PodSerializer::serialize(&mut buf, &obj);
    let bytes = buf.into_inner();
    let words = bytes.len().div_ceil(8);
    let mut aligned = vec![0u64; words.max(1)];
    unsafe {
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), aligned.as_mut_ptr() as *mut u8, bytes.len());
    }
    aligned
}

unsafe fn make_pw_props(pairs: &[(&str, &str)]) -> *mut pw_sys::pw_properties {
    let props = pw_sys::pw_properties_new(std::ptr::null());
    for (k, v) in pairs {
        if let (Ok(ck), Ok(cv)) = (CString::new(*k), CString::new(*v)) {
            pw_sys::pw_properties_set(props, ck.as_ptr(), cv.as_ptr());
        }
    }
    props
}

unsafe extern "C" fn on_filter_process(data: *mut c_void, position: *mut spa_sys::spa_io_position) {
    if data.is_null() || position.is_null() {
        return;
    }
    let rt = &*(data as *const FilterRtData);
    let n_samples = (*position).clock.duration as u32;
    if n_samples == 0 {
        return;
    }
    let n = n_samples as usize;

    let out_l_ptr = pw_sys::pw_filter_get_dsp_buffer(rt.port_out_l, n_samples) as *mut f32;
    let out_r_ptr = pw_sys::pw_filter_get_dsp_buffer(rt.port_out_r, n_samples) as *mut f32;
    if out_l_ptr.is_null() || out_r_ptr.is_null() {
        return;
    }

    let in_l_ptr = pw_sys::pw_filter_get_dsp_buffer(rt.port_in_l, n_samples) as *const f32;
    let in_r_ptr = pw_sys::pw_filter_get_dsp_buffer(rt.port_in_r, n_samples) as *const f32;

    let out_l = std::slice::from_raw_parts_mut(out_l_ptr, n);
    let out_r = std::slice::from_raw_parts_mut(out_r_ptr, n);

    match (in_l_ptr.is_null(), in_r_ptr.is_null()) {
        (false, false) => {
            out_l.copy_from_slice(std::slice::from_raw_parts(in_l_ptr, n));
            out_r.copy_from_slice(std::slice::from_raw_parts(in_r_ptr, n));
        }
        (false, true) => {
            // Mono input connected to FL only -> mirror cleanly to stereo
            let src = std::slice::from_raw_parts(in_l_ptr, n);
            out_l.copy_from_slice(src);
            out_r.copy_from_slice(src);
        }
        (true, false) => {
            let src = std::slice::from_raw_parts(in_r_ptr, n);
            out_l.copy_from_slice(src);
            out_r.copy_from_slice(src);
        }
        (true, true) => {
            out_l.fill(0.0);
            out_r.fill(0.0);
            return;
        }
    }

    // Wire-speed zero-overhead bypass when master bypass is active
    if rt.master_bypass.load(Ordering::Relaxed) {
        return;
    }

    // Never block the PipeWire RT thread: if a chain swap is in progress, pass dry audio cleanly
    if let Ok(mut guard) = rt.chain.try_lock() {
        let new_fault = guard.process_block(out_l, out_r);
        let cur_lat = guard.total_latency_samples();
        let prev_lat = rt.last_reported_latency.load(Ordering::Relaxed);
        if (new_fault || cur_lat != prev_lat) && !rt.fault_pending.swap(true, Ordering::AcqRel) {
            let _ = rt.wake_tx.send(());
        }
    }
}

unsafe extern "C" fn on_filter_state_changed(
    data: *mut c_void,
    _old: pw_sys::pw_filter_state,
    state: pw_sys::pw_filter_state,
    error: *const c_char,
) {
    if state == pw_sys::pw_filter_state_PW_FILTER_STATE_ERROR {
        if !error.is_null() {
            let msg = CStr::from_ptr(error).to_string_lossy();
            eprintln!("[wavecontroller-dsp-host] PipeWire filter error: {msg}");
        } else {
            eprintln!("[wavecontroller-dsp-host] PipeWire filter entered ERROR state");
        }
        if !data.is_null() {
            let rt = &*(data as *const FilterRtData);
            if !rt.filter_error.swap(true, Ordering::AcqRel) {
                let _ = rt.wake_tx.send(());
            }
        }
    }
}

pub fn run_pipewire_host(channel_id: String, node_name: String, sample_rate: u32) -> Result<(), String> {
    pipewire::init();

    let writer = StdoutWriter::new();
    let mainloop = MainLoopRc::new(None).map_err(|e| format!("MainLoopRc::new: {e}"))?;

    let chain = Arc::new(Mutex::new(DspChain::new(
        channel_id.clone(),
        node_name.clone(),
        sample_rate,
    )));
    let master_bypass = Arc::new(AtomicBool::new(false));
    let fault_pending = Arc::new(AtomicBool::new(false));
    let filter_error = Arc::new(AtomicBool::new(false));
    let last_reported_latency = Arc::new(AtomicUsize::new(0));
    let (wake_tx, wake_rx) = pipewire::channel::channel::<()>();

    // Stdin JSONL reader thread (wakes PipeWire mainloop directly with zero idle polling)
    let inbox: Arc<Mutex<Vec<StdinMsg>>> = Arc::new(Mutex::new(Vec::new()));
    {
        let inbox_t = inbox.clone();
        let tx_t = wake_tx.clone();
        thread::spawn(move || {
            let stdin = io::stdin();
            for line in stdin.lock().lines() {
                match line {
                    Ok(raw) => {
                        let trimmed = raw.trim();
                        if trimmed.is_empty() {
                            continue;
                        }
                        if let Ok(req) = serde_json::from_str::<Request>(trimmed) {
                            inbox_t.lock().unwrap().push(StdinMsg::Req(req));
                            let _ = tx_t.send(());
                        }
                    }
                    Err(_) => break,
                }
            }
            inbox_t.lock().unwrap().push(StdinMsg::Eof);
            let _ = tx_t.send(());
        });
    }

    let mut rt_data = Box::new(FilterRtData {
        port_in_l: std::ptr::null_mut(),
        port_in_r: std::ptr::null_mut(),
        port_out_l: std::ptr::null_mut(),
        port_out_r: std::ptr::null_mut(),
        chain: chain.clone(),
        master_bypass: master_bypass.clone(),
        fault_pending: fault_pending.clone(),
        filter_error: filter_error.clone(),
        last_reported_latency: last_reported_latency.clone(),
        wake_tx: wake_tx.clone(),
    });

    let events = Box::new(pw_sys::pw_filter_events {
        version: pw_sys::PW_VERSION_FILTER_EVENTS,
        destroy: None,
        state_changed: Some(on_filter_state_changed),
        io_changed: None,
        param_changed: None,
        add_buffer: None,
        remove_buffer: None,
        process: Some(on_filter_process),
        drained: None,
        command: None,
    });

    let filter: *mut pw_sys::pw_filter = unsafe {
        let name_c = CString::new(node_name.as_str()).unwrap();
        let desc = format!("WaveController DSP [{channel_id}]");
        let props = make_pw_props(&[
            ("media.type", "Audio"),
            ("media.category", "Filter"),
            ("media.role", "DSP"),
            ("node.name", &node_name),
            ("node.description", &desc),
            ("node.autoconnect", "false"),
            ("audio.position", "[ FL FR ]"),
        ]);

        let raw_loop = mainloop.loop_().as_raw_ptr();
        let f = pw_sys::pw_filter_new_simple(
            raw_loop,
            name_c.as_ptr(),
            props,
            &*events as *const pw_sys::pw_filter_events,
            (&mut *rt_data) as *mut FilterRtData as *mut c_void,
        );
        if f.is_null() {
            return Err("pw_filter_new_simple returned null".into());
        }

        // Register planar stereo DSP input & output ports
        let p_in_l = make_pw_props(&[
            ("format.dsp", "32 bit float mono audio"),
            ("port.name", "input_FL"),
            ("audio.channel", "FL"),
        ]);
        let p_in_r = make_pw_props(&[
            ("format.dsp", "32 bit float mono audio"),
            ("port.name", "input_FR"),
            ("audio.channel", "FR"),
        ]);
        let p_out_l = make_pw_props(&[
            ("format.dsp", "32 bit float mono audio"),
            ("port.name", "output_FL"),
            ("audio.channel", "FL"),
        ]);
        let p_out_r = make_pw_props(&[
            ("format.dsp", "32 bit float mono audio"),
            ("port.name", "output_FR"),
            ("audio.channel", "FR"),
        ]);

        rt_data.port_in_l = pw_sys::pw_filter_add_port(
            f,
            spa_sys::SPA_DIRECTION_INPUT,
            pw_sys::pw_filter_port_flags_PW_FILTER_PORT_FLAG_MAP_BUFFERS,
            0,
            p_in_l,
            std::ptr::null_mut(),
            0,
        );
        rt_data.port_in_r = pw_sys::pw_filter_add_port(
            f,
            spa_sys::SPA_DIRECTION_INPUT,
            pw_sys::pw_filter_port_flags_PW_FILTER_PORT_FLAG_MAP_BUFFERS,
            0,
            p_in_r,
            std::ptr::null_mut(),
            0,
        );
        rt_data.port_out_l = pw_sys::pw_filter_add_port(
            f,
            spa_sys::SPA_DIRECTION_OUTPUT,
            pw_sys::pw_filter_port_flags_PW_FILTER_PORT_FLAG_MAP_BUFFERS,
            0,
            p_out_l,
            std::ptr::null_mut(),
            0,
        );
        rt_data.port_out_r = pw_sys::pw_filter_add_port(
            f,
            spa_sys::SPA_DIRECTION_OUTPUT,
            pw_sys::pw_filter_port_flags_PW_FILTER_PORT_FLAG_MAP_BUFFERS,
            0,
            p_out_r,
            std::ptr::null_mut(),
            0,
        );
        if rt_data.port_in_l.is_null()
            || rt_data.port_in_r.is_null()
            || rt_data.port_out_l.is_null()
            || rt_data.port_out_r.is_null()
        {
            pw_sys::pw_filter_destroy(f);
            return Err("pw_filter_add_port returned null".into());
        }

        let lat_pod = build_process_latency_pod(0);
        let mut params_arr = [lat_pod.as_ptr() as *const spa_sys::spa_pod];
        let rc = pw_sys::pw_filter_connect(
            f,
            pw_sys::pw_filter_flags_PW_FILTER_FLAG_RT_PROCESS,
            params_arr.as_mut_ptr(),
            1,
        );
        if rc < 0 {
            pw_sys::pw_filter_destroy(f);
            return Err(format!("pw_filter_connect failed with code {rc}"));
        }
        f
    };

    writer.send_event(
        "ready",
        json!({
            "channel_id": channel_id,
            "node_name": node_name,
            "sample_rate": sample_rate,
            "input_prefix": format!("{node_name}:input_"),
            "output_prefix": format!("{node_name}:output_"),
        }),
    );

    let update_pw_latency = {
        let last_lat = last_reported_latency.clone();
        move |samples: usize| {
            let prev = last_lat.swap(samples, Ordering::AcqRel);
            if prev != samples {
                let pod_bytes = build_process_latency_pod(samples);
                let mut params = [pod_bytes.as_ptr() as *const spa_sys::spa_pod];
                unsafe {
                    let _ = pw_sys::pw_filter_update_params(
                        filter,
                        std::ptr::null_mut(),
                        params.as_mut_ptr(),
                        1,
                    );
                }
            }
        }
    };

    let _attached = {
        let inbox_h = inbox.clone();
        let chain_h = chain.clone();
        let bypass_h = master_bypass.clone();
        let fault_h = fault_pending.clone();
        let filter_err_h = filter_error.clone();
        let writer_h = writer.clone();
        let ml_h = mainloop.clone();

        wake_rx.attach(mainloop.loop_(), move |()| {
            // 0. Exit cleanly if PipeWire dropped the filter into ERROR state
            if filter_err_h.load(Ordering::Acquire) {
                writer_h.send_event("filter_error", json!({ "fatal": true }));
                ml_h.quit();
                return;
            }

            // 1. Flush any RT fault / latency changes first
            if fault_h.swap(false, Ordering::AcqRel) {
                let (faults, status, total_lat) = {
                    let mut c = chain_h.lock().unwrap();
                    let f = c.take_new_faults();
                    let lat = c.total_latency_samples();
                    let st = c.status(true);
                    (f, st, lat)
                };
                update_pw_latency(total_lat);
                for ft in faults {
                    writer_h.send_event("stage_fault", json!({ "stage": ft }));
                }
                if let Ok(v) = serde_json::to_value(&status) {
                    writer_h.send_event("status", v);
                }
            }

            // 2. Process all queued JSONL control commands
            let msgs: Vec<StdinMsg> = {
                let mut g = inbox_h.lock().unwrap();
                std::mem::take(&mut *g)
            };
            for msg in msgs {
                match msg {
                    StdinMsg::Eof => {
                        ml_h.quit();
                        return;
                    }
                    StdinMsg::Req(req) => {
                        let ok_resp = |val: serde_json::Value| {
                            writer_h.send_response(&Response {
                                id: req.id,
                                ok: true,
                                result: Some(val),
                                error: None,
                            });
                        };
                        let err_resp = |msg: String| {
                            writer_h.send_response(&Response {
                                id: req.id,
                                ok: false,
                                result: None,
                                error: Some(msg),
                            });
                        };

                        match req.cmd.as_str() {
                            "shutdown" => {
                                ok_resp(json!({ "shutdown": true }));
                                ml_h.quit();
                                return;
                            }
                            "ping" => {
                                ok_resp(json!({ "pong": true }));
                            }
                            "get_status" => {
                                let status = chain_h.lock().unwrap().status(true);
                                ok_resp(serde_json::to_value(&status).unwrap_or_default());
                            }
                            "set_bypass" => {
                                let bp = req.bypassed.unwrap_or(false);
                                bypass_h.store(bp, Ordering::Release);
                                let (status, total_lat) = {
                                    let mut c = chain_h.lock().unwrap();
                                    c.master_bypass = bp;
                                    if !bp {
                                        c.reset_all();
                                    }
                                    (c.status(true), c.total_latency_samples())
                                };
                                update_pw_latency(total_lat);
                                ok_resp(serde_json::to_value(&status).unwrap_or_default());
                            }
                            "configure_chain" => {
                                let specs = req.stages.unwrap_or_default();
                                // Build new stages and drop replaced stages OUTSIDE the RT lock so
                                // loading/unloading plugins or DF3 NEVER blocks audio processing!
                                let sr = chain_h.lock().unwrap().sample_rate;
                                let new_stages = DspChain::build_stages(&specs, sr);
                                let (old_stages, status, total_lat, faults) = {
                                    let mut c = chain_h.lock().unwrap();
                                    let old = std::mem::replace(&mut c.stages, new_stages);
                                    let faults = c.take_new_faults();
                                    let lat = c.total_latency_samples();
                                    let st = c.status(true);
                                    (old, st, lat, faults)
                                };
                                drop(old_stages);
                                update_pw_latency(total_lat);
                                for ft in faults {
                                    writer_h.send_event("stage_fault", json!({ "stage": ft }));
                                }
                                ok_resp(serde_json::to_value(&status).unwrap_or_default());
                            }
                            "set_stage_enabled" => {
                                let Some(sid) = req.stage_id.as_deref() else {
                                    err_resp("set_stage_enabled requires stage_id".into());
                                    continue;
                                };
                                let en = req.enabled.unwrap_or(true);
                                let (found, status, total_lat) = {
                                    let mut c = chain_h.lock().unwrap();
                                    let ok = c.set_stage_enabled(sid, en);
                                    (ok, c.status(true), c.total_latency_samples())
                                };
                                update_pw_latency(total_lat);
                                if found {
                                    ok_resp(serde_json::to_value(&status).unwrap_or_default());
                                } else {
                                    err_resp(format!("Stage not found: {sid}"));
                                }
                            }
                            "set_stage_intensity" => {
                                let Some(sid) = req.stage_id.as_deref() else {
                                    err_resp("set_stage_intensity requires stage_id".into());
                                    continue;
                                };
                                let val = req.intensity.unwrap_or(50.0);
                                let found = chain_h.lock().unwrap().set_stage_intensity(sid, val);
                                if found {
                                    ok_resp(json!({ "updated": true, "stage_id": sid, "intensity": val }));
                                } else {
                                    err_resp(format!("Stage not found: {sid}"));
                                }
                            }
                            "set_stage_param" => {
                                let (Some(sid), Some(param), Some(val)) =
                                    (req.stage_id.as_deref(), req.param.as_deref(), req.value)
                                else {
                                    err_resp("set_stage_param requires stage_id, param, and value".into());
                                    continue;
                                };
                                let updated = chain_h.lock().unwrap().set_stage_param(sid, param, val);
                                ok_resp(json!({ "updated": updated, "stage_id": sid, "param": param, "value": val }));
                            }
                            other => {
                                err_resp(format!("Unknown command: {other}"));
                            }
                        }
                    }
                }
            }
        })
    };

    mainloop.run();

    unsafe {
        pw_sys::pw_filter_disconnect(filter);
        pw_sys::pw_filter_destroy(filter);
    }
    drop(events);
    drop(rt_data);
    Ok(())
}
