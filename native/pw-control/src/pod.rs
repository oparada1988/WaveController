use pipewire::spa::pod::deserialize::PodDeserializer;
use pipewire::spa::pod::{Pod, Value as SpaValue, ValueArray};
use pipewire::spa::sys;
use serde_json::{json, Map, Value};

fn spa_value_to_json(v: &SpaValue) -> Value {
    match v {
        SpaValue::None => Value::Null,
        SpaValue::Bool(b) => json!(b),
        SpaValue::Id(id) => json!(id.0),
        SpaValue::Int(i) => json!(i),
        SpaValue::Long(l) => json!(l),
        SpaValue::Float(f) => json!(f),
        SpaValue::Double(d) => json!(d),
        SpaValue::String(s) => json!(s),
        SpaValue::Bytes(b) => json!(b.len()),
        SpaValue::Rectangle(r) => json!({"width": r.width, "height": r.height}),
        SpaValue::Fraction(f) => json!({"num": f.num, "denom": f.denom}),
        SpaValue::Fd(fd) => json!(fd.0),
        SpaValue::ValueArray(arr) => match arr {
            ValueArray::None(_) => json!([]),
            ValueArray::Bool(v) => json!(v),
            ValueArray::Id(v) => json!(v.iter().map(|i| i.0).collect::<Vec<_>>()),
            ValueArray::Int(v) => json!(v),
            ValueArray::Long(v) => json!(v),
            ValueArray::Float(v) => json!(v),
            ValueArray::Double(v) => json!(v),
            ValueArray::Rectangle(v) => json!(v
                .iter()
                .map(|r| json!({"width": r.width, "height": r.height}))
                .collect::<Vec<_>>()),
            ValueArray::Fraction(v) => json!(v
                .iter()
                .map(|f| json!({"num": f.num, "denom": f.denom}))
                .collect::<Vec<_>>()),
            ValueArray::Fd(v) => json!(v.iter().map(|f| f.0).collect::<Vec<_>>()),
        },
        SpaValue::Struct(items) => json!(items.iter().map(spa_value_to_json).collect::<Vec<_>>()),
        SpaValue::Object(obj) => {
            let mut m = Map::new();
            for prop in &obj.properties {
                m.insert(prop.key.to_string(), spa_value_to_json(&prop.value));
            }
            Value::Object(m)
        }
        SpaValue::Choice(_) | SpaValue::Pointer(_, _) => Value::Null,
    }
}

/// Decodes a PipeWire `SPA_PARAM_Props` pod into a `pw-dump`-compatible JSON object
/// (exposing `mute`, `softMute`, `volume`, `channelVolumes`, `softVolumes`).
pub fn decode_props_pod(pod: &Pod) -> Option<Value> {
    let (_, val) = PodDeserializer::deserialize_any_from(pod.as_bytes()).ok()?;
    let SpaValue::Object(obj) = val else {
        return None;
    };
    let mut map = Map::new();
    for prop in &obj.properties {
        let key = prop.key;
        if key == sys::SPA_PROP_mute {
            map.insert("mute".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PROP_softMute {
            map.insert("softMute".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PROP_volume {
            map.insert("volume".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PROP_channelVolumes {
            map.insert("channelVolumes".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PROP_softVolumes {
            map.insert("softVolumes".into(), spa_value_to_json(&prop.value));
        }
    }
    if map.is_empty() {
        None
    } else {
        Some(Value::Object(map))
    }
}

/// Decodes a PipeWire `SPA_PARAM_Profile` or `SPA_PARAM_EnumProfile` pod into a
/// `pw-dump`-compatible JSON object (`index`, `name`, `description`, `priority`, `available`, `classes`).
pub fn decode_profile_pod(pod: &Pod) -> Option<Value> {
    let (_, val) = PodDeserializer::deserialize_any_from(pod.as_bytes()).ok()?;
    let SpaValue::Object(obj) = val else {
        return None;
    };
    let mut map = Map::new();
    for prop in &obj.properties {
        let key = prop.key;
        if key == sys::SPA_PARAM_PROFILE_index {
            map.insert("index".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PARAM_PROFILE_name {
            map.insert("name".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PARAM_PROFILE_description {
            map.insert("description".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PARAM_PROFILE_priority {
            map.insert("priority".into(), spa_value_to_json(&prop.value));
        } else if key == sys::SPA_PARAM_PROFILE_available {
            let avail_str = match prop.value {
                SpaValue::Id(id) if id.0 == sys::SPA_PARAM_AVAILABILITY_yes => "yes",
                SpaValue::Id(id) if id.0 == sys::SPA_PARAM_AVAILABILITY_no => "no",
                SpaValue::Id(_) => "unknown",
                _ => "unknown",
            };
            map.insert("available".into(), json!(avail_str));
        } else if key == sys::SPA_PARAM_PROFILE_classes {
            map.insert("classes".into(), spa_value_to_json(&prop.value));
        }
    }
    if map.is_empty() {
        None
    } else {
        Some(Value::Object(map))
    }
}
