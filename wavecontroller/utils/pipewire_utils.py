"""
PipeWire Control Plane Facade & JSON Utility Helpers
====================================================
Native-first PipeWire graph access backed by `wavecontroller-pw-control`
(compiled Rust + libpipewire sidecar) with transparent fallback to the
standard PipeWire CLI tools (`pw-dump`, `pw-link`, `pw-cli`, `pw-metadata`)
whenever the native daemon is offline or disabled.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Set

_pw_dump_lock = threading.Lock()
_pw_dump_cache: List[Dict[str, Any]] = []
_pw_dump_cache_ts: float = 0.0
_PW_DUMP_TTL_S: float = 0.35

_pw_control_singleton = None


def _get_pw_control():
    """Lazily resolves the process-wide PwControlClient without circular imports."""
    global _pw_control_singleton
    if _pw_control_singleton is None:
        try:
            from wavecontroller.engine.pw_control_client import pw_control

            _pw_control_singleton = pw_control
        except Exception:
            return None
    return _pw_control_singleton


def _sanitize_pw_dump(data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes PipeWire dump object dictionaries to prevent NoneType attribute errors."""
    for obj in data:
        if isinstance(obj, dict):
            if not isinstance(obj.get("info"), dict):
                obj["info"] = {}
            if not isinstance(obj["info"].get("props"), dict):
                obj["info"]["props"] = {}
            if not isinstance(obj["info"].get("params"), dict):
                obj["info"]["params"] = {}
    return data


def invalidate_pw_dump_cache() -> None:
    """Invalidates the short-lived safe_pw_dump cache after graph mutations."""
    global _pw_dump_cache_ts
    with _pw_dump_lock:
        _pw_dump_cache_ts = 0.0


def safe_pw_dump(timeout: float = 3.0, force_refresh: bool = False) -> List[Dict[str, Any]]:
    """
    Returns a PipeWire graph snapshot in `pw-dump` JSON array format.
    Uses the native libpipewire sidecar when connected (~3 ms) and falls back
    to executing `pw-dump` with multi-document JSON recovery if offline.
    """
    global _pw_dump_cache, _pw_dump_cache_ts
    emu_sock = os.environ.get("WAVECONTROLLER_EMU_SOCK", "").strip()
    if emu_sock and os.environ.get("WAVECONTROLLER_EMU_SANDBOX") == "1":
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(emu_sock)
                s.sendall(b'{"cmd":"get_pw_dump"}\n')
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if buf.strip():
                    resp = json.loads(buf.decode("utf-8").splitlines()[0])
                    objs = resp.get("objects")
                    if isinstance(objs, list):
                        _sanitize_pw_dump(objs)
                        return objs
        except Exception:
            return []

    now = time.monotonic()
    if not force_refresh:
        with _pw_dump_lock:
            if _pw_dump_cache and (now - _pw_dump_cache_ts) < _PW_DUMP_TTL_S:
                return _pw_dump_cache

    # 1. Native fast path (zero subprocess forks)
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        try:
            native_data = ctrl.get_dump(timeout=timeout, sync=force_refresh)
            if isinstance(native_data, list):
                _sanitize_pw_dump(native_data)
                with _pw_dump_lock:
                    _pw_dump_cache = native_data
                    _pw_dump_cache_ts = time.monotonic()
                return native_data
        except Exception:
            pass

    # 2. Shell fallback path (`pw-dump`)
    try:
        raw = subprocess.check_output(
            ["pw-dump"], text=True, stderr=subprocess.DEVNULL, timeout=timeout
        ).strip()
        if not raw:
            return []

        data = None
        # Fast path: single clean JSON document
        try:
            data = json.loads(raw)
            if not isinstance(data, list):
                data = None
        except Exception:
            pass

        # Resilient path: iterate and parse JSON documents/arrays (handles Extra data)
        if data is None:
            decoder = json.JSONDecoder()
            raw_len = len(raw)
            first_bracket = raw.find("[")
            if first_bracket != -1:
                idx = first_bracket
                all_objs = []
                while idx < raw_len:
                    while idx < raw_len and raw[idx].isspace():
                        idx += 1
                    if idx >= raw_len or raw[idx] != "[":
                        break
                    try:
                        obj, next_idx = decoder.raw_decode(raw, idx=idx)
                        if isinstance(obj, list):
                            all_objs.extend(obj)
                        idx = next_idx
                    except Exception:
                        break
                if all_objs:
                    data = all_objs

        # Fallback path: slice from first [ to last ]
        if data is None:
            first_bracket = raw.find("[")
            end_bracket = raw.rfind("]")
            if first_bracket != -1 and end_bracket > first_bracket:
                try:
                    obj = json.loads(raw[first_bracket:end_bracket + 1])
                    if isinstance(obj, list):
                        data = obj
                except Exception:
                    pass

        if not isinstance(data, list):
            return []

        _sanitize_pw_dump(data)

        with _pw_dump_lock:
            _pw_dump_cache = data
            _pw_dump_cache_ts = time.monotonic()

        return data
    except Exception:
        with _pw_dump_lock:
            if _pw_dump_cache and (time.monotonic() - _pw_dump_cache_ts) < 2.0:
                return _pw_dump_cache
        return []


def pw_ping(timeout: float = 1.0) -> bool:
    """Checks whether the PipeWire daemon is reachable and responsive."""
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        if ctrl.ping(timeout=timeout):
            return True
    try:
        subprocess.check_output(
            ["pw-cli", "info", "0"], text=True, stderr=subprocess.DEVNULL, timeout=timeout
        )
        return True
    except Exception:
        return False


def pw_list_ports(
    direction: str = "all",
    with_ids: bool = False,
    timeout: float = 3.0,
) -> List[str]:
    """
    Lists PipeWire audio ports formatted identically to `pw-link -o/-i/-io`
    (or `-I -o/-i/-io` when `with_ids=True`).
    `direction` must be `"out"`, `"in"`, or `"all"`.
    """
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        res = ctrl.list_ports(direction=direction, with_ids=with_ids, timeout=timeout)
        if res is not None:
            return res

    flag = "-o" if direction == "out" else ("-i" if direction == "in" else "-io")
    try:
        raw = ""
        if with_ids:
            try:
                raw = subprocess.check_output(
                    ["pw-link", "-I", flag], text=True, stderr=subprocess.DEVNULL, timeout=timeout
                )
            except Exception:
                raw = ""
        if not raw:
            raw = subprocess.check_output(
                ["pw-link", flag], text=True, stderr=subprocess.DEVNULL, timeout=timeout
            )
        return [line.strip() for line in raw.splitlines() if line.strip()]
    except Exception:
        return []


def pw_list_links_map(timeout: float = 2.0) -> Dict[str, Set[str]]:
    """
    Returns `{source_port_key: set(dest_port_keys)}` indexed by numeric port ID,
    canonical `node:port` name, and `"id node:port"` (matching `pw-link -I -l`).
    """
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        res = ctrl.list_links_map(timeout=timeout)
        if res is not None:
            return res

    try:
        try:
            out = subprocess.check_output(
                ["pw-link", "-I", "-l"], text=True, stderr=subprocess.DEVNULL, timeout=timeout
            )
        except Exception:
            out = ""
        if not out:
            out = subprocess.check_output(
                ["pw-link", "-l"], text=True, stderr=subprocess.DEVNULL, timeout=timeout
            )
        links: Dict[str, Set[str]] = {}
        curr_id = None
        curr_name = None
        for line in out.splitlines():
            if not line:
                continue
            if not line.startswith(" ") or (
                "|->" not in line and "|<-" not in line and "->" not in line and "<-" not in line
            ):
                line_clean = line.strip()
                m_hdr = re.match(r"^(\d+)\s+(.+)$", line_clean)
                if m_hdr:
                    curr_id = m_hdr.group(1).strip()
                    curr_name = m_hdr.group(2).strip()
                    links.setdefault(curr_id, set())
                    links.setdefault(curr_name, set())
                    links.setdefault(f"{curr_id} {curr_name}", set())
                else:
                    curr_id = None
                    curr_name = line_clean
                    links.setdefault(curr_name, set())
            elif "|->" in line or "->" in line:
                m_tgt_id = re.search(r"\|\->\s*(\d+)\s+(.+)$", line)
                if m_tgt_id:
                    d_id = m_tgt_id.group(1).strip()
                    d_name = m_tgt_id.group(2).strip()
                    keys = [
                        k
                        for k in (curr_id, curr_name, f"{curr_id} {curr_name}" if curr_id else None)
                        if k
                    ]
                    for k in keys:
                        links.setdefault(k, set()).add(d_id)
                        links.setdefault(k, set()).add(d_name)
                        links.setdefault(k, set()).add(f"{d_id} {d_name}")
                else:
                    target = line.replace("|->", "").replace("->", "").strip()
                    if curr_name:
                        links.setdefault(curr_name, set()).add(target)
            elif "|<-" in line or "<-" in line:
                m_src_id = re.search(r"\|<-\s*(\d+)\s+(.+)$", line)
                if m_src_id:
                    s_id = m_src_id.group(1).strip()
                    s_name = m_src_id.group(2).strip()
                    keys = [
                        k
                        for k in (curr_id, curr_name, f"{curr_id} {curr_name}" if curr_id else None)
                        if k
                    ]
                    for k in keys:
                        links.setdefault(s_id, set()).add(k)
                        links.setdefault(s_name, set()).add(k)
                        links.setdefault(f"{s_id} {s_name}", set()).add(k)
                else:
                    src = line.replace("|<-", "").replace("<-", "").strip()
                    if curr_name:
                        links.setdefault(src, set()).add(curr_name)
        return links
    except Exception:
        return {}


def pw_list_incoming_links(with_ids: bool = True, timeout: float = 2.0) -> Dict[str, Set[str]]:
    """
    Returns `{dst_clean_name: set(src_entries)}` representing every incoming link
    into input ports (`|<-` in `pw-link -l`).
    When `with_ids=True`, each `src_entry` is `"src_id src_name"` if port IDs are available;
    when `with_ids=False`, each `src_entry` is `"src_name"`.
    """
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        links_map = ctrl.list_links_map(timeout=timeout)
        if links_map is not None:
            incoming: Dict[str, Set[str]] = {}
            for src_key, dests in links_map.items():
                parts = src_key.split(" ", 1)
                if len(parts) != 2 or not parts[0].isdigit() or ":" not in parts[1]:
                    continue
                src_entry = src_key if with_ids else parts[1]
                for dst_val in dests:
                    d_parts = dst_val.split(" ", 1)
                    if len(d_parts) != 2 or not d_parts[0].isdigit() or ":" not in d_parts[1]:
                        continue
                    dst_clean = d_parts[1]
                    incoming.setdefault(dst_clean, set()).add(src_entry)
            return incoming

    incoming = {}
    try:
        raw = ""
        if with_ids:
            try:
                raw = subprocess.check_output(
                    ["pw-link", "-I", "-l"], text=True, stderr=subprocess.DEVNULL, timeout=timeout
                )
            except Exception:
                raw = ""
        if not raw:
            raw = subprocess.check_output(
                ["pw-link", "-l"], text=True, stderr=subprocess.DEVNULL, timeout=timeout
            )
        current_dst = None
        for line in raw.splitlines():
            line_str = line.strip()
            if not line.startswith(" ") and ":" in line_str:
                current_dst = re.sub(r"^\d+\s+", "", line_str).strip()
            elif "|<-" in line_str and current_dst:
                raw_src = line_str.split("|<-", 1)[1].strip()
                src_entry = raw_src if with_ids else re.sub(r"^\d+\s+", "", raw_src).strip()
                incoming.setdefault(current_dst, set()).add(src_entry)
    except Exception:
        pass
    return incoming


def pw_link_ports(src: str, dst: str, timeout: float = 2.0) -> bool:
    """Idempotently links `src` -> `dst` via native libpipewire or `pw-link` fallback."""
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        res = ctrl.link_ports(str(src), str(dst), timeout=timeout)
        if res is not None:
            return bool(res)
    try:
        proc = subprocess.run(
            ["pw-link", str(src), str(dst)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        return proc.returncode == 0
    except Exception:
        return False


def pw_unlink_ports(src: str, dst: str, timeout: float = 2.0) -> bool:
    """Destroys link `src` -> `dst` via native libpipewire or `pw-link -d` fallback."""
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        res = ctrl.unlink_ports(str(src), str(dst), timeout=timeout)
        if res is not None:
            return bool(res)
    try:
        proc = subprocess.run(
            ["pw-link", "-d", str(src), str(dst)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        return proc.returncode == 0
    except Exception:
        return False


def pw_create_adapter_node(
    node_name: str,
    description: str,
    media_class: str,
    node_hidden: Optional[bool] = None,
    extra_props: Optional[Dict[str, str]] = None,
    timeout: float = 2.0,
) -> bool:
    """
    Creates a lingering `support.null-audio-sink` adapter node strictly matching
    WaveController_PipeWire_Node_Reference.txt (NO `node.always-process`, NO `node.passive`).
    """
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        res = ctrl.create_adapter_node(
            node_name=node_name,
            description=description,
            media_class=media_class,
            node_hidden=node_hidden,
            extra_props=extra_props,
            timeout=timeout,
        )
        if res is not None:
            invalidate_pw_dump_cache()
            return bool(res)

    parts = [
        "factory.name=support.null-audio-sink",
        f'node.name="{node_name}"',
        f'node.description="{description}"',
        f"media.class={media_class}",
    ]
    if node_hidden is not None:
        parts.append(f"node.hidden={'true' if node_hidden else 'false'}")
    if extra_props:
        for k, v in extra_props.items():
            if k in ("node.always-process", "node.passive"):
                continue
            parts.append(f'{k}="{v}"')
    parts.append("object.linger=true")
    cmd_arg = "{ " + " ".join(parts) + " }"
    try:
        proc = subprocess.run(
            ["pw-cli", "create-node", "adapter", cmd_arg],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if proc.returncode == 0:
            invalidate_pw_dump_cache()
            return True
    except Exception:
        pass
    return False


def pw_destroy_global(obj_id: Any, timeout: float = 2.0) -> bool:
    """Destroys a PipeWire global object by ID via native libpipewire or `pw-cli destroy`."""
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        try:
            gid = int(obj_id)
        except (TypeError, ValueError):
            return False
        res = ctrl.destroy_global(gid, timeout=timeout)
        if res is not None:
            invalidate_pw_dump_cache()
            return bool(res)
    try:
        proc = subprocess.run(
            ["pw-cli", "destroy", str(obj_id)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        if proc.returncode == 0:
            invalidate_pw_dump_cache()
            return True
    except Exception:
        pass
    return False


def pw_set_metadata(
    metadata_name: str,
    subject: Any,
    key: str,
    value: str,
    value_type: Optional[str] = None,
    timeout: float = 2.0,
) -> bool:
    """Sets a PipeWire metadata property via native libpipewire or `pw-metadata`."""
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        try:
            subj_int = int(subject)
        except (TypeError, ValueError):
            return False
        res = ctrl.set_metadata(
            metadata_name=metadata_name,
            subject=subj_int,
            key=key,
            value=value,
            value_type=value_type,
            timeout=timeout,
        )
        if res is not None:
            return bool(res)

    cmd = ["pw-metadata", "-n", str(metadata_name), str(subject), str(key), str(value)]
    if value_type:
        cmd.append(str(value_type))
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        return proc.returncode == 0
    except Exception:
        return False


def pw_delete_metadata(
    metadata_name: str,
    subject: Any,
    key: str,
    timeout: float = 2.0,
) -> bool:
    """Deletes a PipeWire metadata property via native libpipewire or `pw-metadata -d`."""
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        try:
            subj_int = int(subject)
        except (TypeError, ValueError):
            return False
        res = ctrl.delete_metadata(
            metadata_name=metadata_name,
            subject=subj_int,
            key=key,
            timeout=timeout,
        )
        if res is not None:
            return bool(res)

    try:
        proc = subprocess.run(
            ["pw-metadata", "-n", str(metadata_name), "-d", str(subject), str(key)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        return proc.returncode == 0
    except Exception:
        return False


def pw_get_metadata(
    metadata_name: str,
    subject: Any,
    key: str,
    timeout: float = 2.0,
) -> Optional[str]:
    """Reads a PipeWire metadata value via native libpipewire or `pw-metadata`."""
    ctrl = _get_pw_control()
    if ctrl is not None and ctrl.is_connected():
        try:
            subj_int = int(subject)
        except (TypeError, ValueError):
            return None
        return ctrl.get_metadata(
            metadata_name=metadata_name,
            subject=subj_int,
            key=key,
            timeout=timeout,
        )

    try:
        out = subprocess.check_output(
            ["pw-metadata", "-n", str(metadata_name), str(subject), str(key)],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        key_needle = f"key:'{key}'"
        for line in out.splitlines():
            if key_needle in line and "value:'" in line:
                return line.split("value:'", 1)[1].split("'", 1)[0]
    except Exception:
        pass
    return None
