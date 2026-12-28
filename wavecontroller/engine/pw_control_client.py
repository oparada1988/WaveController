"""
Native PipeWire Control Plane Client (`wavecontroller-pw-control`)
==================================================================
Bridges WaveController's Python audio engine to the compiled Rust/libpipewire
control-plane sidecar over newline-delimited JSONL on stdio.

When the native binary is running and ready:
  - `get_dump()` serves live in-memory PipeWire registry snapshots (~3 ms vs ~75 ms `pw-dump`)
  - `list_ports()` / `list_links_map()` serve live port/link maps (<0.2 ms vs `pw-link` forks)
  - `link_ports()` / `unlink_ports()` perform deterministic, idempotent native PipeWire links
  - `create_adapter_node()` / `destroy_global()` manage server-side `support.null-audio-sink` nodes
  - `set_metadata()` / `delete_metadata()` / `get_metadata()` drive PipeWire metadata natively
  - Real-time structured registry events replace `pw-mon` stdout regex parsing

When the native binary is unavailable (e.g. dev environment without Rust or temporary restart),
all helper methods transparently return `None` / fall back to existing `pw-*` CLI commands so
audio routing never breaks.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from wavecontroller.utils.logger import get_logger

log = get_logger("PwControlClient")


def _find_native_binary() -> Optional[str]:
    override = os.environ.get("WAVECONTROLLER_PW_CONTROL_BIN", "").strip()
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override

    here = Path(__file__).resolve()
    app_root = here.parent.parent.parent  # repo root or ~/.local/share/wavecontroller
    candidates = [
        app_root / "bin" / "wavecontroller-pw-control",
        app_root / "native" / "pw-control" / "target" / "release" / "wavecontroller-pw-control",
        app_root / "native" / "pw-control" / "target" / "debug" / "wavecontroller-pw-control",
        Path.home() / ".local" / "share" / "wavecontroller" / "bin" / "wavecontroller-pw-control",
        Path.home() / ".local" / "bin" / "wavecontroller-pw-control",
        Path("/usr/lib/wavecontroller/wavecontroller-pw-control"),
        Path("/usr/libexec/wavecontroller-pw-control"),
    ]
    for p in candidates:
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)

    which = shutil.which("wavecontroller-pw-control")
    if which:
        return which
    return None


class _PendingCall:
    __slots__ = ("event", "ok", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.ok = False
        self.result: Any = None
        self.error: Optional[str] = None


class PwControlClient:
    """Thread-safe persistent client for the native Rust `wavecontroller-pw-control` sidecar."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._running = False
        self._ready = threading.Event()
        self._next_id = 1
        self._pending: Dict[int, _PendingCall] = {}
        self._callbacks: List[Callable[[str, Dict[str, Any]], None]] = []
        self._supervisor_thread: Optional[threading.Thread] = None
        self._binary_path: Optional[str] = None

    def add_event_callback(self, fn: Callable[[str, Dict[str, Any]], None]) -> None:
        with self._lock:
            if fn not in self._callbacks:
                self._callbacks.append(fn)

    def remove_event_callback(self, fn: Callable[[str, Dict[str, Any]], None]) -> None:
        with self._lock:
            if fn in self._callbacks:
                self._callbacks.remove(fn)

    def start(self, wait_ready_s: float = 1.5) -> bool:
        """Starts the native control plane sidecar in the background. Returns True if ready."""
        if os.environ.get("WAVECONTROLLER_DISABLE_NATIVE_PW_CONTROL") == "1":
            return False

        with self._lock:
            if self._running:
                return self._ready.is_set()
            binary = _find_native_binary()
            if not binary:
                log.info(
                    "[WaveController.PwControl] Native binary not found; using pw-cli/pw-link/pw-mon fallback."
                )
                return False
            self._binary_path = binary
            self._running = True
            self._ready.clear()
            self._supervisor_thread = threading.Thread(
                target=self._supervisor_loop,
                name="wc-pw-control",
                daemon=True,
            )
            self._supervisor_thread.start()

        if wait_ready_s > 0:
            return self._ready.wait(timeout=wait_ready_s)
        return self._ready.is_set()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                self._raw_rpc({"cmd": "shutdown"}, timeout=0.6)
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._ready.clear()
        self._fail_all_pending("stopped")

    def is_connected(self) -> bool:
        proc = self._proc
        return (
            self._running
            and self._ready.is_set()
            and proc is not None
            and proc.poll() is None
        )

    def _fail_all_pending(self, reason: str) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for call in pending:
            call.ok = False
            call.error = reason
            call.event.set()

    def _dispatch_event(self, ev_name: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            cbs = list(self._callbacks)
        for cb in cbs:
            try:
                cb(ev_name, payload)
            except Exception as exc:
                log.debug(f"[WaveController.PwControl] Event callback error ({ev_name}): {exc}")

    def _supervisor_loop(self) -> None:
        backoff = 0.5
        while self._running:
            binary = self._binary_path or _find_native_binary()
            if not binary:
                time.sleep(2.0)
                continue
            proc = None
            try:
                proc = subprocess.Popen(
                    [binary],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                with self._lock:
                    self._proc = proc
                log.info(f"[WaveController.PwControl] Started native libpipewire daemon: {binary}")

                # Drain stderr asynchronously to WaveController debug log
                def _drain_stderr(stream):
                    try:
                        for err_line in stream:
                            msg = err_line.strip()
                            if msg:
                                log.warning(f"[WaveController.PwControl] {msg}")
                    except Exception:
                        pass

                if proc.stderr is not None:
                    threading.Thread(
                        target=_drain_stderr,
                        args=(proc.stderr,),
                        daemon=True,
                    ).start()

                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except Exception:
                        continue

                    if "event" in msg:
                        ev = str(msg.get("event") or "")
                        if ev in ("ready", "reconnected"):
                            backoff = 0.5
                            self._ready.set()
                        elif ev == "disconnected":
                            self._ready.clear()
                            self._fail_all_pending("pipewire disconnected")
                        self._dispatch_event(ev, msg)
                        continue

                    req_id = msg.get("id")
                    if isinstance(req_id, int):
                        with self._lock:
                            call = self._pending.pop(req_id, None)
                        if call is not None:
                            call.ok = bool(msg.get("ok", False))
                            call.result = msg.get("result")
                            call.error = msg.get("error")
                            call.event.set()
            except Exception as exc:
                log.warning(f"[WaveController.PwControl] Sidecar loop error: {exc}")
            finally:
                self._ready.clear()
                self._fail_all_pending("daemon exited")
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
                if proc is not None:
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=1.5)
                        except subprocess.TimeoutExpired:
                            try:
                                proc.kill()
                                proc.wait(timeout=0.5)
                            except Exception:
                                pass
                        except Exception:
                            pass
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except Exception:
                                pass

            if not self._running:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 5.0)

    def _raw_rpc(self, payload: Dict[str, Any], timeout: float = 2.0) -> Optional[Any]:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return None

        call = _PendingCall()
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = call

        req = dict(payload)
        req["id"] = req_id
        encoded = json.dumps(req, separators=(",", ":")) + "\n"
        try:
            with self._write_lock:
                proc.stdin.write(encoded)
                proc.stdin.flush()
        except Exception:
            with self._lock:
                self._pending.pop(req_id, None)
            return None

        if not call.event.wait(timeout=timeout):
            with self._lock:
                self._pending.pop(req_id, None)
            log.debug(f"[WaveController.PwControl] RPC timeout for cmd={payload.get('cmd')}")
            return None

        if not call.ok:
            log.debug(
                f"[WaveController.PwControl] RPC failed cmd={payload.get('cmd')}: {call.error}"
            )
            return None
        return call.result

    # ------------------------------------------------------------------
    # High-level PipeWire Control Operations
    # ------------------------------------------------------------------

    def ping(self, timeout: float = 1.0) -> bool:
        if not self.is_connected():
            return False
        res = self._raw_rpc({"cmd": "ping"}, timeout=timeout)
        return isinstance(res, dict) and bool(res.get("pong", False))

    def get_dump(self, timeout: float = 2.0, sync: bool = False) -> Optional[List[Dict[str, Any]]]:
        if not self.is_connected():
            return None
        res = self._raw_rpc({"cmd": "get_dump", "with_ids": bool(sync)}, timeout=timeout)
        if isinstance(res, list):
            return res
        return None

    def list_ports(
        self,
        direction: str = "all",
        with_ids: bool = False,
        timeout: float = 1.5,
    ) -> Optional[List[str]]:
        if not self.is_connected():
            return None
        res = self._raw_rpc(
            {"cmd": "list_ports", "direction": direction, "with_ids": bool(with_ids)},
            timeout=timeout,
        )
        if isinstance(res, list):
            return [str(p) for p in res]
        return None

    def list_links_map(self, timeout: float = 1.5) -> Optional[Dict[str, Set[str]]]:
        if not self.is_connected():
            return None
        res = self._raw_rpc({"cmd": "list_links"}, timeout=timeout)
        if isinstance(res, dict):
            return {str(k): set(str(x) for x in v) for k, v in res.items() if isinstance(v, list)}
        return None

    def link_ports(self, src: str, dst: str, timeout: float = 1.5) -> Optional[bool]:
        """Idempotently creates a native PipeWire link. Returns None if native daemon offline."""
        if not self.is_connected():
            return None
        res = self._raw_rpc({"cmd": "create_link", "src": str(src), "dst": str(dst)}, timeout=timeout)
        if isinstance(res, dict):
            return bool(res.get("linked", False))
        return False

    def unlink_ports(self, src: str, dst: str, timeout: float = 1.5) -> Optional[bool]:
        """Destroys a native PipeWire link. Returns None if native daemon offline."""
        if not self.is_connected():
            return None
        res = self._raw_rpc({"cmd": "destroy_link", "src": str(src), "dst": str(dst)}, timeout=timeout)
        if isinstance(res, dict):
            return bool(res.get("unlinked", False)) or bool(res.get("not_found", False))
        return False

    def create_adapter_node(
        self,
        node_name: str,
        description: str,
        media_class: str,
        node_hidden: Optional[bool] = None,
        extra_props: Optional[Dict[str, str]] = None,
        timeout: float = 2.0,
    ) -> Optional[bool]:
        if not self.is_connected():
            return None
        payload: Dict[str, Any] = {
            "cmd": "create_adapter_node",
            "node_name": str(node_name),
            "description": str(description),
            "media_class": str(media_class),
        }
        if node_hidden is not None:
            payload["node_hidden"] = bool(node_hidden)
        if extra_props:
            payload["extra_props"] = {str(k): str(v) for k, v in extra_props.items()}
        res = self._raw_rpc(payload, timeout=timeout)
        if isinstance(res, dict):
            return bool(res.get("created", False))
        return False

    def destroy_global(self, obj_id: int, timeout: float = 1.5) -> Optional[bool]:
        if not self.is_connected():
            return None
        try:
            gid = int(obj_id)
        except (TypeError, ValueError):
            return False
        res = self._raw_rpc({"cmd": "destroy_global", "global_id": gid}, timeout=timeout)
        if isinstance(res, dict):
            return bool(res.get("destroyed", False))
        return False

    def set_metadata(
        self,
        metadata_name: str,
        subject: int,
        key: str,
        value: str,
        value_type: Optional[str] = None,
        timeout: float = 1.5,
    ) -> Optional[bool]:
        if not self.is_connected():
            return None
        payload: Dict[str, Any] = {
            "cmd": "set_metadata",
            "metadata_name": str(metadata_name),
            "subject": int(subject),
            "key": str(key),
            "value": str(value),
        }
        if value_type:
            payload["value_type"] = str(value_type)
        res = self._raw_rpc(payload, timeout=timeout)
        if isinstance(res, dict):
            return bool(res.get("updated", False))
        return False

    def delete_metadata(
        self,
        metadata_name: str,
        subject: int,
        key: str,
        timeout: float = 1.5,
    ) -> Optional[bool]:
        if not self.is_connected():
            return None
        res = self._raw_rpc(
            {
                "cmd": "delete_metadata",
                "metadata_name": str(metadata_name),
                "subject": int(subject),
                "key": str(key),
            },
            timeout=timeout,
        )
        if isinstance(res, dict):
            return bool(res.get("deleted", False)) or bool(res.get("not_found", False))
        return False

    def get_metadata(
        self,
        metadata_name: str,
        subject: int,
        key: str,
        timeout: float = 1.0,
    ) -> Optional[str]:
        if not self.is_connected():
            return None
        res = self._raw_rpc(
            {
                "cmd": "get_metadata",
                "metadata_name": str(metadata_name),
                "subject": int(subject),
                "key": str(key),
            },
            timeout=timeout,
        )
        if isinstance(res, dict) and "value" in res:
            return str(res["value"])
        return None


# Process-wide singleton used across PipeWireManager, SubmixSinkManager, PeakMonitor, and pipewire_utils
pw_control = PwControlClient()
