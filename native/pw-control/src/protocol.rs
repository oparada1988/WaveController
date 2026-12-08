use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashMap;
use std::io::{self, Write};
use std::sync::{Arc, Mutex};

#[derive(Debug, Deserialize)]
pub struct Request {
    #[serde(default)]
    pub id: u64,
    pub cmd: String,
    #[serde(default)]
    pub direction: Option<String>,
    #[serde(default)]
    pub with_ids: bool,
    #[serde(default)]
    pub src: Option<String>,
    #[serde(default)]
    pub dst: Option<String>,
    #[serde(default)]
    pub node_name: Option<String>,
    #[serde(default)]
    pub description: Option<String>,
    #[serde(default)]
    pub media_class: Option<String>,
    #[serde(default)]
    pub node_hidden: Option<bool>,
    #[serde(default)]
    pub extra_props: Option<HashMap<String, String>>,
    #[serde(default)]
    pub global_id: Option<u32>,
    #[serde(default)]
    pub metadata_name: Option<String>,
    #[serde(default)]
    pub subject: Option<u32>,
    #[serde(default)]
    pub key: Option<String>,
    #[serde(default)]
    pub value: Option<String>,
    #[serde(default)]
    pub value_type: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct Response {
    pub id: u64,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct EventMsg {
    pub event: String,
    #[serde(flatten)]
    pub payload: Value,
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
        let Ok(line) = serde_json::to_string(resp) else {
            return;
        };
        let _g = self.lock.lock();
        let mut out = io::stdout().lock();
        let _ = writeln!(out, "{line}");
        let _ = out.flush();
    }

    pub fn send_event(&self, event: &str, payload: Value) {
        let msg = EventMsg {
            event: event.to_string(),
            payload,
        };
        let Ok(line) = serde_json::to_string(&msg) else {
            return;
        };
        let _g = self.lock.lock();
        let mut out = io::stdout().lock();
        let _ = writeln!(out, "{line}");
        let _ = out.flush();
    }
}
