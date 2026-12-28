use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

#[derive(Debug, Clone, Default)]
pub struct NodeRec {
    pub id: u32,
    pub props: BTreeMap<String, String>,
    pub state: &'static str,
    pub n_input_ports: u32,
    pub n_output_ports: u32,
    pub props_params: Vec<Value>,
}

#[derive(Debug, Clone, Default)]
pub struct PortRec {
    pub id: u32,
    pub node_id: u32,
    pub direction: String, // "in" | "out"
    pub props: BTreeMap<String, String>,
}

impl PortRec {
    pub fn port_name(&self) -> &str {
        self.props
            .get("port.name")
            .map(String::as_str)
            .unwrap_or("")
    }

    pub fn port_alias(&self) -> Option<&str> {
        self.props
            .get("port.alias")
            .map(String::as_str)
            .filter(|s| !s.is_empty())
    }
}

#[derive(Debug, Clone, Default)]
pub struct LinkRec {
    pub id: u32,
    pub output_node_id: u32,
    pub output_port_id: u32,
    pub input_node_id: u32,
    pub input_port_id: u32,
    pub state: &'static str,
    pub props: BTreeMap<String, String>,
}

#[derive(Debug, Clone, Default)]
pub struct ClientRec {
    pub id: u32,
    pub props: BTreeMap<String, String>,
}

#[derive(Debug, Clone, Default)]
pub struct DeviceRec {
    pub id: u32,
    pub props: BTreeMap<String, String>,
    pub profiles: Vec<Value>,
    pub enum_profiles: Vec<Value>,
}

#[derive(Debug, Clone, Default)]
pub struct MetadataEntry {
    pub subject: u32,
    pub key: String,
    pub value_type: Option<String>,
    pub value: String,
}

#[derive(Debug, Clone, Default)]
pub struct MetadataRec {
    pub id: u32,
    pub name: String,
    pub props: BTreeMap<String, String>,
    /// Keyed by `(subject, key)` for O(1) live updates and deletions.
    pub entries: BTreeMap<(u32, String), MetadataEntry>,
}

#[derive(Debug, Default)]
pub struct GraphState {
    pub nodes: BTreeMap<u32, NodeRec>,
    pub ports: BTreeMap<u32, PortRec>,
    pub links: BTreeMap<u32, LinkRec>,
    pub clients: BTreeMap<u32, ClientRec>,
    pub devices: BTreeMap<u32, DeviceRec>,
    pub metadatas: BTreeMap<u32, MetadataRec>,
    /// Non-WaveController `Stream/Output/Audio` node IDs currently awaiting output ports
    /// (mirrors WaveController's `pw-mon` `pending_stream_nodes`).
    pub pending_stream_nodes: HashSet<u32>,
}

fn props_to_json(props: &BTreeMap<String, String>) -> Value {
    let mut m = Map::new();
    for (k, v) in props {
        // Parse integer / boolean literals selectively for pw-dump compatibility where consumers
        // inspect numeric fields like `client.id`, `device.id`, `node.id`, `port.id`, `object.serial`.
        if matches!(
            k.as_str(),
            "client.id" | "device.id" | "node.id" | "port.id" | "object.serial" | "object.id"
        ) {
            if let Ok(n) = v.parse::<i64>() {
                m.insert(k.clone(), json!(n));
                continue;
            }
        }
        if v == "true" {
            m.insert(k.clone(), json!(true));
        } else if v == "false" {
            m.insert(k.clone(), json!(false));
        } else {
            m.insert(k.clone(), json!(v));
        }
    }
    Value::Object(m)
}

impl GraphState {
    pub fn clear(&mut self) {
        self.nodes.clear();
        self.ports.clear();
        self.links.clear();
        self.clients.clear();
        self.devices.clear();
        self.metadatas.clear();
        self.pending_stream_nodes.clear();
    }

    pub fn remove_global(&mut self, id: u32) -> Option<&'static str> {
        self.pending_stream_nodes.remove(&id);
        if self.nodes.remove(&id).is_some() {
            return Some("node");
        }
        if self.ports.remove(&id).is_some() {
            return Some("port");
        }
        if self.links.remove(&id).is_some() {
            return Some("link");
        }
        if self.clients.remove(&id).is_some() {
            return Some("client");
        }
        if self.devices.remove(&id).is_some() {
            return Some("device");
        }
        if self.metadatas.remove(&id).is_some() {
            return Some("metadata");
        }
        None
    }

    /// Canonical `node_name:port_name` identifier matching `pw-link` output.
    pub fn port_canonical_name(&self, port_id: u32) -> Option<String> {
        let port = self.ports.get(&port_id)?;
        let p_name = port.port_name();
        if p_name.is_empty() {
            return port.port_alias().map(str::to_string);
        }
        if let Some(node) = self.nodes.get(&port.node_id) {
            if let Some(n_name) = node.props.get("node.name") {
                if !n_name.is_empty() {
                    return Some(format!("{n_name}:{p_name}"));
                }
            }
        }
        if let Some(alias) = port.port_alias() {
            return Some(alias.to_string());
        }
        None
    }

    /// Returns a list of ports formatted identically to `pw-link -o/-i` or `pw-link -I -o/-i`.
    pub fn list_ports(&self, direction: &str, with_ids: bool) -> Vec<String> {
        let mut out = Vec::new();
        for (&pid, port) in &self.ports {
            if direction != "all" && port.direction != direction {
                continue;
            }
            let Some(canon) = self.port_canonical_name(pid) else {
                continue;
            };
            if with_ids {
                out.push(format!("{pid} {canon}"));
            } else {
                out.push(canon);
            }
        }
        out
    }

    /// Returns a `links_map` matching `WaveController._get_pw_links_map()`:
    /// maps `src_id`, `src_name`, and `"src_id src_name"` -> list of `[dst_id, dst_name, "dst_id dst_name"]`.
    pub fn list_links_map(&self) -> Value {
        let mut map: HashMap<String, BTreeSet<String>> = HashMap::new();
        for link in self.links.values() {
            let sid = link.output_port_id;
            let did = link.input_port_id;
            let Some(sname) = self.port_canonical_name(sid) else {
                continue;
            };
            let Some(dname) = self.port_canonical_name(did) else {
                continue;
            };
            let s_id_str = sid.to_string();
            let s_both = format!("{sid} {sname}");
            let d_id_str = did.to_string();
            let d_both = format!("{did} {dname}");

            for sk in [&s_id_str, &sname, &s_both] {
                let entry = map.entry(sk.clone()).or_default();
                entry.insert(d_id_str.clone());
                entry.insert(dname.clone());
                entry.insert(d_both.clone());
            }
        }

        let mut obj = Map::new();
        for (k, v) in map {
            obj.insert(k, json!(v.into_iter().collect::<Vec<_>>()));
        }
        Value::Object(obj)
    }

    /// Resolves a port specifier (`"123"`, `"123 node:port"`, `"node:port"`, or `port.alias`)
    /// to `(port_id, node_id)` filtered by expected direction (`"out"` or `"in"`).
    pub fn resolve_port(&self, spec: &str, expected_dir: &str) -> Option<(u32, u32)> {
        let trimmed = spec.trim();
        if trimmed.is_empty() {
            return None;
        }

        // 1. Pure numeric port ID ("123") or prefixed ID ("123 node:port")
        let first_tok = trimmed.split_whitespace().next().unwrap_or("");
        if let Ok(pid) = first_tok.parse::<u32>() {
            if let Some(port) = self.ports.get(&pid) {
                if port.direction == expected_dir {
                    return Some((pid, port.node_id));
                }
            }
        }

        // Strip leading numeric ID if present (e.g. stale ID prefix with valid name)
        let clean = if first_tok.chars().all(|c| c.is_ascii_digit()) && trimmed.contains(' ') {
            trimmed[first_tok.len()..].trim()
        } else {
            trimmed
        };

        // 2. Exact zero-allocation match on canonical `node.name:port.name`
        for (&pid, port) in &self.ports {
            if port.direction != expected_dir {
                continue;
            }
            let p_name = port.port_name();
            if !p_name.is_empty() {
                if let Some(node) = self.nodes.get(&port.node_id) {
                    if let Some(n_name) = node.props.get("node.name") {
                        if !n_name.is_empty()
                            && clean.len() == n_name.len() + 1 + p_name.len()
                            && clean.as_bytes()[n_name.len()] == b':'
                            && clean.starts_with(n_name.as_str())
                            && clean.ends_with(p_name)
                        {
                            return Some((pid, port.node_id));
                        }
                    }
                }
            }
        }

        // 3. Exact match on `port.alias` or `object.path`
        for (&pid, port) in &self.ports {
            if port.direction != expected_dir {
                continue;
            }
            if port.port_alias() == Some(clean) {
                return Some((pid, port.node_id));
            }
            if port.props.get("object.path").map(String::as_str) == Some(clean) {
                return Some((pid, port.node_id));
            }
        }

        None
    }

    /// Finds an existing active/pending link between `(out_port_id, in_port_id)` for idempotency.
    pub fn find_link_id(&self, out_port_id: u32, in_port_id: u32) -> Option<u32> {
        self.links
            .values()
            .find(|l| l.output_port_id == out_port_id && l.input_port_id == in_port_id)
            .map(|l| l.id)
    }

    pub fn find_metadata_id(&self, name: &str) -> Option<u32> {
        self.metadatas
            .values()
            .find(|m| m.name == name)
            .map(|m| m.id)
    }

    pub fn get_metadata_value(&self, name: &str, subject: u32, key: &str) -> Option<Value> {
        let meta = self.metadatas.values().find(|m| m.name == name)?;
        let entry = meta.entries.get(&(subject, key.to_string()))?;
        Some(json!({
            "subject": entry.subject,
            "key": entry.key,
            "type": entry.value_type,
            "value": entry.value,
        }))
    }

    /// Serializes the full in-memory PipeWire graph in `pw-dump` JSON format.
    pub fn to_pw_dump_json(&self) -> Value {
        let mut out: Vec<Value> = Vec::with_capacity(
            self.nodes.len()
                + self.ports.len()
                + self.links.len()
                + self.clients.len()
                + self.devices.len()
                + self.metadatas.len(),
        );

        for c in self.clients.values() {
            out.push(json!({
                "id": c.id,
                "type": "PipeWire:Interface:Client",
                "info": {
                    "props": props_to_json(&c.props),
                    "params": {},
                }
            }));
        }

        for d in self.devices.values() {
            let mut params = Map::new();
            if !d.profiles.is_empty() {
                params.insert("Profile".into(), Value::Array(d.profiles.clone()));
            }
            if !d.enum_profiles.is_empty() {
                params.insert("EnumProfile".into(), Value::Array(d.enum_profiles.clone()));
            }
            out.push(json!({
                "id": d.id,
                "type": "PipeWire:Interface:Device",
                "info": {
                    "props": props_to_json(&d.props),
                    "params": Value::Object(params),
                }
            }));
        }

        for n in self.nodes.values() {
            let mut params = Map::new();
            if !n.props_params.is_empty() {
                params.insert("Props".into(), Value::Array(n.props_params.clone()));
            }
            out.push(json!({
                "id": n.id,
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": n.state,
                    "n-input-ports": n.n_input_ports,
                    "n-output-ports": n.n_output_ports,
                    "props": props_to_json(&n.props),
                    "params": Value::Object(params),
                }
            }));
        }

        for p in self.ports.values() {
            out.push(json!({
                "id": p.id,
                "type": "PipeWire:Interface:Port",
                "info": {
                    "direction": p.direction,
                    "props": props_to_json(&p.props),
                    "params": {},
                }
            }));
        }

        for l in self.links.values() {
            out.push(json!({
                "id": l.id,
                "type": "PipeWire:Interface:Link",
                "info": {
                    "output-node-id": l.output_node_id,
                    "output-port-id": l.output_port_id,
                    "input-node-id": l.input_node_id,
                    "input-port-id": l.input_port_id,
                    "state": l.state,
                    "props": props_to_json(&l.props),
                    "params": {},
                }
            }));
        }

        for m in self.metadatas.values() {
            let entries: Vec<Value> = m
                .entries
                .values()
                .map(|e| {
                    json!({
                        "subject": e.subject,
                        "key": e.key,
                        "type": e.value_type,
                        "value": e.value,
                    })
                })
                .collect();
            let mprops = props_to_json(&m.props);
            out.push(json!({
                "id": m.id,
                "type": "PipeWire:Interface:Metadata",
                "props": mprops.clone(),
                "metadata": entries,
                "info": {
                    "props": mprops,
                    "params": {},
                }
            }));
        }

        Value::Array(out)
    }
}

pub fn is_wavecontroller_internal_node(node_name: &str) -> bool {
    node_name.starts_with("WaveController_")
        || node_name.starts_with("output.WaveController_")
        || node_name.starts_with("input.WaveController_")
        || node_name.starts_with("wave_")
        || node_name.starts_with("output.wave_")
        || node_name.starts_with("input.wave_")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_graph() -> GraphState {
        let mut g = GraphState::default();
        let mut n1 = NodeRec {
            id: 40,
            state: "running",
            n_output_ports: 2,
            ..Default::default()
        };
        n1.props.insert("node.name".into(), "spotify".into());
        n1.props
            .insert("media.class".into(), "Stream/Output/Audio".into());
        g.nodes.insert(40, n1);

        let mut n2 = NodeRec {
            id: 50,
            state: "running",
            n_input_ports: 2,
            ..Default::default()
        };
        n2.props
            .insert("node.name".into(), "WaveController_personal_Sink".into());
        n2.props.insert("media.class".into(), "Audio/Sink".into());
        g.nodes.insert(50, n2);

        let mut p_out = PortRec {
            id: 101,
            node_id: 40,
            direction: "out".into(),
            ..Default::default()
        };
        p_out.props.insert("port.name".into(), "output_FL".into());
        p_out.props.insert("node.id".into(), "40".into());
        g.ports.insert(101, p_out);

        let mut p_in = PortRec {
            id: 201,
            node_id: 50,
            direction: "in".into(),
            ..Default::default()
        };
        p_in.props.insert("port.name".into(), "playback_FL".into());
        p_in.props.insert("node.id".into(), "50".into());
        g.ports.insert(201, p_in);

        g.links.insert(
            301,
            LinkRec {
                id: 301,
                output_node_id: 40,
                output_port_id: 101,
                input_node_id: 50,
                input_port_id: 201,
                state: "active",
                props: BTreeMap::new(),
            },
        );
        g
    }

    #[test]
    fn resolves_ports_by_id_prefixed_id_and_canonical_name() {
        let g = sample_graph();
        assert_eq!(g.resolve_port("101", "out"), Some((101, 40)));
        assert_eq!(g.resolve_port("101 spotify:output_FL", "out"), Some((101, 40)));
        assert_eq!(g.resolve_port("spotify:output_FL", "out"), Some((101, 40)));
        assert_eq!(g.resolve_port("spotify:output_FL", "in"), None);
        assert_eq!(
            g.resolve_port("WaveController_personal_Sink:playback_FL", "in"),
            Some((201, 50))
        );
    }

    #[test]
    fn links_map_and_dump_format_match_wavecontroller_contracts() {
        let g = sample_graph();
        assert_eq!(g.find_link_id(101, 201), Some(301));
        assert_eq!(g.list_ports("out", false), vec!["spotify:output_FL"]);
        assert_eq!(g.list_ports("out", true), vec!["101 spotify:output_FL"]);

        let lmap = g.list_links_map();
        let dests = lmap["spotify:output_FL"].as_array().unwrap();
        assert!(dests.iter().any(|v| v == "201"));
        assert!(dests
            .iter()
            .any(|v| v == "WaveController_personal_Sink:playback_FL"));

        let dump = g.to_pw_dump_json();
        let arr = dump.as_array().unwrap();
        assert_eq!(arr.len(), 5);
        assert!(arr
            .iter()
            .any(|o| o["type"] == "PipeWire:Interface:Link" && o["info"]["output-port-id"] == 101));
    }

    #[test]
    fn internal_wavecontroller_nodes_are_filtered_from_stream_events() {
        assert!(is_wavecontroller_internal_node("WaveController_personal_Sink"));
        assert!(is_wavecontroller_internal_node("output.WaveController_submix_spotify_personal"));
        assert!(is_wavecontroller_internal_node("wave_meter_spotify"));
        assert!(!is_wavecontroller_internal_node("spotify"));
        assert!(!is_wavecontroller_internal_node("Chromium"));
    }
}
