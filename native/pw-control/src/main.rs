mod pod;
mod protocol;
mod registry;

use pipewire::client::{Client, ClientChangeMask};
use pipewire::context::ContextRc;
use pipewire::core::CoreRc;
use pipewire::device::{Device, DeviceChangeMask};
use pipewire::link::{Link, LinkChangeMask, LinkState};
use pipewire::main_loop::MainLoopRc;
use pipewire::metadata::Metadata;
use pipewire::node::{Node, NodeChangeMask, NodeState};
use pipewire::port::{Port, PortChangeMask};
use pipewire::properties::properties;
use pipewire::proxy::{ProxyListener, ProxyT};
use pipewire::registry::RegistryRc;
use pipewire::spa::param::{ParamInfoFlags, ParamType};
use pipewire::spa::utils::dict::DictRef;
use pipewire::spa::utils::Direction;
use pipewire::types::ObjectType;
use protocol::{Request, Response, StdoutWriter};
use registry::{
    is_wavecontroller_internal_node, ClientRec, DeviceRec, GraphState, LinkRec, MetadataEntry,
    MetadataRec, NodeRec, PortRec,
};
use serde_json::{json, Value};
use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap};
use std::io::{self, BufRead};
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

enum StdinMsg {
    Req(Request),
    Eof,
}

#[allow(dead_code)] // Owns PipeWire proxy & listener RAII guards for live registry lifetime
enum BoundObject {
    Node(Node, pipewire::node::NodeListener),
    Port(Port, pipewire::port::PortListener),
    Link(Link, pipewire::link::LinkListener),
    Client(Client, pipewire::client::ClientListener),
    Device(Rc<Device>, pipewire::device::DeviceListener),
    Metadata(Metadata, pipewire::metadata::MetadataListener),
}

struct PendingSync {
    req_id: u64,
    kind: SyncReplyKind,
}

enum SyncReplyKind {
    Static(Value),
    Dump,
}

fn dict_to_map(dict: &DictRef) -> BTreeMap<String, String> {
    let mut m = BTreeMap::new();
    for (k, v) in dict.iter() {
        m.insert(k.to_string(), v.to_string());
    }
    m
}

fn node_state_str(st: NodeState<'_>) -> &'static str {
    match st {
        NodeState::Error(_) => "error",
        NodeState::Creating => "creating",
        NodeState::Suspended => "suspended",
        NodeState::Idle => "idle",
        NodeState::Running => "running",
    }
}

fn link_state_str(st: LinkState<'_>) -> &'static str {
    match st {
        LinkState::Error(_) => "error",
        LinkState::Unlinked => "unlinked",
        LinkState::Init => "init",
        LinkState::Negotiating => "negotiating",
        LinkState::Allocating => "allocating",
        LinkState::Paused => "paused",
        LinkState::Active => "active",
    }
}

fn is_fatal_core_error(code: i32) -> bool {
    // PipeWire delivers benign per-resource races (e.g. -ENOENT "unknown resource X op:7"
    // when a short-lived stream/node vanishes during bind/enum_params) on object id 0.
    // Only transport/connection teardown errors warrant reconnecting the core session.
    matches!(code, -32 | -104 | -103 | -107 | -108 | -110 | -111)
}

fn run_pw_session(
    writer: &StdoutWriter,
    pending_inbox: &Arc<Mutex<Vec<StdinMsg>>>,
    active_waker: &Arc<Mutex<Option<pipewire::channel::Sender<()>>>>,
    shutdown_flag: &Arc<AtomicBool>,
    session_idx: u64,
) -> Result<(), (String, bool)> {
    let mainloop = MainLoopRc::new(None).map_err(|e| (format!("MainLoopRc::new: {e}"), false))?;
    let context =
        ContextRc::new(&mainloop, None).map_err(|e| (format!("ContextRc::new: {e}"), false))?;
    let core = context
        .connect_rc(None)
        .map_err(|e| (format!("ContextRc::connect_rc: {e}"), false))?;
    let registry = core
        .get_registry_rc()
        .map_err(|e| (format!("CoreRc::get_registry_rc: {e}"), false))?;

    let state = Rc::new(RefCell::new(GraphState::default()));
    let bound: Rc<RefCell<HashMap<u32, BoundObject>>> = Rc::new(RefCell::new(HashMap::new()));
    // Own created Link proxies until explicitly destroyed or removed by PipeWire
    // (dropping a PipeWire Link proxy invokes pw_proxy_destroy and tears down the link!)
    let owned_links: Rc<RefCell<HashMap<u32, (Link, ProxyListener)>>> =
        Rc::new(RefCell::new(HashMap::new()));
    // Deferred link proxy cleanup queue (never drop ProxyListener inside its own .removed callback!)
    let dead_links: Rc<RefCell<Vec<u32>>> = Rc::new(RefCell::new(Vec::new()));
    let global_to_local_link: Rc<RefCell<HashMap<u32, u32>>> =
        Rc::new(RefCell::new(HashMap::new()));
    // Keep created lingering adapter proxies briefly until core sync completes
    let temp_proxies: Rc<RefCell<HashMap<i32, Vec<Box<dyn std::any::Any>>>>> =
        Rc::new(RefCell::new(HashMap::new()));
    let pending_syncs: Rc<RefCell<HashMap<i32, PendingSync>>> =
        Rc::new(RefCell::new(HashMap::new()));
    let initial_sync_seq: Rc<RefCell<Option<i32>>> = Rc::new(RefCell::new(None));
    let ready_emitted = Rc::new(RefCell::new(false));
    let disconnected = Rc::new(RefCell::new(false));

    // Wakeup channel driven directly by the stdin reader thread (zero idle polling!)
    let (wake_tx, wake_rx) = pipewire::channel::channel::<()>();
    {
        *active_waker.lock().unwrap() = Some(wake_tx.clone());
    }

    // Attach core done + error listeners
    let _core_listener = {
        let state_c = state.clone();
        let pending_c = pending_syncs.clone();
        let temp_c = temp_proxies.clone();
        let init_seq_c = initial_sync_seq.clone();
        let ready_c = ready_emitted.clone();
        let disc_c = disconnected.clone();
        let writer_c = writer.clone();
        let writer_e = writer.clone();
        let ml_e = mainloop.clone();
        let wake_ready = wake_tx.clone();

        core.add_listener_local()
            .done(move |_id, seq| {
                let raw_seq = seq.raw();
                temp_c.borrow_mut().remove(&raw_seq);

                if *init_seq_c.borrow() == Some(raw_seq) && !*ready_c.borrow() {
                    *ready_c.borrow_mut() = true;
                    let ev = if session_idx == 0 {
                        "ready"
                    } else {
                        "reconnected"
                    };
                    let st = state_c.borrow();
                    writer_c.send_event(
                        ev,
                        json!({
                            "nodes": st.nodes.len(),
                            "ports": st.ports.len(),
                            "links": st.links.len(),
                        }),
                    );
                    // Flush any requests that arrived while initial sync was in flight
                    let _ = wake_ready.send(());
                }

                if let Some(p) = pending_c.borrow_mut().remove(&raw_seq) {
                    let result = match p.kind {
                        SyncReplyKind::Static(v) => v,
                        SyncReplyKind::Dump => state_c.borrow().to_pw_dump_json(),
                    };
                    writer_c.send_response(&Response {
                        id: p.req_id,
                        ok: true,
                        result: Some(result),
                        error: None,
                    });
                }
            })
            .error(move |id, _seq, res, message| {
                if id == 0 && is_fatal_core_error(res) {
                    writer_e.send_event(
                        "disconnected",
                        json!({ "code": res, "message": message }),
                    );
                    *disc_c.borrow_mut() = true;
                    ml_e.quit();
                }
            })
            .register()
    };

    // Registry global / global_remove listener
    let _reg_listener = {
        let state_g = state.clone();
        let bound_g = bound.clone();
        let reg_g = registry.clone();
        let core_g = core.clone();
        let init_seq_g = initial_sync_seq.clone();
        let ready_g = ready_emitted.clone();
        let writer_g = writer.clone();

        let state_r = state.clone();
        let bound_r = bound.clone();
        let owned_r = owned_links.clone();
        let g2l_r = global_to_local_link.clone();
        let ready_r = ready_emitted.clone();
        let writer_r = writer.clone();

        registry
            .add_listener_local()
            .global(move |global| {
                let gid = global.id;
                let init_props = global.props.map(dict_to_map).unwrap_or_default();

                match global.type_ {
                    ObjectType::Node => {
                        let Ok(node) = reg_g.bind::<Node, _>(global) else {
                            return;
                        };
                        let media_class = init_props
                            .get("media.class")
                            .cloned()
                            .unwrap_or_default();
                        let node_name = init_props
                            .get("node.name")
                            .cloned()
                            .unwrap_or_default();
                        let is_app_stream = media_class == "Stream/Output/Audio"
                            && !is_wavecontroller_internal_node(&node_name);

                        {
                            let mut st = state_g.borrow_mut();
                            st.nodes.insert(
                                gid,
                                NodeRec {
                                    id: gid,
                                    props: init_props.clone(),
                                    state: "creating",
                                    n_input_ports: 0,
                                    n_output_ports: 0,
                                    props_params: Vec::new(),
                                },
                            );
                            if is_app_stream {
                                if st.pending_stream_nodes.len() > 128 {
                                    st.pending_stream_nodes.clear();
                                }
                                st.pending_stream_nodes.insert(gid);
                            }
                        }
                        if *ready_g.borrow() && is_app_stream {
                            writer_g.send_event(
                                "stream_node_added",
                                json!({ "id": gid, "node_name": node_name }),
                            );
                        }

                        // Subscribe to Props params (mute / softMute / channelVolumes) on Nodes
                        node.subscribe_params(&[ParamType::Props]);
                        node.enum_params(0, Some(ParamType::Props), 0, u32::MAX);

                        let state_n = state_g.clone();
                        let ready_n = ready_g.clone();
                        let writer_n = writer_g.clone();
                        let state_p = state_g.clone();

                        let listener = node
                            .add_listener_local()
                            .info(move |info| {
                                let new_state = node_state_str(info.state());
                                let mut emit_running = false;
                                let mut emit_name = String::new();
                                if let Ok(mut st) = state_n.try_borrow_mut() {
                                    let mut became_running_app = false;
                                    if let Some(rec) = st.nodes.get_mut(&gid) {
                                        let prev_state = rec.state;
                                        rec.state = new_state;
                                        rec.n_input_ports = info.n_input_ports();
                                        rec.n_output_ports = info.n_output_ports();
                                        if info.change_mask().contains(NodeChangeMask::PROPS) {
                                            if let Some(p) = info.props() {
                                                let m = dict_to_map(p);
                                                if !m.is_empty() {
                                                    rec.props = m;
                                                }
                                            }
                                        }
                                        let mc = rec
                                            .props
                                            .get("media.class")
                                            .map(String::as_str)
                                            .unwrap_or("");
                                        let nn = rec
                                            .props
                                            .get("node.name")
                                            .map(String::as_str)
                                            .unwrap_or("");
                                        if mc == "Stream/Output/Audio"
                                            && !is_wavecontroller_internal_node(nn)
                                            && new_state == "running"
                                            && prev_state != "running"
                                        {
                                            became_running_app = true;
                                            emit_name = nn.to_string();
                                        }
                                    }
                                    if became_running_app {
                                        st.pending_stream_nodes.remove(&gid);
                                        emit_running = true;
                                    }
                                }
                                if emit_running && *ready_n.borrow() {
                                    writer_n.send_event(
                                        "stream_node_running",
                                        json!({ "id": gid, "node_name": emit_name }),
                                    );
                                }
                            })
                            .param(move |_seq, id, _index, _next, param| {
                                if id != ParamType::Props {
                                    return;
                                }
                                let Some(p) = param else {
                                    return;
                                };
                                if let Some(decoded) = pod::decode_props_pod(p) {
                                    if let Ok(mut st) = state_p.try_borrow_mut() {
                                        if let Some(rec) = st.nodes.get_mut(&gid) {
                                            rec.props_params = vec![decoded];
                                        }
                                    }
                                }
                            })
                            .register();

                        bound_g
                            .borrow_mut()
                            .insert(gid, BoundObject::Node(node, listener));
                        if !*ready_g.borrow() {
                            if let Ok(seq) = core_g.sync(0) {
                                *init_seq_g.borrow_mut() = Some(seq.raw());
                            }
                        }
                    }

                    ObjectType::Port => {
                        let Ok(port) = reg_g.bind::<Port, _>(global) else {
                            return;
                        };
                        let node_id = init_props
                            .get("node.id")
                            .and_then(|s| s.parse::<u32>().ok())
                            .unwrap_or(0);
                        let dir = init_props
                            .get("port.direction")
                            .cloned()
                            .unwrap_or_else(|| "out".into());
                        let mut emit_stream_port = false;
                        {
                            let mut st = state_g.borrow_mut();
                            st.ports.insert(
                                gid,
                                PortRec {
                                    id: gid,
                                    node_id,
                                    direction: dir.clone(),
                                    props: init_props.clone(),
                                },
                            );
                            if dir == "out" && st.pending_stream_nodes.contains(&node_id) {
                                emit_stream_port = true;
                            }
                        }
                        if *ready_g.borrow() && emit_stream_port {
                            writer_g.send_event(
                                "stream_port_added",
                                json!({ "port_id": gid, "node_id": node_id }),
                            );
                        }

                        let state_p = state_g.clone();
                        let listener = port
                            .add_listener_local()
                            .info(move |info| {
                                if let Ok(mut st) = state_p.try_borrow_mut() {
                                    if let Some(rec) = st.ports.get_mut(&gid) {
                                        rec.direction = match info.direction() {
                                            Direction::Input => "in".into(),
                                            Direction::Output => "out".into(),
                                            _ => rec.direction.clone(),
                                        };
                                        if info.change_mask().contains(PortChangeMask::PROPS) {
                                            if let Some(p) = info.props() {
                                                let m = dict_to_map(p);
                                                if !m.is_empty() {
                                                    rec.props = m;
                                                    if let Some(nid) = rec
                                                        .props
                                                        .get("node.id")
                                                        .and_then(|s| s.parse::<u32>().ok())
                                                    {
                                                        rec.node_id = nid;
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            })
                            .register();

                        bound_g
                            .borrow_mut()
                            .insert(gid, BoundObject::Port(port, listener));
                        if !*ready_g.borrow() {
                            if let Ok(seq) = core_g.sync(0) {
                                *init_seq_g.borrow_mut() = Some(seq.raw());
                            }
                        }
                    }

                    ObjectType::Link => {
                        let Ok(link) = reg_g.bind::<Link, _>(global) else {
                            return;
                        };
                        let out_node = init_props
                            .get("link.output.node")
                            .and_then(|s| s.parse::<u32>().ok())
                            .unwrap_or(0);
                        let out_port = init_props
                            .get("link.output.port")
                            .and_then(|s| s.parse::<u32>().ok())
                            .unwrap_or(0);
                        let in_node = init_props
                            .get("link.input.node")
                            .and_then(|s| s.parse::<u32>().ok())
                            .unwrap_or(0);
                        let in_port = init_props
                            .get("link.input.port")
                            .and_then(|s| s.parse::<u32>().ok())
                            .unwrap_or(0);
                        state_g.borrow_mut().links.insert(
                            gid,
                            LinkRec {
                                id: gid,
                                output_node_id: out_node,
                                output_port_id: out_port,
                                input_node_id: in_node,
                                input_port_id: in_port,
                                state: "init",
                                props: init_props,
                            },
                        );

                        let state_l = state_g.clone();
                        let listener = link
                            .add_listener_local()
                            .info(move |info| {
                                if let Ok(mut st) = state_l.try_borrow_mut() {
                                    if let Some(rec) = st.links.get_mut(&gid) {
                                        rec.output_node_id = info.output_node_id();
                                        rec.output_port_id = info.output_port_id();
                                        rec.input_node_id = info.input_node_id();
                                        rec.input_port_id = info.input_port_id();
                                        rec.state = link_state_str(info.state());
                                        if info.change_mask().contains(LinkChangeMask::PROPS) {
                                            if let Some(p) = info.props() {
                                                let m = dict_to_map(p);
                                                if !m.is_empty() {
                                                    rec.props = m;
                                                }
                                            }
                                        }
                                    }
                                }
                            })
                            .register();

                        bound_g
                            .borrow_mut()
                            .insert(gid, BoundObject::Link(link, listener));
                        if !*ready_g.borrow() {
                            if let Ok(seq) = core_g.sync(0) {
                                *init_seq_g.borrow_mut() = Some(seq.raw());
                            }
                        }
                    }

                    ObjectType::Client => {
                        let Ok(client) = reg_g.bind::<Client, _>(global) else {
                            return;
                        };
                        state_g.borrow_mut().clients.insert(
                            gid,
                            ClientRec {
                                id: gid,
                                props: init_props,
                            },
                        );

                        let state_c = state_g.clone();
                        let listener = client
                            .add_listener_local()
                            .info(move |info| {
                                if let Ok(mut st) = state_c.try_borrow_mut() {
                                    if let Some(rec) = st.clients.get_mut(&gid) {
                                        if info.change_mask().contains(ClientChangeMask::PROPS) {
                                            if let Some(p) = info.props() {
                                                let m = dict_to_map(p);
                                                if !m.is_empty() {
                                                    rec.props = m;
                                                }
                                            }
                                        }
                                    }
                                }
                            })
                            .register();

                        bound_g
                            .borrow_mut()
                            .insert(gid, BoundObject::Client(client, listener));
                        if !*ready_g.borrow() {
                            if let Ok(seq) = core_g.sync(0) {
                                *init_seq_g.borrow_mut() = Some(seq.raw());
                            }
                        }
                    }

                    ObjectType::Device => {
                        let Ok(device) = reg_g.bind::<Device, _>(global) else {
                            return;
                        };
                        let device_rc = Rc::new(device);
                        state_g.borrow_mut().devices.insert(
                            gid,
                            DeviceRec {
                                id: gid,
                                props: init_props,
                                profiles: Vec::new(),
                                enum_profiles: Vec::new(),
                            },
                        );

                        let state_d = state_g.clone();
                        let state_dp = state_g.clone();
                        let dev_for_info = Rc::clone(&device_rc);
                        let ready_dp = ready_g.clone();
                        let writer_dp = writer_g.clone();
                        let listener = device_rc
                            .add_listener_local()
                            .info(move |info| {
                                if let Ok(mut st) = state_d.try_borrow_mut() {
                                    if let Some(rec) = st.devices.get_mut(&gid) {
                                        if info.change_mask().contains(DeviceChangeMask::PROPS) {
                                            if let Some(p) = info.props() {
                                                let m = dict_to_map(p);
                                                if !m.is_empty() {
                                                    rec.props = m;
                                                }
                                            }
                                        }
                                    }
                                }
                                if info.change_mask().contains(DeviceChangeMask::PARAMS) {
                                    let mut saw_profile = false;
                                    let mut saw_enum = false;
                                    for pinfo in info.params() {
                                        if !pinfo.flags().contains(ParamInfoFlags::READ) {
                                            continue;
                                        }
                                        if pinfo.id() == ParamType::Profile {
                                            saw_profile = true;
                                        } else if pinfo.id() == ParamType::EnumProfile {
                                            saw_enum = true;
                                        }
                                    }
                                    if saw_profile {
                                        dev_for_info.enum_params(0, Some(ParamType::Profile), 0, u32::MAX);
                                    }
                                    if saw_enum {
                                        dev_for_info.enum_params(0, Some(ParamType::EnumProfile), 0, u32::MAX);
                                    }
                                }
                            })
                            .param(move |_seq, id, index, _next, param| {
                                let Some(p) = param else {
                                    return;
                                };
                                if id == ParamType::Profile {
                                    if let Some(decoded) = pod::decode_profile_pod(p) {
                                        let mut changed_event: Option<(Value, Value)> = None;
                                        if let Ok(mut st) = state_dp.try_borrow_mut() {
                                            if let Some(rec) = st.devices.get_mut(&gid) {
                                                let prev_idx = rec
                                                    .profiles
                                                    .first()
                                                    .and_then(|v| v.get("index"))
                                                    .cloned();
                                                let new_idx = decoded.get("index").cloned().unwrap_or(Value::Null);
                                                let new_name = decoded.get("name").cloned().unwrap_or(Value::Null);
                                                if prev_idx.is_some() && prev_idx.as_ref() != Some(&new_idx) {
                                                    changed_event = Some((new_idx, new_name));
                                                }
                                                rec.profiles = vec![decoded];
                                            }
                                        }
                                        if *ready_dp.borrow() {
                                            if let Some((new_idx, new_name)) = changed_event {
                                                writer_dp.send_event(
                                                    "device_profile_changed",
                                                    json!({
                                                        "id": gid,
                                                        "index": new_idx,
                                                        "name": new_name,
                                                    }),
                                                );
                                            }
                                        }
                                    }
                                } else if id == ParamType::EnumProfile {
                                    if let Some(decoded) = pod::decode_profile_pod(p) {
                                        if let Ok(mut st) = state_dp.try_borrow_mut() {
                                            if let Some(rec) = st.devices.get_mut(&gid) {
                                                if index == 0 {
                                                    rec.enum_profiles.clear();
                                                }
                                                let decoded_idx = decoded.get("index").cloned();
                                                if let Some(pos) = decoded_idx.as_ref().and_then(|didx| {
                                                    rec.enum_profiles
                                                        .iter()
                                                        .position(|e| e.get("index") == Some(didx))
                                                }) {
                                                    rec.enum_profiles[pos] = decoded;
                                                } else {
                                                    rec.enum_profiles.push(decoded);
                                                }
                                            }
                                        }
                                    }
                                }
                            })
                            .register();

                        // Register listener BEFORE subscribing/enumerating params so no initial updates are lost
                        device_rc.subscribe_params(&[ParamType::Profile, ParamType::EnumProfile]);
                        device_rc.enum_params(0, Some(ParamType::Profile), 0, u32::MAX);
                        device_rc.enum_params(0, Some(ParamType::EnumProfile), 0, u32::MAX);

                        bound_g
                            .borrow_mut()
                            .insert(gid, BoundObject::Device(device_rc, listener));
                        if !*ready_g.borrow() {
                            if let Ok(seq) = core_g.sync(0) {
                                *init_seq_g.borrow_mut() = Some(seq.raw());
                            }
                        }
                    }

                    ObjectType::Metadata => {
                        let Ok(meta) = reg_g.bind::<Metadata, _>(global) else {
                            return;
                        };
                        let mname = init_props
                            .get("metadata.name")
                            .cloned()
                            .unwrap_or_default();
                        state_g.borrow_mut().metadatas.insert(
                            gid,
                            MetadataRec {
                                id: gid,
                                name: mname.clone(),
                                props: init_props,
                                entries: BTreeMap::new(),
                            },
                        );
                        if *ready_g.borrow() && mname == "default" {
                            writer_g.send_event(
                                "metadata_default_added",
                                json!({ "id": gid }),
                            );
                        }

                        let state_m = state_g.clone();
                        let listener = meta
                            .add_listener_local()
                            .property(move |subject, key, value_type, value| {
                                if let Ok(mut st) = state_m.try_borrow_mut() {
                                    if let Some(rec) = st.metadatas.get_mut(&gid) {
                                        match (key, value) {
                                            (None, _) => {
                                                rec.entries.retain(|(s, _), _| *s != subject);
                                            }
                                            (Some(k), None) => {
                                                rec.entries.remove(&(subject, k.to_string()));
                                            }
                                            (Some(k), Some(v)) => {
                                                rec.entries.insert(
                                                    (subject, k.to_string()),
                                                    MetadataEntry {
                                                        subject,
                                                        key: k.to_string(),
                                                        value_type: value_type.map(str::to_string),
                                                        value: v.to_string(),
                                                    },
                                                );
                                            }
                                        }
                                    }
                                }
                                0
                            })
                            .register();

                        bound_g
                            .borrow_mut()
                            .insert(gid, BoundObject::Metadata(meta, listener));
                        if !*ready_g.borrow() {
                            if let Ok(seq) = core_g.sync(0) {
                                *init_seq_g.borrow_mut() = Some(seq.raw());
                            }
                        }
                    }

                    _ => {}
                }
            })
            .global_remove(move |gid| {
                bound_r.borrow_mut().remove(&gid);
                if let Some(local_id) = g2l_r.borrow_mut().remove(&gid) {
                    owned_r.borrow_mut().remove(&local_id);
                }
                let kind = state_r.borrow_mut().remove_global(gid);
                if *ready_r.borrow() && kind == Some("node") {
                    writer_r.send_event("node_removed", json!({ "id": gid }));
                }
            })
            .register()
    };

    // Kick off initial sync so we know when the full initial PipeWire graph has arrived
    if let Ok(seq) = core.sync(0) {
        *initial_sync_seq.borrow_mut() = Some(seq.raw());
    }

    // Attach wakeup channel to PipeWire loop (zero idle wakeups!)
    let _attached = {
        let state_h = state.clone();
        let bound_h = bound.clone();
        let owned_h = owned_links.clone();
        let dead_h = dead_links.clone();
        let g2l_h = global_to_local_link.clone();
        let temp_h = temp_proxies.clone();
        let pending_h = pending_syncs.clone();
        let reg_h = registry.clone();
        let core_h = core.clone();
        let ml_h = mainloop.clone();
        let ready_h = ready_emitted.clone();
        let writer_h = writer.clone();
        let inbox_h = pending_inbox.clone();
        let shut_h = shutdown_flag.clone();
        let wake_h = wake_tx.clone();

        wake_rx.attach(mainloop.loop_(), move |()| {
            // Reap any link proxies deferred out of `.removed` callbacks
            {
                let dead = std::mem::take(&mut *dead_h.borrow_mut());
                if !dead.is_empty() {
                    let mut own = owned_h.borrow_mut();
                    for local_id in dead {
                        own.remove(&local_id);
                    }
                }
            }

            // If shutdown/EOF arrived before initial sync, exit immediately; otherwise wait for ready
            let is_ready = *ready_h.borrow();
            let drained: Vec<StdinMsg> = {
                let mut g = inbox_h.lock().unwrap();
                if is_ready {
                    std::mem::take(&mut *g)
                } else {
                    let has_exit = g.iter().any(|m| match m {
                        StdinMsg::Eof => true,
                        StdinMsg::Req(r) => r.cmd == "shutdown",
                    });
                    if has_exit {
                        std::mem::take(&mut *g)
                    } else {
                        Vec::new()
                    }
                }
            };
            for msg in drained {
                match msg {
                    StdinMsg::Eof => {
                        shut_h.store(true, Ordering::SeqCst);
                        ml_h.quit();
                        return;
                    }
                    StdinMsg::Req(req) => {
                        if req.cmd == "shutdown" {
                            writer_h.send_response(&Response {
                                id: req.id,
                                ok: true,
                                result: Some(json!({"shutdown": true})),
                                error: None,
                            });
                            shut_h.store(true, Ordering::SeqCst);
                            ml_h.quit();
                            return;
                        }
                        handle_request(
                            req,
                            &core_h,
                            &reg_h,
                            &state_h,
                            &bound_h,
                            &owned_h,
                            &dead_h,
                            &g2l_h,
                            &temp_h,
                            &pending_h,
                            &wake_h,
                            &writer_h,
                        );
                    }
                }
            }
        })
    };

    // If EOF/shutdown already landed before loop start, wake immediately
    if shutdown_flag.load(Ordering::SeqCst) {
        let _ = wake_tx.send(());
    }

    mainloop.run();

    // Clear active waker before tearing down the loop
    {
        *active_waker.lock().unwrap() = None;
    }

    // Fail any in-flight sync requests so callers never hang on disconnect/exit
    for (_, p) in pending_syncs.borrow_mut().drain() {
        writer.send_response(&Response {
            id: p.req_id,
            ok: false,
            result: None,
            error: Some("PipeWire core disconnected".into()),
        });
    }

    // Explicitly tear down all bound & owned proxies before dropping registry/core/context/mainloop
    dead_links.borrow_mut().clear();
    owned_links.borrow_mut().clear();
    global_to_local_link.borrow_mut().clear();
    bound.borrow_mut().clear();
    temp_proxies.borrow_mut().clear();
    state.borrow_mut().clear();

    let was_ready = *ready_emitted.borrow();
    if *disconnected.borrow() {
        Err(("PipeWire core disconnected".into(), was_ready))
    } else {
        Ok(())
    }
}

#[allow(clippy::too_many_arguments)]
fn handle_request(
    req: Request,
    core: &CoreRc,
    registry: &RegistryRc,
    state: &Rc<RefCell<GraphState>>,
    bound: &Rc<RefCell<HashMap<u32, BoundObject>>>,
    owned_links: &Rc<RefCell<HashMap<u32, (Link, ProxyListener)>>>,
    dead_links: &Rc<RefCell<Vec<u32>>>,
    global_to_local_link: &Rc<RefCell<HashMap<u32, u32>>>,
    temp_proxies: &Rc<RefCell<HashMap<i32, Vec<Box<dyn std::any::Any>>>>>,
    pending_syncs: &Rc<RefCell<HashMap<i32, PendingSync>>>,
    wake_tx: &pipewire::channel::Sender<()>,
    writer: &StdoutWriter,
) {
    let reply_ok = |val: Value| {
        writer.send_response(&Response {
            id: req.id,
            ok: true,
            result: Some(val),
            error: None,
        });
    };
    let reply_err = |msg: String| {
        writer.send_response(&Response {
            id: req.id,
            ok: false,
            result: None,
            error: Some(msg),
        });
    };

    match req.cmd.as_str() {
        "ping" => {
            let st = state.borrow();
            reply_ok(json!({
                "pong": true,
                "nodes": st.nodes.len(),
                "ports": st.ports.len(),
                "links": st.links.len(),
                "clients": st.clients.len(),
                "devices": st.devices.len(),
            }));
        }

        "get_dump" => {
            // Optional sync fence only if caller explicitly wants post-mutation freshness;
            // default fast-path serves directly from live in-memory registry (<0.2 ms).
            if req.with_ids {
                if let Ok(seq) = core.sync(0) {
                    pending_syncs.borrow_mut().insert(
                        seq.raw(),
                        PendingSync {
                            req_id: req.id,
                            kind: SyncReplyKind::Dump,
                        },
                    );
                    return;
                }
            }
            let dump = state.borrow().to_pw_dump_json();
            reply_ok(dump);
        }

        "list_ports" => {
            let dir = req.direction.as_deref().unwrap_or("all");
            let ports = state.borrow().list_ports(dir, req.with_ids);
            reply_ok(json!(ports));
        }

        "list_links" => {
            let links = state.borrow().list_links_map();
            reply_ok(links);
        }

        "create_link" => {
            let (Some(src), Some(dst)) = (req.src.as_deref(), req.dst.as_deref()) else {
                reply_err("create_link requires src and dst".into());
                return;
            };
            let resolved = {
                let st = state.borrow();
                let s = st.resolve_port(src, "out");
                let d = st.resolve_port(dst, "in");
                match (s, d) {
                    (Some((sp, sn)), Some((dp, dn))) => Ok((sp, sn, dp, dn, st.find_link_id(sp, dp))),
                    (None, _) => Err(format!("output port not found: {src}")),
                    (_, None) => Err(format!("input port not found: {dst}")),
                }
            };
            let (sp, sn, dp, dn, existing) = match resolved {
                Ok(v) => v,
                Err(e) => {
                    reply_err(e);
                    return;
                }
            };
            // Deterministic idempotency: never duplicate an existing link
            if let Some(lid) = existing {
                reply_ok(json!({ "linked": true, "already_linked": true, "link_id": lid }));
                return;
            }
            let props = properties! {
                "link.output.node" => sn.to_string(),
                "link.output.port" => sp.to_string(),
                "link.input.node" => dn.to_string(),
                "link.input.port" => dp.to_string(),
                "object.linger" => "true",
            };
            match core.create_object::<Link>("link-factory", &props) {
                Ok(proxy) => {
                    let local_id = proxy.upcast_ref().id();
                    let g2l_cb = global_to_local_link.clone();
                    let dead_cb = dead_links.clone();
                    let wake_cb = wake_tx.clone();
                    let proxy_listener = proxy
                        .upcast_ref()
                        .add_listener_local()
                        .bound(move |global_id| {
                            if let Ok(mut g2l) = g2l_cb.try_borrow_mut() {
                                g2l.insert(global_id, local_id);
                            }
                        })
                        .removed(move || {
                            // Defer removal out of libpipewire's spa_hook_list_call to prevent re-entrant self-drop
                            if let Ok(mut dead) = dead_cb.try_borrow_mut() {
                                dead.push(local_id);
                                let _ = wake_cb.send(());
                            }
                        })
                        .register();
                    owned_links
                        .borrow_mut()
                        .insert(local_id, (proxy, proxy_listener));

                    match core.sync(0) {
                        Ok(seq) => {
                            pending_syncs.borrow_mut().insert(
                                seq.raw(),
                                PendingSync {
                                    req_id: req.id,
                                    kind: SyncReplyKind::Static(json!({
                                        "linked": true,
                                        "already_linked": false,
                                    })),
                                },
                            );
                        }
                        Err(e) => reply_err(format!("core.sync failed: {e}")),
                    }
                }
                Err(e) => reply_err(format!("create_object link-factory failed: {e}")),
            }
        }

        "destroy_link" => {
            let (Some(src), Some(dst)) = (req.src.as_deref(), req.dst.as_deref()) else {
                reply_err("destroy_link requires src and dst".into());
                return;
            };
            let link_id = {
                let st = state.borrow();
                match (st.resolve_port(src, "out"), st.resolve_port(dst, "in")) {
                    (Some((sp, _)), Some((dp, _))) => st.find_link_id(sp, dp),
                    _ => None,
                }
            };
            let Some(lid) = link_id else {
                reply_ok(json!({ "unlinked": false, "not_found": true }));
                return;
            };
            if let Some(local_id) = global_to_local_link.borrow_mut().remove(&lid) {
                owned_links.borrow_mut().remove(&local_id);
            }
            registry.destroy_global(lid);
            match core.sync(0) {
                Ok(seq) => {
                    pending_syncs.borrow_mut().insert(
                        seq.raw(),
                        PendingSync {
                            req_id: req.id,
                            kind: SyncReplyKind::Static(json!({ "unlinked": true, "link_id": lid })),
                        },
                    );
                }
                Err(e) => reply_err(format!("core.sync failed: {e}")),
            }
        }

        "create_adapter_node" => {
            // Strictly adheres to WaveController_PipeWire_Node_Reference.txt:
            // adapter factory = support.null-audio-sink + object.linger=true,
            // NEVER injects node.always-process or node.passive!
            let (Some(node_name), Some(media_class)) =
                (req.node_name.as_deref(), req.media_class.as_deref())
            else {
                reply_err("create_adapter_node requires node_name and media_class".into());
                return;
            };
            let desc = req.description.as_deref().unwrap_or(node_name);
            let mut props = properties! {
                "factory.name" => "support.null-audio-sink",
                "node.name" => node_name,
                "node.description" => desc,
                "media.class" => media_class,
                "object.linger" => "true",
            };
            if let Some(hidden) = req.node_hidden {
                props.insert("node.hidden", if hidden { "true" } else { "false" });
            }
            if let Some(extra) = req.extra_props {
                for (k, v) in extra {
                    if k == "node.always-process" || k == "node.passive" {
                        continue;
                    }
                    props.insert(k, v);
                }
            }
            match core.create_object::<Node>("adapter", &props) {
                Ok(proxy) => match core.sync(0) {
                    Ok(seq) => {
                        temp_proxies
                            .borrow_mut()
                            .entry(seq.raw())
                            .or_default()
                            .push(Box::new(proxy));
                        pending_syncs.borrow_mut().insert(
                            seq.raw(),
                            PendingSync {
                                req_id: req.id,
                                kind: SyncReplyKind::Static(json!({
                                    "created": true,
                                    "node_name": node_name,
                                })),
                            },
                        );
                    }
                    Err(e) => reply_err(format!("core.sync failed: {e}")),
                },
                Err(e) => reply_err(format!("create_object adapter failed: {e}")),
            }
        }

        "destroy_global" => {
            let Some(gid) = req.global_id else {
                reply_err("destroy_global requires global_id".into());
                return;
            };
            registry.destroy_global(gid);
            match core.sync(0) {
                Ok(seq) => {
                    pending_syncs.borrow_mut().insert(
                        seq.raw(),
                        PendingSync {
                            req_id: req.id,
                            kind: SyncReplyKind::Static(json!({ "destroyed": true, "id": gid })),
                        },
                    );
                }
                Err(e) => reply_err(format!("core.sync failed: {e}")),
            }
        }

        "set_metadata" => {
            let mname = req.metadata_name.as_deref().unwrap_or("default");
            let subject = req.subject.unwrap_or(0);
            let Some(key) = req.key.as_deref() else {
                reply_err("set_metadata requires key".into());
                return;
            };
            let Some(mid) = state.borrow().find_metadata_id(mname) else {
                reply_err(format!("metadata '{mname}' not found"));
                return;
            };
            let ok_call = {
                let b = bound.borrow();
                if let Some(BoundObject::Metadata(meta, _)) = b.get(&mid) {
                    meta.set_property(
                        subject,
                        key,
                        req.value_type.as_deref(),
                        req.value.as_deref(),
                    );
                    true
                } else {
                    false
                }
            };
            if !ok_call {
                reply_err(format!("metadata '{mname}' proxy unavailable"));
                return;
            }
            match core.sync(0) {
                Ok(seq) => {
                    pending_syncs.borrow_mut().insert(
                        seq.raw(),
                        PendingSync {
                            req_id: req.id,
                            kind: SyncReplyKind::Static(json!({ "updated": true })),
                        },
                    );
                }
                Err(e) => reply_err(format!("core.sync failed: {e}")),
            }
        }

        "delete_metadata" => {
            let mname = req.metadata_name.as_deref().unwrap_or("default");
            let subject = req.subject.unwrap_or(0);
            let Some(key) = req.key.as_deref() else {
                reply_err("delete_metadata requires key".into());
                return;
            };
            let Some(mid) = state.borrow().find_metadata_id(mname) else {
                reply_ok(json!({ "deleted": false, "not_found": true }));
                return;
            };
            {
                let b = bound.borrow();
                if let Some(BoundObject::Metadata(meta, _)) = b.get(&mid) {
                    meta.set_property(subject, key, None, None);
                }
            }
            match core.sync(0) {
                Ok(seq) => {
                    pending_syncs.borrow_mut().insert(
                        seq.raw(),
                        PendingSync {
                            req_id: req.id,
                            kind: SyncReplyKind::Static(json!({ "deleted": true })),
                        },
                    );
                }
                Err(e) => reply_err(format!("core.sync failed: {e}")),
            }
        }

        "get_metadata" => {
            let mname = req.metadata_name.as_deref().unwrap_or("default");
            let subject = req.subject.unwrap_or(0);
            let Some(key) = req.key.as_deref() else {
                reply_err("get_metadata requires key".into());
                return;
            };
            let val = state.borrow().get_metadata_value(mname, subject, key);
            reply_ok(val.unwrap_or(Value::Null));
        }

        other => {
            reply_err(format!("unknown command: {other}"));
        }
    }
}

fn main() {
    pipewire::init();
    let writer = StdoutWriter::new();
    let inbox: Arc<Mutex<Vec<StdinMsg>>> = Arc::new(Mutex::new(Vec::new()));
    let active_waker: Arc<Mutex<Option<pipewire::channel::Sender<()>>>> =
        Arc::new(Mutex::new(None));
    let shutdown = Arc::new(AtomicBool::new(false));

    // Dedicated stdin JSONL reader thread (persists across PipeWire daemon reconnects)
    {
        let inbox_r = inbox.clone();
        let waker_r = active_waker.clone();
        let shut_r = shutdown.clone();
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
                            inbox_r.lock().unwrap().push(StdinMsg::Req(req));
                            if let Some(tx) = waker_r.lock().unwrap().as_ref() {
                                let _ = tx.send(());
                            }
                        }
                    }
                    Err(_) => break,
                }
            }
            shut_r.store(true, Ordering::SeqCst);
            inbox_r.lock().unwrap().push(StdinMsg::Eof);
            if let Some(tx) = waker_r.lock().unwrap().as_ref() {
                let _ = tx.send(());
            }
        });
    }

    let mut session_idx = 0u64;
    let mut backoff_ms = 250u64;
    while !shutdown.load(Ordering::SeqCst) {
        match run_pw_session(&writer, &inbox, &active_waker, &shutdown, session_idx) {
            Ok(()) => break,
            Err((err, was_ready)) => {
                if shutdown.load(Ordering::SeqCst) {
                    break;
                }
                if was_ready {
                    backoff_ms = 250;
                }
                eprintln!("[wavecontroller-pw-control] PipeWire session ended ({err}); reconnecting in {backoff_ms}ms");
                session_idx += 1;
                thread::sleep(Duration::from_millis(backoff_ms));
                backoff_ms = (backoff_ms * 2).min(3000);
            }
        }
    }
}
