"""
Register-Level Elgato Wave USB Protocol Simulator
=================================================
Emulates raw USB Endpoint 0 control-transfer registers and vendor blocks for all
9 Elgato Wave / Stream Deck + XLR Dock models without requiring physical hardware
or proprietary firmware blobs:

  - Gen 1 Class Control (`bmRequestType=0xA1/0x21`, `bRequest=0x85/0x05`, `wIndex=0x3303`):
      Wave XLR, Wave XLR Pro, XLR Dock, Wave:3, Wave:1, Wave Neo
  - MK.2 / Wave FX Vendor Control (`bmRequestType=0xC1/0x41`, `bRequest=0x01`,
    `wIndex=0x0203` for FW >= 1.0.15 or `0x0103` for FW 1.0.0):
      XLR Dock MK.2, Wave XLR MK.2, Wave:3 MK.2

WaveController's real `ElgatoWaveDevice` and `ElgatoWaveFxMk2Device` classes talk
to this simulator using genuine binary USB control transfers, exercising every
encoder, decoder, bitmask, wIndex probe, capability gate, and sync path.
"""

from __future__ import annotations

import json
import math
import os
import struct
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from wavecontroller.engine.elgato_wave import (
    BREQUEST_READ,
    BREQUEST_WRITE,
    ELGATO_PROFILES,
    ElgatoProfile,
    MK2_BLOCK_CROSSFADE,
    MK2_BLOCK_HP,
    MK2_BLOCK_IDENTITY,
    MK2_BLOCK_LED,
    MK2_BLOCK_METERS,
    MK2_BLOCK_SETTINGS,
    MK2_BLOCK_STATUS,
    MK2_CLIPGUARD_OFF_LEGACY,
    MK2_CROSSFADE_LEN,
    MK2_EQ_ENABLE_MASK,
    MK2_FLAG_COMPRESSOR,
    MK2_FLAG_EXPANDER,
    MK2_FLAG_LOW_CUT,
    MK2_FLAG_LOW_Z,
    MK2_FLAG_MUTE,
    MK2_FLAG_PHANTOM,
    MK2_FLAG_VOICE_TUNE,
    MK2_GAIN_LOCK_MASK,
    MK2_HP_LEN,
    MK2_IDENTITY_LEN,
    MK2_LED_FACTORY_DEFAULT_51,
    MK2_LED_FACTORY_DEFAULT_61,
    MK2_LED_LEN_FW100,
    MK2_LED_LEN_FW1015,
    MK2_LED_OFF_BRIGHTNESS,
    MK2_LED_OFF_BRIGHTNESS_EXTRA,
    MK2_LED_OFF_BRIGHTNESS_INNER,
    MK2_LED_OFF_BRIGHTNESS_OUTER_2,
    MK2_LED_OFF_DIAL_MODE,
    MK2_LIMITER_OFF_MASK,
    MK2_SETTINGS_LEN,
    RT_CLASS_IN,
    RT_CLASS_OUT,
    RT_VENDOR_IN,
    RT_VENDOR_OUT,
    VREQ_MK2,
    decode_mk2_dynamics,
    decode_mk2_eq,
    decode_mk2_led_block,
    encode_mk2_dynamics,
    encode_mk2_eq,
    encode_mk2_led_colors,
    mk2_brightness_pct_to_byte,
)

PROFILES_BY_KEY: Dict[str, ElgatoProfile] = {p.key: p for p in ELGATO_PROFILES}

LIBUSB_ERROR_IO = -1
LIBUSB_ERROR_NO_DEVICE = -4
LIBUSB_ERROR_PIPE = -9

DEFAULT_SERIALS: Dict[str, str] = {
    "xlr_dock_mk2": "EMU-XDM2-0001",
    "wave_xlr_mk2": "EMU-WXM2-0002",
    "wave_xlr_pro": "EMU-WXPR-0003",
    "wave_xlr": "EMU-WXLR-0004",
    "xlr_dock": "EMU-XDCK-0005",
    "wave3_mk2": "EMU-WV3M-0006",
    "wave3": "EMU-WAV3-0007",
    "wave1": "EMU-WAV1-0008",
    "wave_neo": "EMU-WNEO-0009",
}

DEFAULT_FIRMWARES: Dict[str, Tuple[int, int, int]] = {
    "xlr_dock_mk2": (1, 0, 15),
    "wave_xlr_mk2": (1, 0, 15),
    "wave_xlr_pro": (1, 0, 15),
    "wave3_mk2": (1, 0, 15),
    "wave_xlr": (1, 3, 2),
    "xlr_dock": (1, 1, 0),
    "wave3": (1, 2, 2),
    "wave1": (1, 2, 2),
    "wave_neo": (1, 0, 4),
}


def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    h = str(hex_color or "#FFFFFF").lstrip("#")
    if len(h) != 6:
        return 255, 255, 255
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return 255, 255, 255


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, int(r))):02X}{max(0, min(255, int(g))):02X}{max(0, min(255, int(b))):02X}"


class ElgatoProtocolSimulator:
    """
    Stateful USB register/block simulator for all 9 Elgato Wave models.
    Thread-safe: accessed concurrently by the Unix-socket RPC server and GTK4 UI.
    """

    def __init__(self, profile_key: str = "wave3_mk2", fw_version: Optional[str] = None):
        self._lock = threading.RLock()
        self.plugged: bool = True
        self.profile: ElgatoProfile = PROFILES_BY_KEY.get(profile_key, ELGATO_PROFILES[0])
        self.fw_tuple: Tuple[int, int, int] = DEFAULT_FIRMWARES.get(self.profile.key, (1, 0, 15))
        if fw_version:
            self.fw_tuple = self._parse_fw_tuple(fw_version, self.fw_tuple)
        self.serial: str = DEFAULT_SERIALS.get(self.profile.key, "EMU-ELGATO-0001")
        self.sim_mic_peak: float = 0.0
        self.traffic_log: deque = deque(maxlen=250)
        self._change_listeners: List[Any] = []

        # Raw USB register banks
        self._gen1_config = bytearray()
        self._gen1_devinfo = bytearray()
        self._gen1_meter = bytearray()
        self._mk2_blocks: Dict[int, bytearray] = {}

        # Track whether Gen 1 device has volatile state reset on unplug
        self._init_banks_for_profile()

    @staticmethod
    def _parse_fw_tuple(fw_str: str, fallback: Tuple[int, int, int]) -> Tuple[int, int, int]:
        parts = [p for p in str(fw_str or "").strip().lstrip("v").split(".") if p.isdigit()]
        if len(parts) >= 3:
            return (int(parts[0]), int(parts[1]), int(parts[2]))
        return fallback

    def add_listener(self, cb) -> None:
        with self._lock:
            if cb not in self._change_listeners:
                self._change_listeners.append(cb)

    def _notify_listeners(self) -> None:
        with self._lock:
            cbs = list(self._change_listeners)
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def _record_traffic(self, direction: str, rt: int, req: int, wvalue: int, windex: int, data: bytes, ret: int) -> None:
        preview = data[:24].hex(" ").upper()
        if len(data) > 24:
            preview += f" … (+{len(data) - 24}B)"
        self.traffic_log.append({
            "ts": time.strftime("%H:%M:%S"),
            "dir": direction,
            "rt": f"0x{rt:02X}",
            "req": f"0x{req:02X}",
            "wvalue": f"0x{wvalue:04X}",
            "windex": f"0x{windex:04X}",
            "len": len(data),
            "ret": ret,
            "hex": preview,
        })

    def _active_mk2_windex(self) -> int:
        # Firmware >= 1.0.15 exposes control bank on 0x0203; legacy 1.0.0 uses 0x0103
        return 0x0203 if self.fw_tuple >= (1, 0, 15) else 0x0103

    def _mk2_limiter_mode(self) -> bool:
        return self.fw_tuple >= (1, 0, 15)

    def _mk2_low_cut_flag(self) -> int:
        if self.profile.off_phantom is None and self.profile.off_low_cut is not None:
            return MK2_FLAG_PHANTOM  # Wave:3 MK.2 uses bit 0x02 for low-cut
        return MK2_FLAG_LOW_CUT

    def _mk2_settings_block_id(self, input_idx: int = 0) -> int:
        idx = max(0, int(input_idx or 0))
        if idx > 0 and idx < int(getattr(self.profile, "input_channels", 1)):
            return MK2_BLOCK_SETTINGS + (idx << 4)
        return MK2_BLOCK_SETTINGS

    def _build_default_mk2_settings_block(self, default_gain: int) -> bytearray:
        p = self.profile
        settings = bytearray(MK2_SETTINGS_LEN)
        settings[0] = max(0, min(int(p.gain_max_db), default_gain))
        # Default: unmuted, low-cut ON, ClipGuard ON (bit cleared!)
        settings[1] = self._mk2_low_cut_flag()
        settings[2] = 0x00  # Clipguard ON, EQ OFF, Gain Lock OFF
        settings[10] = 35   # Voice tune strength default
        encode_mk2_dynamics(
            settings,
            expander={"threshold_db": -44, "ratio": 2.0, "attack_ms": 10, "release_ms": 200, "range_db": 24},
            compressor={"threshold_db": -12, "ratio": 4, "attack_ms": 10, "release_ms": 100, "makeup_db": 6},
        )
        encode_mk2_eq(
            settings,
            enabled=False,
            bands=[
                {"index": 0, "enabled": True, "type": 0, "gain_db": 0.0, "freq_hz": 60, "q": 0.70},
                {"index": 1, "enabled": True, "type": 1, "gain_db": 0.0, "freq_hz": 200, "q": 1.00},
                {"index": 2, "enabled": True, "type": 2, "gain_db": 0.0, "freq_hz": 1000, "q": 1.00},
                {"index": 3, "enabled": True, "type": 4, "gain_db": 0.0, "freq_hz": 8000, "q": 0.70},
            ],
        )
        return settings

    def _init_banks_for_profile(self) -> None:
        p = self.profile
        default_gain = min(int(round(p.gain_max_db * 0.55)), int(p.gain_max_db))

        if p.protocol == "mk2_wavefx":
            # Block 0x0000: Identity (117 bytes)
            ident = bytearray(MK2_IDENTITY_LEN)
            ident[0] = 2
            ident[1] = 5
            ident[5], ident[6], ident[7] = self.fw_tuple
            ser_bytes = self.serial.encode("ascii", errors="ignore")[:16]
            ident[35:35 + len(ser_bytes)] = ser_bytes

            # Block 0x0001: Crossfade (6 bytes, byte 0: 0=Mic .. 200=PC -> 100 = 50%)
            xfade = bytearray(MK2_CROSSFADE_LEN)
            xfade[0] = 100

            # Block 0x0002: Meters (21 bytes)
            meters = bytearray(max(21, p.meter_len))

            # Block 0x0004 (+ 0x0014 for dual-XLR Wave XLR Pro): Settings + Wave FX DSP (38 bytes per XLR input)
            settings = self._build_default_mk2_settings_block(default_gain)

            # Block 0x0005: HP volume (byte 0: -raw/4 dB -> 70% = -18 dB = 72) & Low-Z (byte 1 bit 0x02)
            hp = bytearray(MK2_HP_LEN)
            hp_db = (70.0 / 100.0 * 60.0) - 60.0
            hp[0] = max(0, min(240, int(round(-hp_db * 4.0))))
            hp[1] = 0x00

            # Block 0x0006: Status
            status = bytearray(8)

            self._mk2_blocks = {
                MK2_BLOCK_IDENTITY: ident,
                MK2_BLOCK_CROSSFADE: xfade,
                MK2_BLOCK_METERS: meters,
                MK2_BLOCK_SETTINGS: settings,
                MK2_BLOCK_HP: hp,
                MK2_BLOCK_STATUS: status,
            }
            if p.off_rgb_ring is not None:
                self._mk2_blocks[MK2_BLOCK_LED] = bytearray(
                    MK2_LED_FACTORY_DEFAULT_61 if self._mk2_limiter_mode() else MK2_LED_FACTORY_DEFAULT_51
                )
            for ch_idx in range(1, max(1, int(getattr(p, "input_channels", 1)))):
                self._mk2_blocks[self._mk2_settings_block_id(ch_idx)] = self._build_default_mk2_settings_block(default_gain)
            self._gen1_config = bytearray()
            self._gen1_devinfo = bytearray()
            self._gen1_meter = bytearray()
        else:
            # Gen 1 Class Control registers
            cfg = bytearray(p.config_len)
            raw_gain = int(round(default_gain * p.gain_scale))
            struct.pack_into("<h", cfg, p.off_gain, raw_gain)
            cfg[p.off_mute] = 0x00
            if p.off_phantom is not None:
                cfg[p.off_phantom] = 0x00
            if p.off_clipguard is not None:
                cfg[p.off_clipguard] = 0x01
            if p.off_low_cut is not None:
                cfg[p.off_low_cut] = 0x01  # 80Hz
            hp_db = (70.0 / 100.0 * 60.0) - 60.0
            raw_hp = int(round(hp_db * p.hp_scale))
            struct.pack_into(p.hp_fmt, cfg, p.off_hp_vol, raw_hp)
            if p.off_monitor_mix is not None:
                # 50% PC -> hw_pct = 50 -> 50 << 8
                struct.pack_into("<H", cfg, p.off_monitor_mix, 50 << 8)
            if p.off_vol_select is not None and p.vol_select_map:
                first_sel = next(iter(p.vol_select_map.keys()))
                cfg[p.off_vol_select] = first_sel
            if p.off_low_z is not None:
                cfg[p.off_low_z] = 0x00
            if p.off_rgb_mute is not None and len(cfg) >= p.off_rgb_mute + 3:
                cfg[p.off_rgb_mute:p.off_rgb_mute + 3] = bytes([255, 0, 0])
            if p.off_rgb_ring is not None and len(cfg) >= p.off_rgb_ring + 3:
                cfg[p.off_rgb_ring:p.off_rgb_ring + 3] = bytes([255, 255, 255])

            devinfo = bytearray(p.devinfo_len)
            devinfo[p.devinfo_api[0]] = 1
            devinfo[p.devinfo_api[1]] = 2
            devinfo[p.devinfo_fw[0]], devinfo[p.devinfo_fw[1]], devinfo[p.devinfo_fw[2]] = self.fw_tuple
            s_start, s_end = p.devinfo_serial
            ser_bytes = self.serial.encode("ascii", errors="ignore")[: max(0, s_end - s_start)]
            devinfo[s_start:s_start + len(ser_bytes)] = ser_bytes

            self._gen1_config = cfg
            self._gen1_devinfo = devinfo
            self._gen1_meter = bytearray(p.meter_len)
            self._mk2_blocks = {}

    # ------------------------------------------------------------------
    # Model / Lifecycle Operations
    # ------------------------------------------------------------------

    def select_model(
        self,
        profile_key: str,
        fw_version: Optional[str] = None,
        serial: Optional[str] = None,
    ) -> bool:
        prof = PROFILES_BY_KEY.get(str(profile_key))
        if prof is None:
            return False
        with self._lock:
            self.profile = prof
            default_fw = DEFAULT_FIRMWARES.get(prof.key, (1, 0, 15))
            self.fw_tuple = self._parse_fw_tuple(fw_version, default_fw) if fw_version else default_fw
            self.serial = serial or DEFAULT_SERIALS.get(prof.key, f"EMU-{prof.key.upper()}")
            self._init_banks_for_profile()
            self.traffic_log.clear()
        self._notify_listeners()
        return True

    def set_firmware_version(self, fw_version: str) -> None:
        with self._lock:
            self.fw_tuple = self._parse_fw_tuple(fw_version, self.fw_tuple)
            if self.profile.protocol == "mk2_wavefx":
                ident = self._mk2_blocks.get(MK2_BLOCK_IDENTITY)
                if ident and len(ident) >= 8:
                    ident[5], ident[6], ident[7] = self.fw_tuple
                if self.profile.off_rgb_ring is not None and MK2_BLOCK_LED in self._mk2_blocks:
                    want_len = MK2_LED_LEN_FW1015 if self._mk2_limiter_mode() else MK2_LED_LEN_FW100
                    cur = self._mk2_blocks[MK2_BLOCK_LED]
                    if len(cur) < want_len:
                        cur.extend(MK2_LED_FACTORY_DEFAULT_61[len(cur):want_len])
                    elif len(cur) > want_len:
                        self._mk2_blocks[MK2_BLOCK_LED] = bytearray(cur[:want_len])
            else:
                if len(self._gen1_devinfo) > max(self.profile.devinfo_fw):
                    a, b, c = self.profile.devinfo_fw
                    self._gen1_devinfo[a], self._gen1_devinfo[b], self._gen1_devinfo[c] = self.fw_tuple
        self._notify_listeners()

    def set_plugged(self, plugged: bool) -> None:
        with self._lock:
            was_plugged = self.plugged
            self.plugged = bool(plugged)
            # Gen 1 hardware loses volatile settings on USB power cycle; MK.2 retains flash!
            if self.plugged and not was_plugged and not self.profile.retains_settings:
                self._init_banks_for_profile()
        self._notify_listeners()

    def simulate_usb_reset(self) -> None:
        with self._lock:
            if not self.profile.retains_settings:
                self._init_banks_for_profile()
            self._record_traffic("RST", 0, 0, 0, 0, b"", 0)
        self._notify_listeners()

    def matches_vid_pid(self, vid: int, pid: int) -> bool:
        with self._lock:
            return self.plugged and int(vid) == self.profile.vid and int(pid) == self.profile.pid

    # ------------------------------------------------------------------
    # Raw USB Control Transfer Emulation (Endpoint 0)
    # ------------------------------------------------------------------

    def control_transfer(
        self,
        rt: int,
        req: int,
        wvalue: int,
        windex: int,
        length: int = 0,
        data: bytes = b"",
    ) -> Tuple[int, bytes]:
        """Executes a raw USB control transfer against the simulated register banks."""
        with self._lock:
            if not self.plugged:
                self._record_traffic("ERR", rt, req, wvalue, windex, b"", LIBUSB_ERROR_NO_DEVICE)
                return LIBUSB_ERROR_NO_DEVICE, b""

            if self.profile.protocol == "mk2_wavefx":
                return self._handle_mk2_transfer(rt, req, wvalue, windex, length, data)
            return self._handle_gen1_transfer(rt, req, wvalue, windex, length, data)

    def _handle_gen1_transfer(
        self,
        rt: int,
        req: int,
        wvalue: int,
        windex: int,
        length: int,
        data: bytes,
    ) -> Tuple[int, bytes]:
        if windex != self.profile.windex:
            self._record_traffic("STALL", rt, req, wvalue, windex, b"", LIBUSB_ERROR_PIPE)
            return LIBUSB_ERROR_PIPE, b""

        if rt == RT_CLASS_IN and req == BREQUEST_READ:
            if wvalue == self.profile.wvalue_config:
                out = bytes(self._gen1_config[:length])
            elif wvalue == self.profile.wvalue_devinfo:
                out = bytes(self._gen1_devinfo[:length])
            elif wvalue == self.profile.wvalue_meter:
                # Populate live synthetic meter amplitude in bytes 0..1
                raw_m = int(max(0.0, min(1.0, self.sim_mic_peak)) * 0x7FFF)
                if len(self._gen1_meter) >= 2:
                    struct.pack_into("<H", self._gen1_meter, 0, raw_m)
                out = bytes(self._gen1_meter[:length])
            else:
                self._record_traffic("STALL", rt, req, wvalue, windex, b"", LIBUSB_ERROR_PIPE)
                return LIBUSB_ERROR_PIPE, b""
            self._record_traffic("IN", rt, req, wvalue, windex, out, len(out))
            return len(out), out

        if rt == RT_CLASS_OUT and req == BREQUEST_WRITE:
            if wvalue == self.profile.wvalue_config:
                n = min(len(data), len(self._gen1_config))
                self._gen1_config[:n] = data[:n]
                self._record_traffic("OUT", rt, req, wvalue, windex, data[:n], n)
                self._notify_listeners()
                return n, b""
            self._record_traffic("STALL", rt, req, wvalue, windex, data, LIBUSB_ERROR_PIPE)
            return LIBUSB_ERROR_PIPE, b""

        self._record_traffic("STALL", rt, req, wvalue, windex, data, LIBUSB_ERROR_PIPE)
        return LIBUSB_ERROR_PIPE, b""

    def _handle_mk2_transfer(
        self,
        rt: int,
        req: int,
        wvalue: int,
        windex: int,
        length: int,
        data: bytes,
    ) -> Tuple[int, bytes]:
        if req != VREQ_MK2 or windex != self._active_mk2_windex():
            self._record_traffic("STALL", rt, req, wvalue, windex, b"", LIBUSB_ERROR_PIPE)
            return LIBUSB_ERROR_PIPE, b""

        if rt == RT_VENDOR_IN:
            blk = self._mk2_blocks.get(wvalue)
            if blk is None:
                self._record_traffic("STALL", rt, req, wvalue, windex, b"", LIBUSB_ERROR_PIPE)
                return LIBUSB_ERROR_PIPE, b""
            out = bytes(blk[:length])
            self._record_traffic("IN", rt, req, wvalue, windex, out, len(out))
            return len(out), out

        if rt == RT_VENDOR_OUT:
            blk = self._mk2_blocks.get(wvalue)
            if blk is None or wvalue == MK2_BLOCK_IDENTITY:
                self._record_traffic("STALL", rt, req, wvalue, windex, data, LIBUSB_ERROR_PIPE)
                return LIBUSB_ERROR_PIPE, b""
            n = min(len(data), len(blk))
            blk[:n] = data[:n]
            self._record_traffic("OUT", rt, req, wvalue, windex, data[:n], n)
            self._notify_listeners()
            return n, b""

        self._record_traffic("STALL", rt, req, wvalue, windex, data, LIBUSB_ERROR_PIPE)
        return LIBUSB_ERROR_PIPE, b""

    # ------------------------------------------------------------------
    # Physical Front-Panel Control Manipulation (Simulator UI -> Registers)
    # ------------------------------------------------------------------

    def set_control(self, control: str, value: Any, input_idx: int = 0) -> Dict[str, Any]:
        """Simulates physical hardware interaction (dial rotation, button press, DSP toggle)."""
        with self._lock:
            p = self.profile
            if control == "plugged":
                self.set_plugged(bool(value))
                return self.get_decoded_state(input_idx=input_idx)
            if control == "sim_mic_peak":
                self.sim_mic_peak = max(0.0, min(1.0, float(value)))
                return self.get_decoded_state(input_idx=input_idx)

            if p.protocol == "mk2_wavefx":
                blk_id = self._mk2_settings_block_id(input_idx)
                s = self._mk2_blocks[blk_id]
                hp = self._mk2_blocks[MK2_BLOCK_HP]
                xf = self._mk2_blocks[MK2_BLOCK_CROSSFADE]
                if control == "gain_db":
                    s[0] = max(0, min(int(p.gain_max_db), int(round(float(value)))))
                elif control == "mute":
                    s[1] = (s[1] | MK2_FLAG_MUTE) if value else (s[1] & ~MK2_FLAG_MUTE)
                elif control == "phantom_power" and p.off_phantom is not None:
                    s[1] = (s[1] | MK2_FLAG_PHANTOM) if value else (s[1] & ~MK2_FLAG_PHANTOM)
                elif control == "low_cut" and p.off_low_cut is not None:
                    flag = self._mk2_low_cut_flag()
                    on = str(value).strip().lower() not in ("off", "0", "false", "")
                    s[1] = (s[1] | flag) if on else (s[1] & ~flag)
                elif control == "clipguard" and p.off_clipguard is not None:
                    mask = MK2_LIMITER_OFF_MASK if self._mk2_limiter_mode() else MK2_CLIPGUARD_OFF_LEGACY
                    s[2] = (s[2] & ~mask) if value else (s[2] | mask)
                elif control == "expander":
                    s[1] = (s[1] | MK2_FLAG_EXPANDER) if value else (s[1] & ~MK2_FLAG_EXPANDER)
                elif control == "voice_tune":
                    s[1] = (s[1] | MK2_FLAG_VOICE_TUNE) if value else (s[1] & ~MK2_FLAG_VOICE_TUNE)
                elif control == "voice_tune_strength":
                    s[10] = max(0, min(100, int(round(float(value)))))
                elif control == "compressor":
                    s[1] = (s[1] | MK2_FLAG_COMPRESSOR) if value else (s[1] & ~MK2_FLAG_COMPRESSOR)
                elif control == "hw_eq_enabled":
                    s[2] = (s[2] | MK2_EQ_ENABLE_MASK) if value else (s[2] & ~MK2_EQ_ENABLE_MASK)
                elif control == "hp_volume_pct":
                    pct = max(0, min(100, int(round(float(value)))))
                    db = (pct / 100.0 * 60.0) - 60.0
                    hp[0] = max(0, min(240, int(round(-db * 4.0))))
                elif control == "low_impedance" and p.off_low_z is not None:
                    hp[1] = (hp[1] | MK2_FLAG_LOW_Z) if value else (hp[1] & ~MK2_FLAG_LOW_Z)
                elif control == "monitor_mix_pct":
                    pct = max(0, min(100, int(round(float(value)))))
                    xf[0] = max(0, min(200, int(round(pct * 2.0))))
                elif control == "dial_mode" and MK2_BLOCK_LED in self._mk2_blocks:
                    led_blk = self._mk2_blocks[MK2_BLOCK_LED]
                    if len(led_blk) >= MK2_LED_LEN_FW1015:
                        rev = {v: k for k, v in p.vol_select_map.items()}
                        if str(value) in rev:
                            led_blk[MK2_LED_OFF_DIAL_MODE] = rev[str(value)]
                elif control == "led_brightness_pct" and MK2_BLOCK_LED in self._mk2_blocks:
                    raw_b = mk2_brightness_pct_to_byte(int(round(float(value))))
                    self._mk2_blocks[MK2_BLOCK_LED][MK2_LED_OFF_BRIGHTNESS] = raw_b
                    self._mk2_blocks[MK2_BLOCK_LED][MK2_LED_OFF_BRIGHTNESS_OUTER_2] = raw_b
                elif control == "led_inner_brightness_pct" and MK2_BLOCK_LED in self._mk2_blocks:
                    raw_b = mk2_brightness_pct_to_byte(int(round(float(value))))
                    led_blk = self._mk2_blocks[MK2_BLOCK_LED]
                    led_blk[MK2_LED_OFF_BRIGHTNESS_INNER] = raw_b
                    if len(led_blk) >= MK2_LED_LEN_FW1015:
                        led_blk[MK2_LED_OFF_BRIGHTNESS_EXTRA] = raw_b
                elif control == "ring_color" and MK2_BLOCK_LED in self._mk2_blocks:
                    led_blk = self._mk2_blocks[MK2_BLOCK_LED]
                    decoded = decode_mk2_led_block(bytes(led_blk), p.vol_select_map)
                    active_mode = decoded.get("dial_mode", "gain")
                    encode_mk2_led_colors(led_blk, {active_mode: str(value)})
            else:
                c = self._gen1_config
                if control == "gain_db":
                    db = max(0.0, min(float(p.gain_max_db), float(value)))
                    struct.pack_into("<h", c, p.off_gain, int(round(db * p.gain_scale)))
                elif control == "mute":
                    c[p.off_mute] = 0x01 if value else 0x00
                elif control == "phantom_power" and p.off_phantom is not None:
                    c[p.off_phantom] = 0x01 if value else 0x00
                elif control == "clipguard" and p.off_clipguard is not None:
                    c[p.off_clipguard] = 0x01 if value else 0x00
                elif control == "low_cut" and p.off_low_cut is not None:
                    s_val = str(value).strip().lower()
                    c[p.off_low_cut] = 0 if s_val in ("off", "0", "false", "") else (2 if "120" in s_val else 1)
                elif control == "hp_volume_pct":
                    pct = max(0, min(100, int(round(float(value)))))
                    db = (pct / 100.0 * 60.0) - 60.0
                    struct.pack_into(p.hp_fmt, c, p.off_hp_vol, int(round(db * p.hp_scale)))
                elif control == "monitor_mix_pct" and p.off_monitor_mix is not None:
                    pct = max(0, min(100, int(round(float(value)))))
                    hw_pct = 100 - pct
                    struct.pack_into("<H", c, p.off_monitor_mix, hw_pct << 8)
                elif control == "low_impedance" and p.off_low_z is not None:
                    c[p.off_low_z] = 0x01 if value else 0x00
                elif control == "dial_mode" and p.off_vol_select is not None:
                    rev = {v: k for k, v in p.vol_select_map.items()}
                    if str(value) in rev:
                        c[p.off_vol_select] = rev[str(value)]
                elif control == "ring_color" and p.off_rgb_ring is not None:
                    r, g, b = _hex_to_rgb(str(value))
                    c[p.off_rgb_ring:p.off_rgb_ring + 3] = bytes([r, g, b])

        self._notify_listeners()
        return self.get_decoded_state(input_idx=input_idx)

    # ------------------------------------------------------------------
    # State Inspection, PipeWire Virtual Snapshot, & Fixtures
    # ------------------------------------------------------------------

    def _decode_mk2_input_block(self, s: bytearray) -> Dict[str, Any]:
        p = self.profile
        cg_mask = MK2_LIMITER_OFF_MASK if self._mk2_limiter_mode() else MK2_CLIPGUARD_OFF_LEGACY
        eq = decode_mk2_eq(bytes(s))
        dyn = decode_mk2_dynamics(bytes(s))
        return {
            "gain_db": int(s[0]),
            "mute": bool(s[1] & MK2_FLAG_MUTE),
            "phantom_power": bool(s[1] & MK2_FLAG_PHANTOM) if p.off_phantom is not None else False,
            "low_cut": "80Hz" if (p.off_low_cut is not None and bool(s[1] & self._mk2_low_cut_flag())) else "Off",
            "clipguard": not bool(s[2] & cg_mask) if p.off_clipguard is not None else False,
            "gain_lock": bool(s[2] & MK2_GAIN_LOCK_MASK) if self._mk2_limiter_mode() else False,
            "expander": bool(s[1] & MK2_FLAG_EXPANDER),
            "voice_tune": bool(s[1] & MK2_FLAG_VOICE_TUNE),
            "voice_tune_strength": int(s[10]),
            "compressor": bool(s[1] & MK2_FLAG_COMPRESSOR),
            "hw_eq_enabled": bool(eq["enabled"]),
            "hw_eq_bands": eq["bands"],
            "hw_expander_params": dyn["expander"],
            "hw_compressor_params": dyn["compressor"],
        }

    def get_decoded_state(self, input_idx: int = 0) -> Dict[str, Any]:
        with self._lock:
            p = self.profile
            fw_str = f"{self.fw_tuple[0]}.{self.fw_tuple[1]}.{self.fw_tuple[2]}"
            base: Dict[str, Any] = {
                "plugged": self.plugged,
                "profile_key": p.key,
                "display_name": p.display_name,
                "vid": f"0x{p.vid:04X}",
                "pid": f"0x{p.pid:04X}",
                "protocol": p.protocol,
                "fw_version": fw_str,
                "serial": self.serial,
                "capabilities": p.capabilities,
                "sim_mic_peak": self.sim_mic_peak,
            }

            if p.protocol == "mk2_wavefx":
                blk_id = self._mk2_settings_block_id(input_idx)
                s = self._mk2_blocks[blk_id]
                hp = self._mk2_blocks[MK2_BLOCK_HP]
                xf = self._mk2_blocks[MK2_BLOCK_CROSSFADE]
                hp_db = -float(hp[0]) / 4.0
                hp_pct = max(0, min(100, int(round((hp_db + 60.0) / 60.0 * 100.0))))
                active_in = self._decode_mk2_input_block(s)
                num_inputs = max(1, int(getattr(p, "input_channels", 1)))
                in_channels = [
                    self._decode_mk2_input_block(self._mk2_blocks[self._mk2_settings_block_id(i)])
                    for i in range(num_inputs)
                ]
                led_blk = self._mk2_blocks.get(MK2_BLOCK_LED)
                decoded_led = decode_mk2_led_block(bytes(led_blk), p.vol_select_map) if led_blk is not None else {}
                dial_mode = str(decoded_led.get("dial_mode", "gain"))
                led_colors = dict(decoded_led.get("led_colors") or {})
                led_brightness_pct = int(decoded_led.get("led_brightness_pct", 100))
                led_inner_brightness_pct = int(decoded_led.get("led_inner_brightness_pct", 100))
                ring_color = led_colors.get(dial_mode, "#FFFFFF")
                base.update({
                    "windex": f"0x{self._active_mk2_windex():04X}",
                    **active_in,
                    "hp_volume_pct": hp_pct,
                    "low_impedance": bool(hp[1] & MK2_FLAG_LOW_Z) if p.off_low_z is not None else False,
                    "monitor_mix_pct": max(0, min(100, int(round(xf[0] / 2.0)))),
                    "dial_mode": dial_mode,
                    "ring_color": ring_color,
                    "led_colors": led_colors,
                    "led_brightness_pct": led_brightness_pct,
                    "led_inner_brightness_pct": led_inner_brightness_pct,
                    "raw_banks": {
                        f"0x{blk:04X}": bytes(buf).hex(" ").upper()
                        for blk, buf in sorted(self._mk2_blocks.items())
                    },
                })
                if num_inputs > 1:
                    base["input_channels"] = in_channels
            else:
                c = self._gen1_config
                gain_db = round(struct.unpack_from("<h", c, p.off_gain)[0] / p.gain_scale, 1)
                hp_raw = struct.unpack_from(p.hp_fmt, c, p.off_hp_vol)[0]
                hp_db = hp_raw / p.hp_scale
                hp_pct = max(0, min(100, int(round((hp_db + 60.0) / 60.0 * 100.0))))
                mix_pct = 50
                if p.off_monitor_mix is not None:
                    hw_pct = struct.unpack_from("<H", c, p.off_monitor_mix)[0] >> 8
                    mix_pct = max(0, min(100, 100 - hw_pct))
                dial_mode = "gain"
                if p.off_vol_select is not None:
                    dial_mode = p.vol_select_map.get(c[p.off_vol_select], "gain")
                lc_val = c[p.off_low_cut] if p.off_low_cut is not None else 0
                low_cut = "Off" if lc_val == 0 else ("80Hz" if lc_val == 1 else "120Hz")
                ring_hex = "#FFFFFF"
                if p.off_rgb_ring is not None and len(c) >= p.off_rgb_ring + 3:
                    ring_hex = _rgb_to_hex(c[p.off_rgb_ring], c[p.off_rgb_ring + 1], c[p.off_rgb_ring + 2])
                base.update({
                    "windex": f"0x{p.windex:04X}",
                    "gain_db": gain_db,
                    "mute": bool(c[p.off_mute]),
                    "phantom_power": bool(c[p.off_phantom]) if p.off_phantom is not None else False,
                    "low_cut": low_cut,
                    "clipguard": bool(c[p.off_clipguard]) if p.off_clipguard is not None else False,
                    "gain_lock": False,
                    "expander": False,
                    "voice_tune": False,
                    "voice_tune_strength": 0,
                    "compressor": False,
                    "hw_eq_enabled": False,
                    "hp_volume_pct": hp_pct,
                    "low_impedance": bool(c[p.off_low_z]) if p.off_low_z is not None else False,
                    "monitor_mix_pct": mix_pct,
                    "dial_mode": dial_mode,
                    "ring_color": ring_hex,
                    "raw_banks": {
                        f"CONFIG (0x{p.wvalue_config:04X})": bytes(c).hex(" ").upper(),
                        f"DEVINFO (0x{p.wvalue_devinfo:04X})": bytes(self._gen1_devinfo).hex(" ").upper(),
                    },
                })
            return base

    def get_device_bus_id(self) -> str:
        clean_name = self.profile.display_name.replace(":", "_").replace(" ", "_").replace(".", "_")
        return f"usb-Elgato_Elgato_{clean_name}_{self.serial}-00"

    def get_pw_dump_objects(self) -> List[Dict[str, Any]]:
        """Synthesizes realistic PipeWire Device + Source + Sink objects (including multi-I/O endpoints for Wave XLR Pro)."""
        with self._lock:
            if not self.plugged:
                return []
            p = self.profile
            bus_id = self.get_device_bus_id()
            card_name = f"alsa_card.{bus_id}"
            full_name = f"Elgato {p.display_name}"

            objs: List[Dict[str, Any]] = [
                {
                    "id": 9001,
                    "type": "PipeWire:Interface:Device",
                    "info": {
                        "props": {
                            "device.name": card_name,
                            "device.bus-id": bus_id,
                            "device.api": "alsa",
                            "device.bus": "usb",
                            "device.bus-path": "pci-0000:00:14.0-usb-0:9:1.0",
                            "media.class": "Audio/Device",
                            "device.vendor.id": f"0x{p.vid:04x}",
                            "device.vendor.name": "Elgato Systems GmbH",
                            "device.product.id": f"0x{p.pid:04x}",
                            "device.product.name": full_name,
                            "device.serial": f"Elgato_{self.serial}",
                            "device.description": full_name,
                            "device.nick": full_name,
                            "device.icon-name": "audio-card-analog-usb",
                        },
                        "params": {
                            "Profile": [
                                {
                                    "index": 1,
                                    "name": "output:analog-stereo+input:analog-stereo",
                                    "description": "Multi-Channel Studio Duplex" if len(p.input_bus_labels) > 1 else "Analog Stereo Duplex",
                                    "available": "yes",
                                    "priority": 6565,
                                }
                            ],
                            "EnumProfile": [
                                {"index": 0, "name": "off", "description": "Off", "available": "yes", "priority": 0},
                                {
                                    "index": 1,
                                    "name": "output:analog-stereo+input:analog-stereo",
                                    "description": "Multi-Channel Studio Duplex" if len(p.input_bus_labels) > 1 else "Analog Stereo Duplex",
                                    "available": "yes",
                                    "priority": 6565,
                                },
                                {
                                    "index": 2,
                                    "name": "output:analog-stereo",
                                    "description": "Analog Stereo Output",
                                    "available": "yes",
                                    "priority": 6500,
                                },
                                {
                                    "index": 3,
                                    "name": "input:analog-stereo",
                                    "description": "Analog Stereo Input",
                                    "available": "yes",
                                    "priority": 65,
                                },
                                {"index": 4, "name": "pro-audio", "description": "Pro Audio", "available": "yes", "priority": 1},
                            ],
                        },
                    },
                }
            ]

            def _slug(lbl: str) -> str:
                return "".join(ch if ch.isalnum() else "_" for ch in lbl.lower()).strip("_")

            in_labels = list(p.input_bus_labels)
            if len(in_labels) > 1:
                for idx, lbl in enumerate(in_labels):
                    objs.append({
                        "id": 9002 + idx,
                        "type": "PipeWire:Interface:Node",
                        "info": {
                            "props": {
                                "node.name": f"alsa_input.{bus_id}.{_slug(lbl)}",
                                "node.description": f"{full_name} — {lbl}",
                                "node.nick": lbl,
                                "media.class": "Audio/Source",
                                "device.id": 9001,
                            },
                            "params": {"Props": [{"mute": False, "volume": 1.0}]},
                        },
                    })
            else:
                objs.append({
                    "id": 9002,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "props": {
                            "node.name": f"alsa_input.{bus_id}.analog-stereo",
                            "node.description": f"{full_name} Analog Stereo",
                            "node.nick": full_name,
                            "media.class": "Audio/Source",
                            "device.id": 9001,
                        },
                        "params": {"Props": [{"mute": False, "volume": 1.0}]},
                    },
                })

            out_labels = list(p.output_bus_labels)
            if len(out_labels) > 1:
                for idx, lbl in enumerate(out_labels):
                    objs.append({
                        "id": 9010 + idx,
                        "type": "PipeWire:Interface:Node",
                        "info": {
                            "props": {
                                "node.name": f"alsa_output.{bus_id}.{_slug(lbl)}",
                                "node.description": f"{full_name} — {lbl}",
                                "node.nick": lbl,
                                "media.class": "Audio/Sink",
                                "device.id": 9001,
                            },
                            "params": {"Props": [{"mute": False, "volume": 1.0}]},
                        },
                    })
            else:
                objs.append({
                    "id": 9003,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "props": {
                            "node.name": f"alsa_output.{bus_id}.analog-stereo",
                            "node.description": f"{full_name} Analog Stereo",
                            "node.nick": full_name,
                            "media.class": "Audio/Sink",
                            "device.id": 9001,
                        },
                        "params": {"Props": [{"mute": False, "volume": 1.0}]},
                    },
                })

            return objs

    def export_fixture(self) -> Dict[str, Any]:
        with self._lock:
            payload: Dict[str, Any] = {
                "profile_key": self.profile.key,
                "fw_version": f"{self.fw_tuple[0]}.{self.fw_tuple[1]}.{self.fw_tuple[2]}",
                "serial": self.serial,
                "protocol": self.profile.protocol,
            }
            if self.profile.protocol == "mk2_wavefx":
                payload["mk2_blocks"] = {str(k): bytes(v).hex() for k, v in self._mk2_blocks.items()}
            else:
                payload["gen1_config"] = bytes(self._gen1_config).hex()
                payload["gen1_devinfo"] = bytes(self._gen1_devinfo).hex()
            return payload

    def load_fixture(self, fixture: Dict[str, Any]) -> bool:
        key = str(fixture.get("profile_key", "") or "")
        if key not in PROFILES_BY_KEY:
            return False
        with self._lock:
            self.select_model(key, fw_version=fixture.get("fw_version"), serial=fixture.get("serial"))
            if self.profile.protocol == "mk2_wavefx" and isinstance(fixture.get("mk2_blocks"), dict):
                for blk_str, hex_val in fixture["mk2_blocks"].items():
                    blk_id = int(blk_str)
                    if blk_id in self._mk2_blocks:
                        raw = bytes.fromhex(str(hex_val))
                        n = min(len(raw), len(self._mk2_blocks[blk_id]))
                        self._mk2_blocks[blk_id][:n] = raw[:n]
            elif self.profile.protocol != "mk2_wavefx":
                if fixture.get("gen1_config"):
                    raw = bytes.fromhex(str(fixture["gen1_config"]))
                    n = min(len(raw), len(self._gen1_config))
                    self._gen1_config[:n] = raw[:n]
                if fixture.get("gen1_devinfo"):
                    raw = bytes.fromhex(str(fixture["gen1_devinfo"]))
                    n = min(len(raw), len(self._gen1_devinfo))
                    self._gen1_devinfo[:n] = raw[:n]
        self._notify_listeners()
        return True
