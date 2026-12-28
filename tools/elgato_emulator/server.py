"""
Unix Domain Socket RPC Server for the Standalone Elgato Hardware Emulator
=========================================================================
Listens on a local socket (default `/tmp/wavecontroller-emu.sock`) and serves
raw USB control transfers + simulated PipeWire device snapshots to any
sandboxed WaveController instance launched with `WAVECONTROLLER_EMU_SOCK`.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from typing import Any, Dict, Optional

from .protocol_sim import ElgatoProtocolSimulator

DEFAULT_EMU_SOCK = "/tmp/wavecontroller-emu.sock"


class ElgatoEmulatorServer:
    """Thread-safe newline-delimited JSON RPC server wrapping `ElgatoProtocolSimulator`."""

    def __init__(self, sim: ElgatoProtocolSimulator, sock_path: str = DEFAULT_EMU_SOCK):
        self.sim = sim
        self.sock_path = sock_path
        self._sock: Optional[socket.socket] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> str:
        if self._running:
            return self.sock_path
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.sock_path)
        srv.listen(16)
        srv.settimeout(0.5)
        self._sock = srv
        self._running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True, name="ElgatoEmuServer")
        self._thread.start()
        return self.sock_path

    def stop(self) -> None:
        self._running = False
        srv = self._sock
        self._sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass

    def _accept_loop(self) -> None:
        while self._running and self._sock is not None:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            with conn:
                conn.settimeout(2.0)
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > 1024 * 1024:
                        break
                if not buf.strip():
                    return
                req = json.loads(buf.decode("utf-8").splitlines()[0])
                resp = self._dispatch(req)
                conn.sendall((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
        except Exception:
            pass

    def _dispatch(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(req.get("cmd", ""))
        if cmd == "ping":
            return {"ok": True, "profile_key": self.sim.profile.key, "plugged": self.sim.plugged}

        if cmd == "open":
            vid = int(req.get("vid", 0))
            pid = int(req.get("pid", 0))
            matched = self.sim.matches_vid_pid(vid, pid)
            return {"ok": matched}

        if cmd == "close":
            return {"ok": True}

        if cmd == "reset":
            self.sim.simulate_usb_reset()
            return {"ok": True}

        if cmd == "control_transfer":
            rt = int(req.get("rt", 0))
            b_req = int(req.get("req", 0))
            wval = int(req.get("wvalue", 0))
            widx = int(req.get("windex", 0))
            length = int(req.get("length", 0))
            data = bytes.fromhex(str(req.get("data_hex", "") or ""))
            ret, out = self.sim.control_transfer(rt, b_req, wval, widx, length=length, data=data)
            return {"ok": ret >= 0, "ret": ret, "data_hex": out.hex()}

        if cmd == "get_pw_dump":
            return {"ok": True, "objects": self.sim.get_pw_dump_objects()}

        if cmd == "get_sim_peak":
            return {"ok": True, "peak": float(self.sim.sim_mic_peak)}

        if cmd == "get_state":
            return {"ok": True, "state": self.sim.get_decoded_state(input_idx=int(req.get("input_idx", 0) or 0))}

        if cmd == "select_model":
            ok = self.sim.select_model(
                str(req.get("profile_key", "")),
                fw_version=req.get("fw_version"),
                serial=req.get("serial"),
            )
            return {"ok": ok, "state": self.sim.get_decoded_state()}

        if cmd == "set_control":
            st = self.sim.set_control(
                str(req.get("control", "")),
                req.get("value"),
                input_idx=int(req.get("input_idx", 0) or 0),
            )
            return {"ok": True, "state": st}

        return {"ok": False, "error": f"Unknown command: {cmd}"}
