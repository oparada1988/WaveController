"""
Native Rust DSP Insert Host Client (`wavecontroller-dsp-host`)
==============================================================
Manages per-channel crash-isolated `wavecontroller-dsp-host` PipeWire RT filter
processes over JSONL stdio, with:
  - Live zero-dropout chain configuration, master bypass, and parameter/intensity updates
  - Built-in broadcast vocal DSP + DeepFilterNet 3 + RNNoise + LV2 + VST3 + CLAP + LADSPA
  - Exact latency reporting (samples + ms) synchronized with PipeWire `SPA_PARAM_ProcessLatency`
  - Crash-isolated auto-bypass & plugin quarantine supervisor (a segfaulting third-party
    plugin can NEVER crash WaveController or drop your microphone permanently)
  - Isolated `--probe` helper for safe VST3/LV2/CLAP/LADSPA discovery and validation
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from wavecontroller.utils.logger import get_logger

log = get_logger("NativeDSPClient")


_DSP_BIN_CACHE_LOCK = threading.Lock()
_DSP_BIN_CACHE_KEY: Optional[tuple] = None
_DSP_BIN_CACHE_VAL: Optional[str] = None
_DSP_BIN_CACHE_TS: float = 0.0


def find_dsp_host_binary() -> Optional[str]:
    """Locates the compiled `wavecontroller-dsp-host` binary, or None if disabled/missing (cached 30s)."""
    global _DSP_BIN_CACHE_KEY, _DSP_BIN_CACHE_VAL, _DSP_BIN_CACHE_TS
    if os.environ.get("WAVECONTROLLER_DISABLE_NATIVE_DSP_HOST") == "1":
        return None

    override = os.environ.get("WAVECONTROLLER_DSP_HOST_BIN", "").strip()
    cache_key = (override, os.environ.get("PATH", ""))
    now = time.monotonic()
    with _DSP_BIN_CACHE_LOCK:
        if _DSP_BIN_CACHE_KEY == cache_key and (now - _DSP_BIN_CACHE_TS) < 30.0:
            if _DSP_BIN_CACHE_VAL is None or os.path.isfile(_DSP_BIN_CACHE_VAL):
                return _DSP_BIN_CACHE_VAL

    resolved: Optional[str] = None
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        resolved = override
    else:
        here = Path(__file__).resolve()
        app_root = here.parent.parent.parent.parent  # repo root or ~/.local/share/wavecontroller
        candidates = [
            app_root / "bin" / "wavecontroller-dsp-host",
            app_root / "native" / "dsp-host" / "target" / "release" / "wavecontroller-dsp-host",
            app_root / "native" / "dsp-host" / "target" / "debug" / "wavecontroller-dsp-host",
            Path.home() / ".local" / "share" / "wavecontroller" / "bin" / "wavecontroller-dsp-host",
            Path.home() / ".local" / "bin" / "wavecontroller-dsp-host",
            Path("/usr/lib/wavecontroller/wavecontroller-dsp-host"),
            Path("/usr/libexec/wavecontroller-dsp-host"),
        ]
        for p in candidates:
            if p.is_file() and os.access(p, os.X_OK):
                resolved = str(p)
                break
        if resolved is None:
            resolved = shutil.which("wavecontroller-dsp-host")

    with _DSP_BIN_CACHE_LOCK:
        _DSP_BIN_CACHE_KEY = cache_key
        _DSP_BIN_CACHE_VAL = resolved
        _DSP_BIN_CACHE_TS = now
    return resolved


def probe_plugin(
    fmt: str,
    path: str,
    plugin_uri: str = "",
    label: str = "",
    timeout: float = 4.0,
) -> Optional[Dict[str, Any]]:
    """
    Probes an external audio plugin (lv2/vst3/clap/ladspa) in a short-lived,
    crash-isolated subprocess so faulty third-party `.so` binaries can never crash
    WaveController during scanning or validation.
    """
    binary = find_dsp_host_binary()
    if not binary or not path:
        return None

    cmd = [binary, "--probe", fmt.lower(), path]
    if plugin_uri:
        cmd.extend(["--uri", plugin_uri])
    if label:
        cmd.extend(["--label", label])

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        out = (proc.stdout or "").strip()
        if out:
            for line in reversed(out.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        return json.loads(line)
                    except Exception:
                        pass
        if proc.returncode < 0:
            sig = -proc.returncode
            return {
                "ok": False,
                "format": fmt.upper(),
                "error": f"Plugin crashed during isolated probe (signal {sig})",
            }
        err = (proc.stderr or "").strip() or f"Probe exited with code {proc.returncode}"
        return {"ok": False, "format": fmt.upper(), "error": err}
    except subprocess.TimeoutExpired:
        return {"ok": False, "format": fmt.upper(), "error": "Plugin probe timed out"}
    except Exception as exc:
        return {"ok": False, "format": fmt.upper(), "error": str(exc)}


class _PendingCall:
    __slots__ = ("event", "ok", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.ok = False
        self.result: Any = None
        self.error: Optional[str] = None


class NativeChannelDSPClient:
    """
    Manages a single channel's crash-isolated `wavecontroller-dsp-host` PipeWire
    RT filter process with live telemetry, latency reporting, and automatic
    fault-quarantine recovery.
    """

    def __init__(
        self,
        channel_id: str,
        node_name: Optional[str] = None,
        sample_rate: int = 48_000,
        on_recovery_callback: Optional[Callable[[str], None]] = None,
        on_telemetry_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> None:
        self.channel_id = channel_id
        self.node_name = node_name or f"WaveController_fx_{channel_id}"
        self.sample_rate = sample_rate
        self.on_recovery_callback = on_recovery_callback
        self.on_telemetry_callback = on_telemetry_callback

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._stopping = False
        self._ready = threading.Event()
        self._next_id = 1
        self._pending: Dict[int, _PendingCall] = {}

        self._last_specs: List[Dict[str, Any]] = []
        self._quarantined: Dict[str, str] = {}  # {stage_id: reason}
        self._last_status: Dict[str, Any] = {
            "channel_id": channel_id,
            "node_name": self.node_name,
            "running": False,
            "master_bypass": False,
            "sample_rate": sample_rate,
            "total_latency_samples": 0,
            "total_latency_ms": 0.0,
            "stages": [],
        }

    @property
    def input_prefix(self) -> str:
        return f"{self.node_name}:input_"

    @property
    def output_prefix(self) -> str:
        return f"{self.node_name}:output_"

    @property
    def is_running(self) -> bool:
        with self._lock:
            return (
                self._proc is not None
                and self._proc.poll() is None
                and self._ready.is_set()
            )

    def get_quarantined_plugins(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._quarantined)

    def clear_quarantine(self, stage_id: Optional[str] = None) -> None:
        with self._lock:
            if stage_id is None:
                self._quarantined.clear()
            else:
                self._quarantined.pop(stage_id, None)

    def get_cached_status(self) -> Dict[str, Any]:
        with self._lock:
            st = dict(self._last_status)
            st["running"] = self.is_running
            st["quarantined"] = dict(self._quarantined)
            return st

    def start(self, stages: List[Dict[str, Any]], wait_ready_s: float = 3.0) -> bool:
        """Starts the native DSP host if needed and configures the active insert stages."""
        binary = find_dsp_host_binary()
        if not binary:
            return False

        with self._lock:
            self._last_specs = [dict(s) for s in stages]
            already_up = self.is_running

        if already_up:
            return self.configure_chain(stages) is not None

        if not self._spawn_process(binary, wait_ready_s=wait_ready_s):
            return False
        return self.configure_chain(stages) is not None

    def _spawn_process(self, binary: str, wait_ready_s: float = 3.0) -> bool:
        with self._lock:
            self._stopping = False
            self._ready.clear()
            if self._proc is not None and self._proc.poll() is None:
                self._terminate_proc_locked()

            try:
                proc = subprocess.Popen(
                    [
                        binary,
                        "--channel",
                        self.channel_id,
                        "--name",
                        self.node_name,
                        "--sample-rate",
                        str(self.sample_rate),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    preexec_fn=os.setsid if hasattr(os, "setsid") else None,
                )
            except Exception as exc:
                log.error(f"Failed to spawn native DSP host for '{self.channel_id}': {exc}")
                return False

            self._proc = proc

        threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            name=f"wc-dsp-read-{self.channel_id[:12]}",
            daemon=True,
        ).start()
        if proc.stderr is not None:
            threading.Thread(
                target=self._drain_stderr,
                args=(proc.stderr,),
                name=f"wc-dsp-err-{self.channel_id[:12]}",
                daemon=True,
            ).start()

        if not self._ready.wait(timeout=wait_ready_s):
            log.error(f"Native DSP host for '{self.channel_id}' did not emit ready event within {wait_ready_s}s.")
            self.stop()
            return False
        return True

    def _drain_stderr(self, stream) -> None:
        try:
            for line in stream:
                msg = line.strip()
                if msg:
                    log.warning(f"[NativeDSP:{self.channel_id}] {msg}")
        except Exception:
            pass

    def _reader_loop(self, proc: subprocess.Popen) -> None:
        try:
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
                    if ev == "ready":
                        self._ready.set()
                    elif ev == "status":
                        self._update_status(msg)
                    elif ev == "stage_fault":
                        st = msg.get("stage") or {}
                        sid = str(st.get("id") or "")
                        reason = str(st.get("fault_reason") or "Stage faulted; auto-bypassed")
                        if sid:
                            with self._lock:
                                self._quarantined[sid] = reason
                        log.warning(
                            f"[NativeDSP:{self.channel_id}] Auto-bypassed faulting stage '{sid}': {reason}"
                        )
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
            log.debug(f"[NativeDSP:{self.channel_id}] Reader loop ended: {exc}")
        finally:
            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=0.3)
                except Exception:
                    rc = -1
            with self._lock:
                is_current = self._proc is proc
                stopping = self._stopping
                if is_current:
                    self._proc = None
                    self._ready.clear()
                    self._last_status["running"] = False
            self._fail_all_pending(f"dsp host exited (code={rc})")

            # Crash-isolated auto-bypass recovery: if the native DSP host died unexpectedly
            # (e.g. SIGSEGV/SIGFPE inside a third-party VST3/LV2/CLAP plugin), quarantine
            # external plugin stages and immediately respawn with safe bypass so mic audio recovers!
            if is_current and not stopping:
                self._handle_unexpected_crash(rc)

    def _handle_unexpected_crash(self, returncode: int) -> None:
        sig_desc = f"signal {-returncode}" if returncode < 0 else f"exit code {returncode}"
        now = time.monotonic()
        with self._lock:
            recent = [t for t in getattr(self, "_crash_timestamps", []) if (now - t) < 30.0]
            recent.append(now)
            self._crash_timestamps = recent
            if len(recent) > 4:
                log.error(
                    f"[NativeDSP:{self.channel_id}] Host crashed {len(recent)} times within 30s "
                    f"({sig_desc}); halting auto-respawn to prevent crash loop."
                )
                return

        log.error(
            f"[NativeDSP:{self.channel_id}] Host process crashed ({sig_desc}); "
            "engaging crash-isolated auto-bypass recovery..."
        )
        with self._lock:
            specs = [dict(s) for s in self._last_specs]
            external_kinds = {"lv2", "vst3", "clap", "ladspa"}
            quarantined_any = False
            for sp in specs:
                if sp.get("kind", "").lower() in external_kinds and sp.get("enabled", True):
                    sid = str(sp.get("id", ""))
                    if sid and sid not in self._quarantined:
                        self._quarantined[sid] = f"Plugin crashed DSP host ({sig_desc}); auto-bypassed"
                        quarantined_any = True
                    sp["enabled"] = False
            # If no external plugin was active, bypass neural denoiser on crash fallback
            if not quarantined_any:
                for sp in specs:
                    if sp.get("kind", "").lower() in ("deepfilter", "rnnoise") and sp.get("enabled", True):
                        sid = str(sp.get("id", ""))
                        if sid:
                            self._quarantined[sid] = f"DSP engine crashed ({sig_desc}); auto-bypassed"
                        sp["enabled"] = False
            self._last_specs = specs

        binary = find_dsp_host_binary()
        if binary and self._spawn_process(binary, wait_ready_s=2.5):
            self.configure_chain(specs)
            log.info(
                f"[NativeDSP:{self.channel_id}] Recovered with crash-isolated bypass active "
                f"(quarantined={list(self._quarantined.keys())})."
            )
            if callable(self.on_recovery_callback):
                try:
                    self.on_recovery_callback(self.channel_id)
                except Exception:
                    pass

    def _update_status(self, status_dict: Dict[str, Any]) -> None:
        clean = {k: v for k, v in status_dict.items() if k != "event"}
        with self._lock:
            self._last_status.update(clean)
            for st in clean.get("stages") or []:
                if isinstance(st, dict) and st.get("faulted") and st.get("id"):
                    self._quarantined[str(st["id"])] = str(
                        st.get("fault_reason") or "Stage faulted; auto-bypassed"
                    )
            snapshot = dict(self._last_status)
            snapshot["quarantined"] = dict(self._quarantined)
        if callable(self.on_telemetry_callback):
            try:
                self.on_telemetry_callback(self.channel_id, snapshot)
            except Exception:
                pass

    def _fail_all_pending(self, reason: str) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for call in pending:
            call.ok = False
            call.error = reason
            call.event.set()

    def _raw_rpc(self, payload: Dict[str, Any], timeout: float = 5.0) -> Optional[Any]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                return None
            req_id = self._next_id
            self._next_id += 1
            call = _PendingCall()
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
            log.warning(f"[NativeDSP:{self.channel_id}] RPC timeout for cmd={payload.get('cmd')}")
            return None

        if not call.ok:
            log.debug(f"[NativeDSP:{self.channel_id}] RPC error cmd={payload.get('cmd')}: {call.error}")
            return None
        return call.result

    def configure_chain(self, stages: List[Dict[str, Any]], timeout: float = 8.0) -> Optional[Dict[str, Any]]:
        filtered: List[Dict[str, Any]] = []
        with self._lock:
            self._last_specs = [dict(s) for s in stages]
            quarantined = dict(self._quarantined)
        for sp in stages:
            item = dict(sp)
            if item.get("id") in quarantined:
                item["enabled"] = False
            filtered.append(item)

        res = self._raw_rpc({"cmd": "configure_chain", "stages": filtered}, timeout=timeout)
        if isinstance(res, dict):
            self._update_status(res)
            return res
        return None

    def set_bypass(self, bypassed: bool) -> Optional[Dict[str, Any]]:
        res = self._raw_rpc({"cmd": "set_bypass", "bypassed": bool(bypassed)}, timeout=2.0)
        if isinstance(res, dict):
            self._update_status(res)
            return res
        return None

    def set_stage_enabled(self, stage_id: str, enabled: bool) -> Optional[Dict[str, Any]]:
        res = self._raw_rpc(
            {"cmd": "set_stage_enabled", "stage_id": str(stage_id), "enabled": bool(enabled)},
            timeout=2.0,
        )
        if isinstance(res, dict):
            self._update_status(res)
            return res
        return None

    def set_stage_intensity(self, stage_id: str, intensity: float) -> bool:
        res = self._raw_rpc(
            {"cmd": "set_stage_intensity", "stage_id": str(stage_id), "intensity": float(intensity)},
            timeout=1.5,
        )
        return isinstance(res, dict) and bool(res.get("updated", False))

    def set_stage_param(self, stage_id: str, param: str, value: float) -> bool:
        res = self._raw_rpc(
            {
                "cmd": "set_stage_param",
                "stage_id": str(stage_id),
                "param": str(param),
                "value": float(value),
            },
            timeout=1.5,
        )
        return isinstance(res, dict) and bool(res.get("updated", False))

    def get_status(self, refresh: bool = False) -> Dict[str, Any]:
        if refresh and self.is_running:
            res = self._raw_rpc({"cmd": "get_status"}, timeout=1.5)
            if isinstance(res, dict):
                self._update_status(res)
        return self.get_cached_status()

    def _terminate_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                self._raw_rpc({"cmd": "shutdown"}, timeout=0.6)
            except Exception:
                pass
        with self._lock:
            self._terminate_proc_locked()
            self._ready.clear()
            self._last_status["running"] = False
        self._fail_all_pending("stopped")
