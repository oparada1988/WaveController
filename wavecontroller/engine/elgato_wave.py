"""
Elgato Wave Hardware Protocol Driver (Wave XLR, Wave XLR MK2, Wave XLR Pro,
Wave:3, Wave:1, Stream Deck + XLR Dock / MK2).

Communicates via raw libusb USB Class Control Transfers on Endpoint 0.
Uses wIndex=0x3303 (with automatic per-model wIndex probing) to bypass Linux
kernel snd-usb-audio interface claiming, enabling seamless hardware DSP control,
gain (0-40 / 0-75 / 0-80 dB), 48V phantom power, Clipguard limiter, low-cut
filter, RGB LED customization, and rotary dial synchronization without
interrupting audio capture or playback.
"""

import ctypes
import ctypes.util
import json
import math
import os
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Optional, Dict, Any, Tuple
from wavecontroller.utils.logger import get_logger

log = get_logger("ElgatoWave")


def _get_emu_sock() -> str:
    return os.environ.get("WAVECONTROLLER_EMU_SOCK", "").strip()


def _emu_rpc(payload: Dict[str, Any], timeout: float = 1.0) -> Optional[Dict[str, Any]]:
    """Opt-in Unix-socket transport for the standalone Elgato hardware simulator (dormant unless WAVECONTROLLER_EMU_SOCK is set)."""
    sock_path = _get_emu_sock()
    if not sock_path:
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path)
            s.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf.strip():
                return None
            return json.loads(buf.decode("utf-8").splitlines()[0])
    except Exception:
        return None

# USB Protocol Constants (Gen 1 Class Control)
BREQUEST_READ = 0x85
BREQUEST_WRITE = 0x05
RT_CLASS_IN = 0xA1
RT_CLASS_OUT = 0x21

# USB Protocol Constants (MK.2 / Wave FX Vendor Control on Interface 3)
RT_VENDOR_IN = 0xC1
RT_VENDOR_OUT = 0x41
VREQ_MK2 = 0x01

MK2_BLOCK_IDENTITY = 0x0000
MK2_BLOCK_CROSSFADE = 0x0001
MK2_BLOCK_METERS = 0x0002
MK2_BLOCK_SETTINGS = 0x0004
MK2_BLOCK_HP = 0x0005
MK2_BLOCK_STATUS = 0x0006
MK2_BLOCK_LED = 0x0016

MK2_IDENTITY_LEN = 117
MK2_CROSSFADE_LEN = 6
MK2_SETTINGS_LEN = 38
MK2_HP_LEN = 2
MK2_LED_LEN_FW100 = 51
MK2_LED_LEN_FW1015 = 61

# Block 0x0016 verified byte offsets (Elgato Wave XLR MK.2, 4-byte BGRW LED encoding)
MK2_LED_BRIGHTNESS_MIN = 0x08
MK2_LED_BRIGHTNESS_MAX = 0xFF
MK2_LED_OFF_BRIGHTNESS = 0         # Outer LED ring primary brightness
MK2_LED_OFF_BRIGHTNESS_OUTER_2 = 1 # Outer LED ring secondary brightness
MK2_LED_OFF_BRIGHTNESS_INNER = 2   # Inner LED ring / live meter brightness
MK2_LED_OFF_MUTE = 3               # 4B BGRW: Mute inner ring (factory #FF0000)
MK2_LED_OFF_GAIN_ARC = 11          # 4B BGRW: Mode 1 (0x01) Mic Gain — outer ring (factory White W)
MK2_LED_OFF_GAIN_VU = 15           # 4B BGRW: Mode 1 (0x01) Mic Gain — inner ring / VU meter (factory #00FF00)
MK2_LED_OFF_HP_A = 19              # 4B BGRW: Mode 3 (0x03) Headphone — outer ring (factory White W)
MK2_LED_OFF_HP_B = 23              # 4B BGRW: Mode 3 (0x03) Headphone — inner ring (factory #00FF00)
MK2_LED_OFF_MIX = 27               # 4B BGRW: Mode 4 (0x04) Monitor Mix — inner ring (factory White W)
MK2_LED_OFF_VT_START = 51          # 4B BGRW: Mode 2 (0x02) Voice Tune — primary inner accent (FW >= 1.0.15, #FFBF0F)
MK2_LED_OFF_VT_END = 55            # 4B BGRW: Mode 2 (0x02) Voice Tune — secondary inner accent (FW >= 1.0.15, #FF2B00)
MK2_LED_OFF_BRIGHTNESS_EXTRA = 59  # Inner / Voice Tune accent brightness (FW >= 1.0.15)
MK2_LED_OFF_DIAL_MODE = 60         # 1B: Active dial mode (FW >= 1.0.15: 1=gain, 2=voice_tune, 3=hp, 4=mix)

# Hardware-verified factory Block 0x0016 dump from Elgato Wave XLR MK.2 (FW 1.0.15)
MK2_LED_FACTORY_DEFAULT_61 = bytes.fromhex(
    "FF FF FF 00 00 FF 00 00 37 FF 00 00 00 00 FF 00 FF 00 00 00 00 00 FF 00 FF 00 00 00 00 00 FF "
    "00 00 00 00 00 00 00 FF 00 00 00 FF 00 FF 00 00 00 00 FF 00 0F BF FF 00 00 2B FF 00 FF 01"
)
MK2_LED_FACTORY_DEFAULT_51 = MK2_LED_FACTORY_DEFAULT_61[:MK2_LED_LEN_FW100]

# Block 0x0004 byte 1 flags
MK2_FLAG_MUTE = 0x01
MK2_FLAG_PHANTOM = 0x02
MK2_FLAG_LOW_CUT = 0x10
MK2_FLAG_EXPANDER = 0x20
MK2_FLAG_VOICE_TUNE = 0x40
MK2_FLAG_COMPRESSOR = 0x80

# Block 0x0004 byte 2 flags (FW >= 1.0.15 uses 0x10 for ClipGuard OFF and 0x04 for HW Gain Lock)
MK2_EQ_ENABLE_MASK = 0x01
MK2_CLIPGUARD_OFF_LEGACY = 0x04
MK2_LIMITER_OFF_MASK = 0x10
MK2_LIMITER_MODE_MASK = 0x18
MK2_GAIN_LOCK_MASK = 0x04

# Block 0x0005 byte 1 flags
MK2_FLAG_LOW_Z = 0x02

# Wave FX 4-Band Parametric EQ filter types (bits 1..3 of band flags byte)
MK2_EQ_TYPES = ("High-Pass", "Low Shelf", "Bell", "Notch", "High Shelf", "Low-Pass")


def decode_mk2_eq(block: bytes) -> Dict[str, Any]:
    """Decodes the 4-band hardware parametric EQ from Block 0x0004 (38 bytes)."""
    if not block or len(block) < MK2_SETTINGS_LEN:
        return {"enabled": False, "bands": []}
    enabled = bool(block[2] & MK2_EQ_ENABLE_MASK)
    bands = []
    for i in range(4):
        at = 18 + i * 5
        flags = block[at]
        b_enabled = bool(flags & 0x01)
        b_type = (flags & 0x0E) >> 1
        if b_type >= len(MK2_EQ_TYPES):
            b_type = 2  # Bell fallback
        gain_qdb = struct.unpack_from("<b", block, at + 1)[0]
        freq = struct.unpack_from("<H", block, at + 2)[0]
        q_raw = struct.unpack_from("<b", block, at + 4)[0]
        q_val = round(10.0 ** (q_raw / 64.0), 2)
        bands.append({
            "index": i,
            "enabled": b_enabled,
            "type": b_type,
            "type_name": MK2_EQ_TYPES[b_type],
            "gain_db": round(gain_qdb / 4.0, 2),
            "freq_hz": max(20, min(20000, int(freq))),
            "q": max(0.1, min(10.0, q_val)),
        })
    return {"enabled": enabled, "bands": bands}


def encode_mk2_eq(block: bytearray, enabled: Optional[bool] = None, bands: Optional[list] = None):
    """Encodes Wave FX EQ master switch and/or 4 bands into Block 0x0004 in-place (preserving unowned bits)."""
    if len(block) < MK2_SETTINGS_LEN:
        raise ValueError("MK.2 settings block shorter than 38 bytes")
    if enabled is not None:
        block[2] = (block[2] | MK2_EQ_ENABLE_MASK) if enabled else (block[2] & ~MK2_EQ_ENABLE_MASK)
    if bands is not None:
        for i, b in enumerate(bands[:4]):
            at = 18 + i * 5
            b_enabled = bool(b.get("enabled", True))
            b_type = max(0, min(len(MK2_EQ_TYPES) - 1, int(b.get("type", 2))))
            gain_db = max(-12.0, min(12.0, float(b.get("gain_db", 0.0))))
            gain_qdb = max(-48, min(48, int(round(gain_db * 4.0))))
            freq = max(20, min(20000, int(round(float(b.get("freq_hz", 1000))))))
            q_val = max(0.1, min(10.0, float(b.get("q", 1.0))))
            q_raw = max(-64, min(64, int(round(64.0 * math.log10(q_val)))))
            preserved_hi = block[at] & 0xF0
            block[at] = preserved_hi | (b_type << 1) | (0x01 if b_enabled else 0x00)
            struct.pack_into("<b", block, at + 1, gain_qdb)
            struct.pack_into("<H", block, at + 2, freq)
            struct.pack_into("<b", block, at + 4, q_raw)


def decode_mk2_dynamics(block: bytes) -> Dict[str, Any]:
    """Decodes Wave FX Expander (bytes 3..9) and Compressor (bytes 11..17) from Block 0x0004."""
    if not block or len(block) < 18:
        return {"expander": {}, "compressor": {}}
    exp_thresh = struct.unpack_from("<b", block, 3)[0]
    exp_ratio = round(block[4] / 16.0, 2)
    exp_attack = struct.unpack_from("<H", block, 5)[0]
    exp_release = struct.unpack_from("<H", block, 7)[0]
    exp_range = int(block[9])

    cmp_thresh = struct.unpack_from("<b", block, 11)[0]
    cmp_ratio = int(block[12])
    cmp_attack = struct.unpack_from("<H", block, 13)[0]
    cmp_release = struct.unpack_from("<H", block, 15)[0]
    cmp_makeup = int(block[17])
    return {
        "expander": {
            "threshold_db": int(exp_thresh),
            "ratio": max(1.0, min(10.0, exp_ratio)),
            "attack_ms": max(1, min(500, int(exp_attack))),
            "release_ms": max(10, min(2000, int(exp_release))),
            "range_db": max(0, min(60, exp_range)),
        },
        "compressor": {
            "threshold_db": int(cmp_thresh),
            "ratio": max(1, min(20, cmp_ratio)),
            "attack_ms": max(1, min(500, int(cmp_attack))),
            "release_ms": max(10, min(2000, int(cmp_release))),
            "makeup_db": max(0, min(24, cmp_makeup)),
        },
    }


def encode_mk2_dynamics(block: bytearray, expander: Optional[Dict[str, Any]] = None, compressor: Optional[Dict[str, Any]] = None):
    """Encodes Wave FX Expander and/or Compressor parameters into Block 0x0004 in-place."""
    if len(block) < 18:
        raise ValueError("MK.2 settings block shorter than 18 bytes")
    if expander:
        if "threshold_db" in expander:
            struct.pack_into("<b", block, 3, max(-80, min(0, int(round(float(expander["threshold_db"]))))))
        if "ratio" in expander:
            block[4] = max(16, min(160, int(round(float(expander["ratio"]) * 16.0))))
        if "attack_ms" in expander:
            struct.pack_into("<H", block, 5, max(1, min(500, int(round(float(expander["attack_ms"]))))))
        if "release_ms" in expander:
            struct.pack_into("<H", block, 7, max(10, min(2000, int(round(float(expander["release_ms"]))))))
        if "range_db" in expander:
            block[9] = max(0, min(60, int(round(float(expander["range_db"])))))
    if compressor:
        if "threshold_db" in compressor:
            struct.pack_into("<b", block, 11, max(-60, min(0, int(round(float(compressor["threshold_db"]))))))
        if "ratio" in compressor:
            block[12] = max(1, min(20, int(round(float(compressor["ratio"])))))
        if "attack_ms" in compressor:
            struct.pack_into("<H", block, 13, max(1, min(500, int(round(float(compressor["attack_ms"]))))))
        if "release_ms" in compressor:
            struct.pack_into("<H", block, 15, max(10, min(2000, int(round(float(compressor["release_ms"]))))))
        if "makeup_db" in compressor:
            block[17] = max(0, min(24, int(round(float(compressor["makeup_db"])))))


def encode_mk2_bgrw(hex_color: str) -> bytes:
    """
    Encodes a '#RRGGBB' hex color into the 4-byte BGRW tuple used by MK.2 Block 0x0016.
    Neutral white/grayscale (R == G == B) drives the dedicated White LED die (0, 0, 0, W)
    matching factory Wave XLR MK.2 firmware (`00 00 00 FF`).
    """
    h = str(hex_color or "#FFFFFF").strip().lstrip("#")
    if len(h) != 6:
        return b"\x00\x00\x00\xFF"
    try:
        r = max(0, min(255, int(h[0:2], 16)))
        g = max(0, min(255, int(h[2:4], 16)))
        b = max(0, min(255, int(h[4:6], 16)))
    except ValueError:
        return b"\x00\x00\x00\xFF"
    if r == g == b:
        return bytes((0, 0, 0, r))
    return bytes((b, g, r, 0))


def decode_mk2_bgrw(raw: bytes) -> str:
    """Decodes a 4-byte BGRW LED slot from MK.2 Block 0x0016 into a '#RRGGBB' hex string."""
    if not raw or len(raw) < 4:
        return "#FFFFFF"
    b, g, r, w = int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])
    if r == 0 and g == 0 and b == 0 and w > 0:
        return f"#{w:02X}{w:02X}{w:02X}"
    if w > 0:
        r = min(255, r + w)
        g = min(255, g + w)
        b = min(255, b + w)
    return f"#{r:02X}{g:02X}{b:02X}"


def mk2_brightness_pct_to_byte(pct: int) -> int:
    """Maps UI brightness percentage (5..100%) to hardware Block 0x0016 byte[0] (0x08..0xFF)."""
    p = max(5, min(100, int(round(float(pct)))))
    span = float(MK2_LED_BRIGHTNESS_MAX - MK2_LED_BRIGHTNESS_MIN)
    return max(
        MK2_LED_BRIGHTNESS_MIN,
        min(MK2_LED_BRIGHTNESS_MAX, int(round(MK2_LED_BRIGHTNESS_MIN + (p - 5) / 95.0 * span))),
    )


def mk2_brightness_byte_to_pct(raw_byte: int) -> int:
    """Maps hardware Block 0x0016 byte[0] (0x08..0xFF) to UI brightness percentage (5..100%)."""
    b = max(MK2_LED_BRIGHTNESS_MIN, min(MK2_LED_BRIGHTNESS_MAX, int(raw_byte)))
    span = float(MK2_LED_BRIGHTNESS_MAX - MK2_LED_BRIGHTNESS_MIN)
    return max(5, min(100, int(round(5.0 + (b - MK2_LED_BRIGHTNESS_MIN) / span * 95.0))))


def decode_mk2_led_block(block: bytes, vol_select_map: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    """Decodes outer/inner LED brightness, per-zone colors, and live active dial mode from MK.2 Block 0x0016."""
    if not block or len(block) < MK2_LED_LEN_FW100:
        return {}
    mode_map = vol_select_map or {0x01: "gain", 0x02: "voice_tune", 0x03: "hp", 0x04: "mix"}
    colors: Dict[str, str] = {
        "mute": decode_mk2_bgrw(block[MK2_LED_OFF_MUTE:MK2_LED_OFF_MUTE + 4]),
        "gain": decode_mk2_bgrw(block[MK2_LED_OFF_GAIN_ARC:MK2_LED_OFF_GAIN_ARC + 4]),
        "gain_inner": decode_mk2_bgrw(block[MK2_LED_OFF_GAIN_VU:MK2_LED_OFF_GAIN_VU + 4]),
        "hp": decode_mk2_bgrw(block[MK2_LED_OFF_HP_A:MK2_LED_OFF_HP_A + 4]),
        "hp_inner": decode_mk2_bgrw(block[MK2_LED_OFF_HP_B:MK2_LED_OFF_HP_B + 4]),
        "mix": decode_mk2_bgrw(block[MK2_LED_OFF_MIX:MK2_LED_OFF_MIX + 4]),
    }
    dial_mode = "gain"
    if len(block) >= MK2_LED_LEN_FW1015:
        colors["voice_tune"] = decode_mk2_bgrw(block[MK2_LED_OFF_VT_START:MK2_LED_OFF_VT_START + 4])
        colors["voice_tune_end"] = decode_mk2_bgrw(block[MK2_LED_OFF_VT_END:MK2_LED_OFF_VT_END + 4])
        dial_mode = mode_map.get(int(block[MK2_LED_OFF_DIAL_MODE]), "gain")
    return {
        "led_brightness_pct": mk2_brightness_byte_to_pct(block[MK2_LED_OFF_BRIGHTNESS]),
        "led_inner_brightness_pct": mk2_brightness_byte_to_pct(block[MK2_LED_OFF_BRIGHTNESS_INNER]),
        "led_colors": colors,
        "dial_mode": dial_mode,
    }


def encode_mk2_led_colors(block: bytearray, colors: Dict[str, str]):
    """
    Updates only the requested LED zone slots inside MK.2 Block 0x0016 in-place,
    strictly preserving all unowned firmware bytes (7..10, 31..50, 60) and
    keeping outer and inner ring colors completely independent.
    """
    if len(block) < MK2_LED_LEN_FW100 or not colors:
        return
    if "mute" in colors:
        block[MK2_LED_OFF_MUTE:MK2_LED_OFF_MUTE + 4] = encode_mk2_bgrw(colors["mute"])
    if "gain" in colors:
        block[MK2_LED_OFF_GAIN_ARC:MK2_LED_OFF_GAIN_ARC + 4] = encode_mk2_bgrw(colors["gain"])
    if "gain_inner" in colors:
        block[MK2_LED_OFF_GAIN_VU:MK2_LED_OFF_GAIN_VU + 4] = encode_mk2_bgrw(colors["gain_inner"])
    if "hp" in colors:
        block[MK2_LED_OFF_HP_A:MK2_LED_OFF_HP_A + 4] = encode_mk2_bgrw(colors["hp"])
    if "hp_inner" in colors:
        block[MK2_LED_OFF_HP_B:MK2_LED_OFF_HP_B + 4] = encode_mk2_bgrw(colors["hp_inner"])
    if "mix" in colors:
        block[MK2_LED_OFF_MIX:MK2_LED_OFF_MIX + 4] = encode_mk2_bgrw(colors["mix"])
    if len(block) >= MK2_LED_LEN_FW1015:
        if "voice_tune" in colors:
            block[MK2_LED_OFF_VT_START:MK2_LED_OFF_VT_START + 4] = encode_mk2_bgrw(colors["voice_tune"])
        if "voice_tune_end" in colors:
            block[MK2_LED_OFF_VT_END:MK2_LED_OFF_VT_END + 4] = encode_mk2_bgrw(colors["voice_tune_end"])

# libusb C API initialization
_lib = None
_lib_ctx = None
_lib_lock = threading.RLock()

def _init_libusb():
    global _lib, _lib_ctx
    with _lib_lock:
        if _lib is not None:
            return _lib
        candidates = [ctypes.util.find_library("usb-1.0"), "libusb-1.0.so.0", "libusb-1.0.so"]
        _lib = None
        for candidate in candidates:
            if not candidate:
                continue
            try:
                _lib = ctypes.CDLL(candidate)
                break
            except Exception:
                continue
        if _lib is None:
            log.error("Failed to load libusb library (none of candidates succeeded)")
            return None
        try:
            _lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            _lib.libusb_init.restype = ctypes.c_int
            _lib.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
            _lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
            _lib.libusb_close.argtypes = [ctypes.c_void_p]
            _lib.libusb_close.restype = None
            _lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
            _lib.libusb_claim_interface.restype = ctypes.c_int
            _lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
            _lib.libusb_release_interface.restype = ctypes.c_int
            if hasattr(_lib, "libusb_detach_kernel_driver"):
                _lib.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
                _lib.libusb_detach_kernel_driver.restype = ctypes.c_int
            if hasattr(_lib, "libusb_set_auto_detach_kernel_driver"):
                _lib.libusb_set_auto_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
                _lib.libusb_set_auto_detach_kernel_driver.restype = ctypes.c_int
            _lib.libusb_control_transfer.argtypes = [
                ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
                ctypes.c_uint16, ctypes.c_uint16,
                ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint16, ctypes.c_uint,
            ]
            _lib.libusb_control_transfer.restype = ctypes.c_int
            if hasattr(_lib, "libusb_exit"):
                _lib.libusb_exit.argtypes = [ctypes.c_void_p]
                _lib.libusb_exit.restype = None
            if hasattr(_lib, "libusb_reset_device"):
                _lib.libusb_reset_device.argtypes = [ctypes.c_void_p]
                _lib.libusb_reset_device.restype = ctypes.c_int
            _lib_ctx = ctypes.c_void_p()
            ret = _lib.libusb_init(ctypes.byref(_lib_ctx))
            if ret != 0:
                log.error(f"libusb_init failed with code {ret}")
                _lib = None
        except Exception as e:
            log.error(f"Failed to load libusb library: {e}")
            _lib = None
    return _lib


def _reinit_libusb_after_resume():
    """Recreates the libusb context after system resume.

    The kernel resets/re-powers USB root hubs across suspend (observed as
    "root hub lost power or was reset"), which invalidates the libusb context
    created before sleep. Reusing it crashes the whole process with a native
    segfault deep inside libusb_open_device_with_vid_pid, bypassing Python's
    exception handling entirely. Tearing down and recreating the context
    avoids handing libusb any state that predates the reset.
    """
    global _lib, _lib_ctx
    with _lib_lock:
        if _lib is not None and _lib_ctx:
            try:
                if hasattr(_lib, "libusb_exit"):
                    _lib.libusb_exit(_lib_ctx)
            except Exception as e:
                log.warning(f"libusb_exit during resume reinit failed (continuing): {e}")
        _lib = None
        _lib_ctx = None
    _init_libusb()


@dataclass(frozen=True)
class ElgatoProfile:
    key: str
    display_name: str
    vid: int
    pid: int
    wvalue_config: int
    wvalue_meter: int
    wvalue_devinfo: int
    windex: int
    config_len: int
    meter_len: int
    devinfo_len: int
    devinfo_api: Tuple[int, int]
    devinfo_fw: Tuple[int, int, int]
    devinfo_serial: Tuple[int, int]
    off_gain: int
    gain_max_db: float
    gain_raw_max: int
    off_mute: int
    off_phantom: Optional[int]
    off_clipguard: Optional[int]
    off_low_cut: Optional[int]
    off_hp_vol: int
    hp_fmt: str
    hp_scale: float
    off_vol_select: Optional[int]
    vol_select_map: Dict[int, str]
    off_low_z: Optional[int]
    off_monitor_mix: Optional[int]
    mix_max: int
    gain_scale: float = 256.0
    off_rgb_mute: Optional[int] = None
    off_rgb_ring: Optional[int] = None
    claim_interface: Optional[int] = None
    icon_name: str = "ElgatoWaveXLR.png"
    symbolic_icon: str = "elgato-wave-xlr-symbolic"
    windex_candidates: Tuple[int, ...] = (0x3303,)
    input_channels: int = 1
    output_channels: int = 1
    input_bus_labels: Tuple[str, ...] = ()
    output_bus_labels: Tuple[str, ...] = ()
    sample_rate_spec: str = "24-bit / 48 kHz"
    dynamic_range_spec: str = ""
    supports_hw_dsp: bool = False
    protocol: str = "mk1"
    retains_settings: bool = False

    @property
    def capabilities(self) -> Dict[str, Any]:
        is_mk2_fx = bool(self.supports_hw_dsp and self.protocol == "mk2_wavefx")
        has_mk2_led = bool(self.protocol == "mk2_wavefx" and self.off_rgb_ring is not None)
        return {
            "is_elgato": True,
            "profile_key": self.key,
            "display_name": self.display_name,
            "vid": f"0x{self.vid:04X}",
            "pid": f"0x{self.pid:04X}",
            "icon_name": self.icon_name,
            "symbolic_icon": self.symbolic_icon,
            "gain_max_db": float(self.gain_max_db),
            "has_phantom": self.off_phantom is not None,
            "has_clipguard": self.off_clipguard is not None,
            "has_low_cut": self.off_low_cut is not None,
            "has_low_z": self.off_low_z is not None,
            "has_monitor_mix": self.off_monitor_mix is not None,
            "has_rgb_led": self.off_rgb_ring is not None,
            "has_dual_led_rings": has_mk2_led,
            "has_led_brightness": has_mk2_led,
            "has_voice_tune_led": has_mk2_led,
            "has_custom_mute_led": has_mk2_led,
            "has_dial_modes": self.off_vol_select is not None,
            "input_channels": int(self.input_channels),
            "output_channels": int(self.output_channels),
            "input_bus_labels": list(self.input_bus_labels),
            "output_bus_labels": list(self.output_bus_labels),
            "sample_rate_spec": self.sample_rate_spec,
            "dynamic_range_spec": self.dynamic_range_spec,
            "supports_hw_dsp": bool(self.supports_hw_dsp),
            "has_wave_fx_dsp": is_mk2_fx,
            "has_expander": is_mk2_fx,
            "has_voice_tune": is_mk2_fx,
            "has_compressor": is_mk2_fx,
            "has_hw_gain_lock": is_mk2_fx,
            "retains_settings": bool(self.retains_settings),
        }


PROFILE_WAVE_XLR = ElgatoProfile(
    key="wave_xlr",
    display_name="Wave XLR",
    vid=0x0FD9,
    pid=0x007D,
    wvalue_config=0x0000,
    wvalue_meter=0x0001,
    wvalue_devinfo=0x000A,
    windex=0x3303,
    config_len=34,
    meter_len=10,
    devinfo_len=51,
    devinfo_api=(0, 1),
    devinfo_fw=(6, 7, 8),
    devinfo_serial=(27, 47),
    off_gain=0,
    gain_max_db=75.0,
    gain_raw_max=0x4B00,
    gain_scale=256.0,
    off_mute=4,
    off_phantom=6,
    off_clipguard=7,
    off_low_cut=8,
    off_hp_vol=9,
    hp_fmt="<h",
    hp_scale=256.0,
    off_vol_select=14,
    vol_select_map={0x01: "gain", 0x02: "hp", 0x03: "mix"},
    off_low_z=33,
    off_monitor_mix=12,
    mix_max=0x6400,
    off_rgb_mute=15,
    off_rgb_ring=18,
    claim_interface=3,
    icon_name="ElgatoWaveXLR.png",
    symbolic_icon="elgato-wave-xlr-symbolic",
    windex_candidates=(0x3303, 0x0000),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48–96 kHz",
    dynamic_range_spec="120 dB (Clipguard) • -130 dBV EIN",
    supports_hw_dsp=False,
)

PROFILE_WAVE_XLR_MK2 = ElgatoProfile(
    key="wave_xlr_mk2",
    display_name="Wave XLR MK.2",
    vid=0x0FD9,
    pid=0x00B6,
    wvalue_config=0x0004,
    wvalue_meter=0x0002,
    wvalue_devinfo=0x0000,
    windex=0x0203,
    config_len=38,
    meter_len=21,
    devinfo_len=117,
    devinfo_api=(0, 1),
    devinfo_fw=(5, 6, 7),
    devinfo_serial=(35, 51),
    off_gain=0,
    gain_max_db=80.0,
    gain_raw_max=80,
    gain_scale=1.0,
    off_mute=1,
    off_phantom=1,
    off_clipguard=2,
    off_low_cut=1,
    off_hp_vol=0,
    hp_fmt="B",
    hp_scale=4.0,
    off_vol_select=MK2_LED_OFF_DIAL_MODE,
    vol_select_map={0x01: "gain", 0x02: "voice_tune", 0x03: "hp", 0x04: "mix"},
    off_low_z=1,
    off_monitor_mix=0,
    mix_max=200,
    off_rgb_mute=MK2_LED_OFF_MUTE,
    off_rgb_ring=MK2_LED_OFF_GAIN_ARC,
    claim_interface=3,
    icon_name="ElgatoWaveXLRMK2.png",
    symbolic_icon="elgato-wave-xlr-mk2-symbolic",
    windex_candidates=(0x0203, 0x0103),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48 kHz",
    dynamic_range_spec="135 dB (Clipguard 2.0) • -130 dB EIN",
    supports_hw_dsp=True,
    protocol="mk2_wavefx",
    retains_settings=True,
)

PROFILE_WAVE_XLR_PRO = ElgatoProfile(
    key="wave_xlr_pro",
    display_name="Wave XLR Pro",
    vid=0x0FD9,
    pid=0x00B4,
    wvalue_config=0x0004,
    wvalue_meter=0x0002,
    wvalue_devinfo=0x0000,
    windex=0x0203,
    config_len=38,
    meter_len=21,
    devinfo_len=117,
    devinfo_api=(0, 1),
    devinfo_fw=(5, 6, 7),
    devinfo_serial=(35, 51),
    off_gain=0,
    gain_max_db=80.0,
    gain_raw_max=80,
    gain_scale=1.0,
    off_mute=1,
    off_phantom=1,
    off_clipguard=2,
    off_low_cut=1,
    off_hp_vol=0,
    hp_fmt="B",
    hp_scale=4.0,
    off_vol_select=14,
    vol_select_map={0x01: "gain", 0x02: "hp", 0x03: "mix"},
    off_low_z=1,
    off_monitor_mix=0,
    mix_max=200,
    off_rgb_mute=None,
    off_rgb_ring=None,
    claim_interface=3,
    icon_name="ElgatoWaveXLRPro.png",
    symbolic_icon="elgato-wave-xlr-pro-symbolic",
    windex_candidates=(0x0203, 0x0103),
    input_channels=2,
    output_channels=4,
    input_bus_labels=("Microphone 1 (XLR)", "Microphone 2 (XLR)", "Line Input (3.5mm)", "Aux Input (USB-C)"),
    output_bus_labels=("Headphone 1", "Headphone 2", "Line Output (3.5mm)", "Aux Output (USB-C)"),
    sample_rate_spec="24-bit / 48 kHz (32-bit HP DAC)",
    dynamic_range_spec="135 dB (Clipguard 2.0) • -130 dBV(A) EIN",
    supports_hw_dsp=True,
    protocol="mk2_wavefx",
    retains_settings=True,
)

PROFILE_WAVE_3 = ElgatoProfile(
    key="wave3",
    display_name="Wave:3",
    vid=0x0FD9,
    pid=0x0070,
    wvalue_config=0x0000,
    wvalue_meter=0x0001,
    wvalue_devinfo=0x000A,
    windex=0x3303,
    config_len=16,
    meter_len=8,
    devinfo_len=64,
    devinfo_api=(0, 1),
    devinfo_fw=(21, 22, 23),
    devinfo_serial=(36, 48),
    off_gain=0,
    gain_max_db=40.0,
    gain_raw_max=0x2800,
    gain_scale=256.0,
    off_mute=4,
    off_phantom=None,
    off_clipguard=5,
    off_low_cut=6,
    off_hp_vol=7,
    hp_fmt="<h",
    hp_scale=256.0,
    off_vol_select=12,
    vol_select_map={0x01: "gain", 0x02: "hp", 0x03: "mix"},
    off_low_z=None,
    off_monitor_mix=10,
    mix_max=0x6400,
    off_rgb_mute=None,
    off_rgb_ring=None,
    claim_interface=None,
    icon_name="ElgatoWave3.png",
    symbolic_icon="elgato-wave-3-symbolic",
    windex_candidates=(0x3303, 0x0003, 0x0002, 0x0000, 0x0200),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48–96 kHz",
    dynamic_range_spec="115 dB (Clipguard) • 0–40 dB",
    supports_hw_dsp=False,
)

PROFILE_WAVE_3_MK2 = ElgatoProfile(
    key="wave3_mk2",
    display_name="Wave:3 MK.2",
    vid=0x0FD9,
    pid=0x00CA,
    wvalue_config=0x0004,
    wvalue_meter=0x0002,
    wvalue_devinfo=0x0000,
    windex=0x0203,
    config_len=38,
    meter_len=21,
    devinfo_len=117,
    devinfo_api=(0, 1),
    devinfo_fw=(5, 6, 7),
    devinfo_serial=(35, 51),
    off_gain=0,
    gain_max_db=40.0,
    gain_raw_max=40,
    gain_scale=1.0,
    off_mute=1,
    off_phantom=None,
    off_clipguard=2,
    off_low_cut=1,
    off_hp_vol=0,
    hp_fmt="B",
    hp_scale=4.0,
    off_vol_select=14,
    vol_select_map={0x01: "gain", 0x02: "hp", 0x03: "mix"},
    off_low_z=None,
    off_monitor_mix=0,
    mix_max=200,
    off_rgb_mute=None,
    off_rgb_ring=None,
    claim_interface=3,
    icon_name="ElgatoWave3MK2.png",
    symbolic_icon="elgato-wave-3-mk2-symbolic",
    windex_candidates=(0x0203, 0x0103),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48 kHz",
    dynamic_range_spec="110 dB (Clipguard 2.0) • 0–40 dB",
    supports_hw_dsp=True,
    protocol="mk2_wavefx",
    retains_settings=True,
)

PROFILE_WAVE_1 = ElgatoProfile(
    key="wave1",
    display_name="Wave:1",
    vid=0x0FD9,
    pid=0x006E,
    wvalue_config=0x0000,
    wvalue_meter=0x0001,
    wvalue_devinfo=0x000A,
    windex=0x3303,
    config_len=16,
    meter_len=8,
    devinfo_len=64,
    devinfo_api=(0, 1),
    devinfo_fw=(21, 22, 23),
    devinfo_serial=(36, 48),
    off_gain=0,
    gain_max_db=40.0,
    gain_raw_max=0x2800,
    gain_scale=256.0,
    off_mute=4,
    off_phantom=None,
    off_clipguard=5,
    off_low_cut=6,
    off_hp_vol=7,
    hp_fmt="<h",
    hp_scale=256.0,
    off_vol_select=None,
    vol_select_map={0x02: "hp"},
    off_low_z=None,
    off_monitor_mix=10,
    mix_max=0x6400,
    off_rgb_mute=None,
    off_rgb_ring=None,
    claim_interface=None,
    icon_name="ElgatoWave1.png",
    symbolic_icon="elgato-wave-1-symbolic",
    windex_candidates=(0x3303, 0x0003, 0x0002, 0x0000, 0x0200),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48 kHz",
    dynamic_range_spec="115 dB (Clipguard) • 0–40 dB",
    supports_hw_dsp=False,
)

PROFILE_WAVE_NEO = ElgatoProfile(
    key="wave_neo",
    display_name="Wave Neo",
    vid=0x0FD9,
    pid=0x0098,
    wvalue_config=0x0000,
    wvalue_meter=0x0001,
    wvalue_devinfo=0x000A,
    windex=0x3303,
    config_len=16,
    meter_len=8,
    devinfo_len=64,
    devinfo_api=(0, 1),
    devinfo_fw=(21, 22, 23),
    devinfo_serial=(36, 48),
    off_gain=0,
    gain_max_db=30.0,
    gain_raw_max=0x1E00,
    gain_scale=256.0,
    off_mute=4,
    off_phantom=None,
    off_clipguard=None,
    off_low_cut=None,
    off_hp_vol=7,
    hp_fmt="<h",
    hp_scale=256.0,
    off_vol_select=None,
    vol_select_map={},
    off_low_z=None,
    off_monitor_mix=None,
    mix_max=0x6400,
    off_rgb_mute=None,
    off_rgb_ring=None,
    claim_interface=None,
    icon_name="ElgatoWaveNeo.png",
    symbolic_icon="elgato-wave-neo-symbolic",
    windex_candidates=(0x0000, 0x3303),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48–96 kHz",
    dynamic_range_spec="0–30 dB (-23 to +7 dBFS)",
    supports_hw_dsp=False,
)

PROFILE_XLR_DOCK = ElgatoProfile(
    key="xlr_dock",
    display_name="XLR Dock",
    vid=0x0FD9,
    pid=0x00A6,
    wvalue_config=0x0000,
    wvalue_meter=0x0001,
    wvalue_devinfo=0x000A,
    windex=0x3303,
    config_len=34,
    meter_len=10,
    devinfo_len=51,
    devinfo_api=(0, 1),
    devinfo_fw=(6, 7, 8),
    devinfo_serial=(27, 47),
    off_gain=0,
    gain_max_db=75.0,
    gain_raw_max=0x4B00,
    gain_scale=256.0,
    off_mute=4,
    off_phantom=6,
    off_clipguard=7,
    off_low_cut=8,
    off_hp_vol=9,
    hp_fmt="<h",
    hp_scale=256.0,
    off_vol_select=None,
    vol_select_map={},
    off_low_z=33,
    off_monitor_mix=12,
    mix_max=0x6400,
    off_rgb_mute=None,
    off_rgb_ring=None,
    claim_interface=3,
    icon_name="ElgatoXLRDock.png",
    symbolic_icon="elgato-xlr-dock-symbolic",
    windex_candidates=(0x3303, 0x0003, 0x0002, 0x0000),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48 kHz",
    dynamic_range_spec="120 dB (Clipguard) • -130 dBV EIN",
    supports_hw_dsp=False,
)

PROFILE_XLR_DOCK_MK2 = ElgatoProfile(
    key="xlr_dock_mk2",
    display_name="XLR Dock MK.2",
    vid=0x0FD9,
    pid=0x00C7,
    wvalue_config=0x0004,
    wvalue_meter=0x0002,
    wvalue_devinfo=0x0000,
    windex=0x0203,
    config_len=38,
    meter_len=21,
    devinfo_len=117,
    devinfo_api=(0, 1),
    devinfo_fw=(5, 6, 7),
    devinfo_serial=(35, 51),
    off_gain=0,
    gain_max_db=80.0,
    gain_raw_max=80,
    gain_scale=1.0,
    off_mute=1,
    off_phantom=1,
    off_clipguard=2,
    off_low_cut=1,
    off_hp_vol=0,
    hp_fmt="B",
    hp_scale=4.0,
    off_vol_select=None,
    vol_select_map={},
    off_low_z=1,
    off_monitor_mix=0,
    mix_max=200,
    off_rgb_mute=None,
    off_rgb_ring=None,
    claim_interface=3,
    icon_name="ElgatoXLRDockMK2.png",
    symbolic_icon="elgato-xlr-dock-mk2-symbolic",
    windex_candidates=(0x0203, 0x0103),
    input_channels=1,
    output_channels=1,
    sample_rate_spec="24-bit / 48 kHz",
    dynamic_range_spec="137 dB (Clipguard 2.0)",
    supports_hw_dsp=True,
    protocol="mk2_wavefx",
    retains_settings=True,
)

ELGATO_PROFILES = [
    PROFILE_WAVE_XLR,
    PROFILE_WAVE_XLR_MK2,
    PROFILE_WAVE_XLR_PRO,
    PROFILE_WAVE_3,
    PROFILE_WAVE_3_MK2,
    PROFILE_WAVE_1,
    PROFILE_WAVE_NEO,
    PROFILE_XLR_DOCK,
    PROFILE_XLR_DOCK_MK2,
]

ELGATO_PROFILES_BY_PID = {p.pid: p for p in ELGATO_PROFILES}
ELGATO_SYMBOLIC_ICONS = (
    "elgato-wave-xlr-symbolic",
    "elgato-wave-xlr-mk2-symbolic",
    "elgato-wave-xlr-pro-symbolic",
    "elgato-xlr-dock-symbolic",
    "elgato-xlr-dock-mk2-symbolic",
    "elgato-wave-3-symbolic",
    "elgato-wave-3-mk2-symbolic",
    "elgato-wave-1-symbolic",
    "elgato-wave-neo-symbolic",
    "elgato-wave-go-symbolic",
)


def identify_elgato_profile(hint: str = "", pid: Optional[int] = None) -> Optional[ElgatoProfile]:
    """
    Canonical, conflict-free classifier for all supported Elgato Wave / XLR Dock models.
    Priority:
      1. Exact integer USB PID (`pid`)
      2. Vendor-scoped hex PID in `hint` (requires `0fd9` or `elgato` context)
      3. Strict model-name phrases ordered most-specific -> least-specific
         (never matches bare `xlr`, bare `mk2`, or non-Elgato USB hardware).
    """
    if pid is not None:
        prof = ELGATO_PROFILES_BY_PID.get(int(pid))
        if prof is not None:
            return prof

    h = str(hint or "").lower().strip()
    if not h:
        return None

    # Normalize separators for reliable phrase checks while keeping raw `h` for hex PIDs
    norm = re.sub(r"[^a-z0-9]+", " ", h).strip()
    has_elgato_vendor = ("0fd9" in h) or ("elgato" in norm)

    if has_elgato_vendor:
        for prof in (
            PROFILE_XLR_DOCK_MK2,
            PROFILE_XLR_DOCK,
            PROFILE_WAVE_XLR_PRO,
            PROFILE_WAVE_XLR_MK2,
            PROFILE_WAVE_XLR,
            PROFILE_WAVE_3_MK2,
            PROFILE_WAVE_NEO,
            PROFILE_WAVE_1,
            PROFILE_WAVE_3,
        ):
            pid_hex = f"{prof.pid:04x}"
            if re.search(rf"(?<![0-9a-f]){pid_hex}(?![0-9a-f])", h):
                return prof

    # Strict most-specific -> least-specific Elgato model phrases
    if "xlr dock mk 2" in norm or "xlr dock mk2" in norm:
        return PROFILE_XLR_DOCK_MK2
    if "xlr dock" in norm:
        return PROFILE_XLR_DOCK
    if "wave xlr pro" in norm:
        return PROFILE_WAVE_XLR_PRO
    if "wave xlr mk 2" in norm or "wave xlr mk2" in norm:
        return PROFILE_WAVE_XLR_MK2
    if "wave xlr" in norm:
        return PROFILE_WAVE_XLR
    if "wave 3 mk 2" in norm or "wave 3 mk2" in norm or "wave3 mk 2" in norm or "wave3 mk2" in norm:
        return PROFILE_WAVE_3_MK2
    if "wave neo" in norm:
        return PROFILE_WAVE_NEO
    if re.search(r"\bwave\s*1\b", norm) or "wave1" in norm:
        return PROFILE_WAVE_1
    if re.search(r"\bwave\s*3\b", norm) or "wave3" in norm:
        return PROFILE_WAVE_3
    return None


def identify_elgato_symbolic_icon(hint: str = "", pid: Optional[int] = None) -> Optional[str]:
    """Returns the dedicated symbolic sidebar icon for any Elgato Wave or Corsair Voxara device."""
    prof = identify_elgato_profile(hint, pid=pid)
    if prof is not None:
        return prof.symbolic_icon
    norm = re.sub(r"[^a-z0-9]+", " ", str(hint or "").lower()).strip()
    if "wave go" in norm or "wavego" in norm:
        return "elgato-wave-go-symbolic"
    if "voxara" in norm:
        return "corsair-voxara-symbolic"
    return None


NON_ELGATO_CAPABILITIES: Dict[str, Any] = {
    "is_elgato": False,
    "profile_key": "",
    "display_name": "",
    "vid": "",
    "pid": "",
    "icon_name": "",
    "symbolic_icon": "",
    "gain_max_db": 0.0,
    "has_phantom": False,
    "has_clipguard": False,
    "has_low_cut": False,
    "has_low_z": False,
    "has_monitor_mix": False,
    "has_rgb_led": False,
    "has_dual_led_rings": False,
    "has_led_brightness": False,
    "has_voice_tune_led": False,
    "has_custom_mute_led": False,
    "has_dial_modes": False,
    "input_channels": 1,
    "output_channels": 1,
    "input_bus_labels": [],
    "output_bus_labels": [],
    "sample_rate_spec": "",
    "dynamic_range_spec": "",
    "supports_hw_dsp": False,
    "has_wave_fx_dsp": False,
    "has_expander": False,
    "has_voice_tune": False,
    "has_compressor": False,
    "has_hw_gain_lock": False,
    "retains_settings": False,
}


def is_elgato_audio_hint(text: str) -> bool:
    """Returns True strictly for USB-protocol Elgato Wave / XLR Dock hardware strings
    (never generic USB audio, Corsair Voxara, or UAC-only Wave Go)."""
    if identify_elgato_profile(text) is not None:
        return True
    h = str(text or "").lower()
    norm = re.sub(r"[^a-z0-9]+", " ", h).strip()
    if "wave go" in norm or "wavego" in norm or "voxara" in norm:
        return False
    return ("0fd9" in h) or ("elgato" in h)


class ElgatoWaveDevice:
    """
    Direct user-space hardware controller for an Elgato Wave device.
    Manages USB control transfers, hardware preamp gain (0-75dB), 48V phantom power,
    capacitive mute, headphone volume, Clipguard, low-cut filter, and rotary dial sync.
    """

    def __init__(self, profile: ElgatoProfile):
        self.profile = profile
        self._handle = None
        self._emu_mode: bool = False
        self._lock = threading.RLock()
        self._last_state: Dict[str, Any] = {}
        self.dev_info: Dict[str, str] = {}
        self._steady_dial_mode: str = "gain"
        self._steady_gain_db: float = 45.0
        self._steady_hp_pct: int = 70
        self._steady_mix_pct: int = 50
        self._is_peeking: bool = False
        self._peek_mode: Optional[str] = None
        self._revert_timer: Optional[threading.Timer] = None
        self._mode_mutes: Dict[str, bool] = {"gain": False, "hp": False, "mix": False}
        self._led_colors: Dict[str, str] = {
            "gain": "#FFFFFF",
            "gain_inner": "#00FF00",
            "hp": "#2ECC71",
            "hp_inner": "#00FF00",
            "mix": "#FF9500",
            "voice_tune": "#FFBF0F",
            "voice_tune_end": "#FF2B00",
            "mute": "#FF0000"
        }
        self._led_brightness_pct: int = 100
        self._led_inner_brightness_pct: int = 100
        self._last_raw_hw_mute: Optional[bool] = None
        self._consecutive_errors: int = 0
        self._backoff_until: float = 0.0
        self._active_windex: int = self.profile.windex

    def is_connected(self) -> bool:
        return self._handle is not None or self._emu_mode

    def connect(self) -> bool:
        if _get_emu_sock():
            with self._lock:
                if self._emu_mode:
                    return True
                resp = _emu_rpc({"cmd": "open", "vid": self.profile.vid, "pid": self.profile.pid})
                if resp and resp.get("ok"):
                    self._emu_mode = True
                    if not self._read_initial_info():
                        self.disconnect()
                        return False
                    log.info(
                        f"Successfully connected to Emulated Elgato {self.profile.display_name} "
                        f"(0x{self.profile.vid:04X}:0x{self.profile.pid:04X})"
                    )
                    return True
            return False

        lib = _init_libusb()
        if not lib or not _lib_ctx:
            return False

        with self._lock:
            if self._handle:
                return True
            try:
                handle = lib.libusb_open_device_with_vid_pid(_lib_ctx, self.profile.vid, self.profile.pid)
                if handle:
                    self._handle = handle
                    # Claim vendor control interface only if profile explicitly requires it
                    if self.profile.claim_interface is not None:
                        if hasattr(lib, "libusb_set_auto_detach_kernel_driver"):
                            try:
                                lib.libusb_set_auto_detach_kernel_driver(handle, 1)
                            except Exception:
                                pass
                        if hasattr(lib, "libusb_detach_kernel_driver"):
                            try:
                                lib.libusb_detach_kernel_driver(handle, self.profile.claim_interface)
                            except Exception:
                                pass
                        try:
                            lib.libusb_claim_interface(handle, self.profile.claim_interface)
                        except Exception as e:
                            log.debug(f"Could not claim interface {self.profile.claim_interface}: {e}")
                    if not self._read_initial_info():
                        self.disconnect()
                        return False
                    log.info(f"Successfully connected to Elgato {self.profile.display_name} (0x{self.profile.vid:04X}:0x{self.profile.pid:04X})")
                    return True
            except Exception as e:
                log.warning(f"Failed to open Elgato device: {e}")
                self.disconnect()
        return False

    def disconnect(self):
        with self._lock:
            if self._emu_mode:
                _emu_rpc({"cmd": "close"})
                self._emu_mode = False
                self._consecutive_errors = 0
                self._backoff_until = 0.0
                return
            if self._handle and _lib:
                if self.profile.claim_interface is not None:
                    try:
                        _lib.libusb_release_interface(self._handle, self.profile.claim_interface)
                    except Exception:
                        pass
                try:
                    _lib.libusb_close(self._handle)
                except Exception:
                    pass
                self._handle = None
                self._consecutive_errors = 0
                self._backoff_until = 0.0

    def reset_usb(self) -> bool:
        """Resets the USB device so its kernel audio endpoints are reopened."""
        with self._lock:
            if self._emu_mode:
                resp = _emu_rpc({"cmd": "reset"})
                return bool(resp and resp.get("ok"))
            if not self._handle or not _lib or not hasattr(_lib, "libusb_reset_device"):
                return False
            try:
                return _lib.libusb_reset_device(self._handle) == 0
            except Exception as e:
                log.warning(f"Failed to reset Elgato USB device: {e}")
                return False

    def _ctrl_read(self, wValue: int, length: int, is_probing: bool = False) -> bytearray:
        if not self._emu_mode and (not self._handle or not _lib):
            raise RuntimeError("Device not connected")
        
        now = time.time()
        if now < self._backoff_until and not is_probing:
            raise RuntimeError(f"USB circuit breaker backoff active ({self._backoff_until - now:.1f}s remaining)")

        if self._emu_mode:
            resp = _emu_rpc({
                "cmd": "control_transfer",
                "rt": RT_CLASS_IN,
                "req": BREQUEST_READ,
                "wvalue": wValue,
                "windex": self._active_windex,
                "length": length,
                "data_hex": "",
            })
            ret = int(resp.get("ret", -4)) if resp else -4
            raw = bytes.fromhex(resp.get("data_hex", "")) if (resp and ret >= 0) else b""
            if ret < 0:
                if not is_probing:
                    self._consecutive_errors += 1
                    if self._consecutive_errors >= 2 or ret in (-4, -99):
                        self.disconnect()
                        raise RuntimeError(f"USB connection lost (error {ret})")
                raise RuntimeError(f"USB control read failed (error {ret})")
            self._consecutive_errors = 0
            self._backoff_until = 0.0
            return bytearray(raw[:ret])

        buf = (ctypes.c_ubyte * length)()
        with self._lock:
            if not self._handle or not _lib:
                raise RuntimeError("Device disconnected during transfer")
            ret = _lib.libusb_control_transfer(
                self._handle, RT_CLASS_IN, BREQUEST_READ, wValue, self._active_windex,
                buf, length, 500
            )
        if ret < 0:
            if not is_probing:
                self._consecutive_errors += 1
                if self._consecutive_errors >= 2 or ret in (-4, -99):
                    log.warning(f"Elgato {self.profile.display_name} USB connection lost (error {ret}). Releasing handle for auto-recovery.")
                    self.disconnect()
                    raise RuntimeError(f"USB connection lost (error {ret})")
            raise RuntimeError(f"USB control read failed (error {ret})")
        
        self._consecutive_errors = 0
        self._backoff_until = 0.0
        return bytearray(buf[:ret])

    def _ctrl_write(self, wValue: int, data: bytes):
        if not self._emu_mode and (not self._handle or not _lib):
            raise RuntimeError("Device not connected")

        now = time.time()
        if now < self._backoff_until:
            raise RuntimeError(f"USB circuit breaker backoff active ({self._backoff_until - now:.1f}s remaining)")

        if self._emu_mode:
            resp = _emu_rpc({
                "cmd": "control_transfer",
                "rt": RT_CLASS_OUT,
                "req": BREQUEST_WRITE,
                "wvalue": wValue,
                "windex": self._active_windex,
                "length": len(data),
                "data_hex": bytes(data).hex(),
            })
            ret = int(resp.get("ret", -4)) if resp else -4
            if ret < 0:
                self._consecutive_errors += 1
                if self._consecutive_errors >= 2 or ret in (-4, -99):
                    self.disconnect()
                    raise RuntimeError(f"USB connection lost (error {ret})")
                raise RuntimeError(f"USB control write failed (error {ret})")
            self._consecutive_errors = 0
            self._backoff_until = 0.0
            return

        buf = (ctypes.c_ubyte * len(data))(*data)
        with self._lock:
            if not self._handle or not _lib:
                raise RuntimeError("Device disconnected during transfer")
            ret = _lib.libusb_control_transfer(
                self._handle, RT_CLASS_OUT, BREQUEST_WRITE, wValue, self._active_windex,
                buf, len(data), 500
            )
        if ret < 0:
            self._consecutive_errors += 1
            if self._consecutive_errors >= 2 or ret in (-4, -99):
                log.warning(f"Elgato {self.profile.display_name} USB connection lost (error {ret}). Releasing handle for auto-recovery.")
                self.disconnect()
                raise RuntimeError(f"USB connection lost (error {ret})")
            raise RuntimeError(f"USB control write failed (error {ret})")

        self._consecutive_errors = 0
        self._backoff_until = 0.0

    def _read_initial_info(self):
        # Probe working wIndex candidates for this device model
        windex_candidates = list(getattr(self.profile, "windex_candidates", (self.profile.windex,)))
        if self.profile.windex not in windex_candidates:
            windex_candidates.insert(0, self.profile.windex)

        data = None
        for candidate_windex in windex_candidates:
            if not self.is_connected():
                break
            self._active_windex = candidate_windex
            self._consecutive_errors = 0
            self._backoff_until = 0.0
            try:
                data = self._ctrl_read(self.profile.wvalue_devinfo, self.profile.devinfo_len, is_probing=True)
                if data and len(data) >= min(16, self.profile.devinfo_len):
                    break
            except Exception:
                data = None

        if data and len(data) >= min(16, self.profile.devinfo_len):
            p = self.profile
            try:
                api_ver = f"{data[p.devinfo_api[0]]}.{data[p.devinfo_api[1]]}" if max(p.devinfo_api) < len(data) else "1.0"
                fw_ver = (
                    f"{data[p.devinfo_fw[0]]}.{data[p.devinfo_fw[1]]}.{data[p.devinfo_fw[2]]}"
                    if max(p.devinfo_fw) < len(data) else "Unknown"
                )
                if p.devinfo_serial[1] <= len(data):
                    serial = bytes(data[p.devinfo_serial[0]:p.devinfo_serial[1]]).decode("ascii", errors="replace").rstrip("\x00")
                elif p.devinfo_serial[0] < len(data):
                    serial = bytes(data[p.devinfo_serial[0]:]).decode("ascii", errors="replace").rstrip("\x00")
                else:
                    serial = "Unknown"
            except Exception:
                api_ver = "1.0"
                fw_ver = "Unknown"
                serial = "Unknown"

            self.dev_info = {
                "name": p.display_name,
                "profile_key": p.key,
                "api_version": api_ver,
                "fw_version": fw_ver,
                "serial": serial,
                "windex": f"0x{self._active_windex:04X}",
            }
            log.info(f"Elgato {p.display_name} Info -> FW: {fw_ver}, Serial: {serial} (wIndex=0x{self._active_windex:04X})")
            self._consecutive_errors = 0
            self._backoff_until = 0.0
            return True
        else:
            self._active_windex = self.profile.windex
            log.warning(f"Could not read device info for {self.profile.display_name}")
            self.dev_info = {"name": self.profile.display_name, "profile_key": self.profile.key, "fw_version": "Unknown", "serial": "Unknown"}
            self._consecutive_errors = 0
            self._backoff_until = 0.0
            return False

    def read_config(self) -> bytearray:
        return self._ctrl_read(self.profile.wvalue_config, self.profile.config_len)

    def write_config(self, config: bytearray):
        self._ctrl_write(self.profile.wvalue_config, bytes(config))
        if self.profile.off_mute is not None and len(config) > self.profile.off_mute:
            self._last_raw_hw_mute = bool(config[self.profile.off_mute])

    # --- Gain (0 to 75 dB) ---
    def get_gain_db(self, input_idx: int = 0) -> float:
        try:
            cfg = self.read_config()
            raw = struct.unpack_from("<H", cfg, self.profile.off_gain)[0]
            scale = getattr(self.profile, "gain_scale", 256.0)
            return round(raw / scale, 1)
        except Exception:
            return 45.0

    def _dial_mode_from_cfg(self, cfg: bytearray) -> str:
        if self.profile.off_vol_select is None or len(cfg) <= self.profile.off_vol_select:
            return "gain"
        return self.profile.vol_select_map.get(cfg[self.profile.off_vol_select], "gain")

    def set_gain_db(self, gain_db: float, transient: bool = False, input_idx: int = 0):
        try:
            self._steady_gain_db = float(gain_db)
            gain_db = max(0.0, min(self.profile.gain_max_db, float(gain_db)))
            scale = getattr(self.profile, "gain_scale", 256.0)
            raw = int(round(gain_db * scale))
            cfg = self.read_config()
            struct.pack_into("<H", cfg, self.profile.off_gain, raw)
            if transient:
                self._trigger_transient_peek("gain", cfg)
            else:
                curr_mode = self._dial_mode_from_cfg(cfg)
                cfg[self.profile.off_mute] = self._calc_hw_mute_byte(curr_mode)
                self._apply_led_colors_to_config(cfg, active_mode=curr_mode)
                self.write_config(cfg)
                self._last_raw_hw_mute = bool(cfg[self.profile.off_mute])
            self._last_state["gain_db"] = gain_db
        except Exception as e:
            log.warning(f"Failed to set hardware gain: {e}")

    # --- Capacitive Mute & Hardware Per-Mode Mute ---
    def _calc_hw_mute_byte(self, active_mode: str) -> int:
        """
        Hardware Byte 4 (off_mute) controls the physical XLR analog mic preamp relay
        and hardware LED ring mute display mode.
        It should only be 0x01 (Muted) if the active mode currently displayed on the dial is muted.
        This allows Mode 2 (Headphone) and Mode 3 (Balance) to display their true level arcs
        even when Mic (Mode 1) is muted in software.
        """
        return 0x01 if bool(self.get_mode_mute(active_mode)) else 0x00

    def get_mode_mute(self, mode: str) -> bool:
        if mode == "mix":
            return bool(self._mode_mutes.get("gain", False) and self._mode_mutes.get("hp", False))
        return bool(self._mode_mutes.get(mode, False))

    def set_mode_mute(self, mode: str, muted: bool, transient: bool = False, input_idx: int = 0):
        self._mode_mutes[mode] = bool(muted)
        if mode == "mix":
            self._mode_mutes["gain"] = bool(muted)
            self._mode_mutes["hp"] = bool(muted)

        try:
            cfg = self.read_config()
            curr_mode = self._dial_mode_from_cfg(cfg)
            curr_mode_muted = self.get_mode_mute(curr_mode)
            if transient:
                self._trigger_transient_peek(mode, cfg)
            else:
                cfg[self.profile.off_mute] = self._calc_hw_mute_byte(curr_mode)
                self._apply_led_colors_to_config(cfg, active_mode=curr_mode)
                self.write_config(cfg)
                self._last_raw_hw_mute = bool(cfg[self.profile.off_mute])
            self._last_state["mute"] = curr_mode_muted
        except Exception as e:
            log.warning(f"Failed to set hardware mute for mode {mode}: {e}")

    # --- 48V Phantom Power ---
    def get_phantom_power(self, input_idx: int = 0) -> bool:
        if self.profile.off_phantom is None:
            return False
        try:
            cfg = self.read_config()
            return bool(cfg[self.profile.off_phantom])
        except Exception:
            return False

    def set_phantom_power(self, enabled: bool, input_idx: int = 0):
        if self.profile.off_phantom is None:
            return
        try:
            cfg = self.read_config()
            cfg[self.profile.off_phantom] = 0x01 if enabled else 0x00
            self.write_config(cfg)
            self._last_state["phantom_power"] = enabled
            log.info(f"Elgato 48V Phantom Power set to {'ON' if enabled else 'OFF'}")
        except Exception as e:
            log.warning(f"Failed to set 48V phantom power: {e}")

    # --- Clipguard Dual-Stage Limiter ---
    def get_clipguard(self, input_idx: int = 0) -> bool:
        if self.profile.off_clipguard is None:
            return True
        try:
            cfg = self.read_config()
            return bool(cfg[self.profile.off_clipguard])
        except Exception:
            return True

    def set_clipguard(self, enabled: bool, input_idx: int = 0):
        if self.profile.off_clipguard is None:
            return
        try:
            cfg = self.read_config()
            cfg[self.profile.off_clipguard] = 0x01 if enabled else 0x00
            self.write_config(cfg)
            self._last_state["clipguard"] = enabled
        except Exception as e:
            log.warning(f"Failed to set Clipguard: {e}")

    # --- Enhanced Low-Cut Filter ---
    def get_low_cut(self, input_idx: int = 0) -> str:
        if self.profile.off_low_cut is None:
            return "Off"
        try:
            cfg = self.read_config()
            val = cfg[self.profile.off_low_cut]
            return "Off" if val == 0 else ("80Hz" if val == 1 else "120Hz")
        except Exception:
            return "80Hz"

    def set_low_cut(self, mode: str, input_idx: int = 0):
        if self.profile.off_low_cut is None:
            return
        try:
            val = 0 if mode == "Off" else (1 if mode == "80Hz" else 2)
            cfg = self.read_config()
            cfg[self.profile.off_low_cut] = val
            self.write_config(cfg)
            self._last_state["low_cut"] = mode
        except Exception as e:
            log.warning(f"Failed to set low cut filter: {e}")

    # --- Headphone Volume ---
    def get_headphone_volume_pct(self) -> int:
        try:
            cfg = self.read_config()
            raw = struct.unpack_from(self.profile.hp_fmt, cfg, self.profile.off_hp_vol)[0]
            db = raw / self.profile.hp_scale # -60.0 to 0.0 dB
            pct = int(round((db + 60.0) / 60.0 * 100.0))
            return max(0, min(100, pct))
        except Exception:
            return 70

    def set_headphone_volume_pct(self, pct: int, transient: bool = False):
        try:
            self._steady_hp_pct = int(pct)
            pct = max(0, min(100, pct))
            db = (pct / 100.0 * 60.0) - 60.0
            raw = int(db * self.profile.hp_scale)
            cfg = self.read_config()
            struct.pack_into(self.profile.hp_fmt, cfg, self.profile.off_hp_vol, raw)
            if transient:
                self._trigger_transient_peek("hp", cfg)
            else:
                curr_mode = self._dial_mode_from_cfg(cfg)
                cfg[self.profile.off_mute] = self._calc_hw_mute_byte(curr_mode)
                self._apply_led_colors_to_config(cfg, active_mode=curr_mode)
                self.write_config(cfg)
                self._last_raw_hw_mute = bool(cfg[self.profile.off_mute])
            self._last_state["hp_volume_pct"] = pct
            self._last_state["hp_pct"] = pct
        except Exception as e:
            log.warning(f"Failed to set headphone volume: {e}")

    # --- Monitor Mix (Crossfade: 0% Mic to 100% PC) ---
    def get_monitor_mix(self) -> int:
        if self.profile.off_monitor_mix is None:
            return 50
        try:
            cfg = self.read_config()
            raw = struct.unpack_from("<H", cfg, self.profile.off_monitor_mix)[0]
            hw_pct = raw >> 8
            # Invert hardware register (0x0000 = 100% PC Right, 0x6400 = 100% Mic Left)
            return max(0, min(100, 100 - hw_pct))
        except Exception:
            return 50

    def set_monitor_mix(self, pct: int, transient: bool = False):
        if self.profile.off_monitor_mix is None:
            return
        try:
            self._steady_mix_pct = int(pct)
            pct = max(0, min(100, int(pct)))
            hw_pct = 100 - pct
            raw = hw_pct << 8
            cfg = self.read_config()
            struct.pack_into("<H", cfg, self.profile.off_monitor_mix, raw)
            if transient:
                self._trigger_transient_peek("mix", cfg)
            else:
                curr_mode = self._dial_mode_from_cfg(cfg)
                cfg[self.profile.off_mute] = self._calc_hw_mute_byte(curr_mode)
                self._apply_led_colors_to_config(cfg, active_mode=curr_mode)
                self.write_config(cfg)
                self._last_raw_hw_mute = bool(cfg[self.profile.off_mute])
            self._last_state["monitor_mix_pct"] = pct
            self._last_state["monitor_mix"] = pct
        except Exception as e:
            log.warning(f"Failed to set monitor mix: {e}")

    # --- Low-Impedance Mode ---
    def get_low_impedance(self) -> bool:
        if self.profile.off_low_z is None:
            return False
        try:
            cfg = self.read_config()
            return bool(cfg[self.profile.off_low_z])
        except Exception:
            return False

    def set_low_impedance(self, enabled: bool):
        if self.profile.off_low_z is None:
            return
        try:
            cfg = self.read_config()
            cfg[self.profile.off_low_z] = 0x01 if enabled else 0x00
            self.write_config(cfg)
            self._last_state["low_z"] = enabled
        except Exception as e:
            log.warning(f"Failed to set low impedance mode: {e}")

    # --- Dial Mode & Transient LED Peek ---
    def get_dial_mode(self) -> str:
        if self.profile.off_vol_select is None:
            return "gain"
        try:
            cfg = self.read_config()
            val = cfg[self.profile.off_vol_select]
            return self.profile.vol_select_map.get(val, "gain")
        except Exception:
            return "gain"

    def set_dial_mode(self, mode: str, permanent: bool = True):
        if self.profile.off_vol_select is None:
            return
        rev_map = {v: k for k, v in self.profile.vol_select_map.items()}
        val = rev_map.get(mode)
        if val is None:
            return
        try:
            cfg = self.read_config()
            cfg[self.profile.off_vol_select] = val
            is_mode_muted = self.get_mode_mute(mode)
            cfg[self.profile.off_mute] = self._calc_hw_mute_byte(mode)
            if permanent:
                self._steady_dial_mode = mode
                self._cancel_revert_timer()
            self._apply_led_colors_to_config(cfg, active_mode=mode)
            self.write_config(cfg)
            self._last_raw_hw_mute = bool(cfg[self.profile.off_mute])
            self._last_state["dial_mode"] = mode
            self._last_state["mute"] = is_mode_muted
        except Exception as e:
            log.warning(f"Failed to set dial mode: {e}")

    def _trigger_transient_peek(self, target_mode: str, cfg: bytearray):
        """Temporarily illuminates target mode and reverts after 2.0s."""
        if self.profile.off_vol_select is None:
            self.write_config(cfg)
            return

        current_steady = getattr(self, "_steady_dial_mode", "gain")
        rev_map = {v: k for k, v in self.profile.vol_select_map.items()}
        target_val = rev_map.get(target_mode)

        if target_val is not None:
            cfg[self.profile.off_vol_select] = target_val
            is_target_muted = self.get_mode_mute(target_mode)
            cfg[self.profile.off_mute] = self._calc_hw_mute_byte(target_mode)
            self._apply_led_colors_to_config(cfg, active_mode=target_mode)

        if target_mode != current_steady:
            self._is_peeking = True
            self._peek_mode = target_mode
            if self._revert_timer and self._revert_timer.is_alive():
                self._revert_timer.cancel()
            self._revert_timer = threading.Timer(2.0, self._revert_to_steady_mode)
            self._revert_timer.daemon = True
            self._revert_timer.start()
        else:
            self._is_peeking = False
            self._peek_mode = None
            if self._revert_timer and self._revert_timer.is_alive():
                self._revert_timer.cancel()
            self._revert_timer = None

        self.write_config(cfg)
        self._last_raw_hw_mute = bool(cfg[self.profile.off_mute])
        self._last_state["dial_mode"] = target_mode
        self._last_state["mute"] = bool(self.get_mode_mute(target_mode))

    def _revert_to_steady_mode(self):
        try:
            self._is_peeking = False
            self._peek_mode = None
            steady = getattr(self, "_steady_dial_mode", "gain")
            rev_map = {v: k for k, v in self.profile.vol_select_map.items()}
            val = rev_map.get(steady)
            if val is not None and self.profile.off_vol_select is not None:
                cfg = self.read_config()
                cfg[self.profile.off_vol_select] = val
                is_steady_muted = self.get_mode_mute(steady)
                cfg[self.profile.off_mute] = self._calc_hw_mute_byte(steady)
                self._apply_led_colors_to_config(cfg, active_mode=steady)
                self.write_config(cfg)
                self._last_raw_hw_mute = bool(cfg[self.profile.off_mute])
                self._last_state["dial_mode"] = steady
                self._last_state["mute"] = is_steady_muted
                
                # Atomically sync elgato_manager's last_state to prevent false click triggers
                if hasattr(elgato_manager, "last_state") and isinstance(elgato_manager.last_state, dict):
                    elgato_manager.last_state["dial_mode"] = steady
                    elgato_manager.last_state["mute"] = is_steady_muted
        except Exception as e:
            log.debug(f"Transient revert ignored: {e}")

    def _cancel_revert_timer(self):
        timer = getattr(self, "_revert_timer", None)
        if timer and timer.is_alive():
            timer.cancel()
        self._revert_timer = None
        self._is_peeking = False
        self._peek_mode = None

    def turn_off_leds_for_suspend(self):
        """
        Extinguishes all hardware LEDs (RGB dial ring, mute ring, mode selection icons, and 48V phantom LED)
        before system suspend so the device remains dark during sleep when USB standby power is active.
        """
        self._cancel_revert_timer()
        self._is_peeking = False

        try:
            cfg = self.read_config()
            if not cfg or len(cfg) < self.profile.config_len:
                return

            p = self.profile

            # 1. Extinguish RGB mute ring (set to 0, 0, 0)
            if p.off_rgb_mute is not None:
                cfg[p.off_rgb_mute] = 0x00
                cfg[p.off_rgb_mute + 1] = 0x00
                cfg[p.off_rgb_mute + 2] = 0x00

            # 2. Extinguish RGB dial ring / meter zones (all 9 bytes to 0)
            if p.off_rgb_ring is not None:
                for off in [p.off_rgb_ring, p.off_rgb_ring + 3, p.off_rgb_ring + 6]:
                    if off + 2 < len(cfg):
                        cfg[off] = 0x00
                        cfg[off + 1] = 0x00
                        cfg[off + 2] = 0x00

            # 3. Extinguish mode indicator icons (Gain, Headphone, Mix Balance)
            if p.off_vol_select is not None:
                cfg[p.off_vol_select] = 0x00

            # 4. Extinguish 48V phantom power LED
            if p.off_phantom is not None:
                cfg[p.off_phantom] = 0x00

            # 5. Ensure physical analog mute relay is engaged (open/muted to protect against pops)
            if p.off_mute is not None:
                cfg[p.off_mute] = 0x01
                self._last_raw_hw_mute = True

            self.write_config(cfg)
            log.info(f"[WaveController.ElgatoWave] Extinguished all LEDs and engaged sleep mute on {p.display_name}.")
        except Exception as e:
            log.warning(f"[WaveController.ElgatoWave] Failed to turn off LEDs for suspend: {e}")

    # --- Hardware RGB LED Ring Customization ---
    def set_led_colors(self, colors: Dict[str, str]):
        """Sets RGB hex colors for 'gain', 'hp', 'mix', 'mute'."""
        self._led_colors.update(colors)
        try:
            cfg = self.read_config()
            current_mode = self.get_dial_mode()
            self._apply_led_colors_to_config(cfg, active_mode=current_mode)
            self.write_config(cfg)
        except Exception as e:
            log.warning(f"Failed to set LED colors: {e}")

    def apply_mode_color(self, mode: str):
        try:
            cfg = self.read_config()
            self._apply_led_colors_to_config(cfg, active_mode=mode)
            self.write_config(cfg)
        except Exception as e:
            log.warning(f"Failed to apply mode color: {e}")

    def _apply_led_colors_to_config(self, cfg: bytearray, active_mode: str = "gain"):
        if self.profile.off_rgb_mute is not None:
            mute_hex = self._led_colors.get("mute", "#FF0000").lstrip("#")
            if len(mute_hex) == 6:
                try:
                    mr, mg, mb = int(mute_hex[0:2], 16), int(mute_hex[2:4], 16), int(mute_hex[4:6], 16)
                    cfg[self.profile.off_rgb_mute] = mr
                    cfg[self.profile.off_rgb_mute + 1] = mg
                    cfg[self.profile.off_rgb_mute + 2] = mb
                except Exception:
                    pass

        if self.profile.off_rgb_ring is not None:
            color_hex = self._led_colors.get(active_mode, "#FFFFFF").lstrip("#")
            if len(color_hex) == 6:
                try:
                    r, g, b = int(color_hex[0:2], 16), int(color_hex[2:4], 16), int(color_hex[4:6], 16)
                    for off in [self.profile.off_rgb_ring, self.profile.off_rgb_ring + 3, self.profile.off_rgb_ring + 6]:
                        if off + 2 < len(cfg):
                            cfg[off] = r
                            cfg[off + 1] = g
                            cfg[off + 2] = b
                except Exception:
                    pass

    def apply_full_config(self, hw_settings: Dict[str, Any], led_colors: Dict[str, str] = None, hardware_mute: bool = False) -> bool:
        """
        Atomically applies all hardware settings (gain, monitor mix, headphone volume, 48V phantom power,
        clipguard, low-cut filter, low impedance, dial mode, and LED colors) in a SINGLE USB control transfer.
        Provides sub-millisecond restoration and completely eliminates microphone feedback on resume.
        """
        try:
            cfg = self.read_config()
            if not cfg or len(cfg) < self.profile.config_len:
                return False

            p = self.profile

            # 1. 48V Phantom Power
            if p.off_phantom is not None:
                phantom = bool(hw_settings.get("phantom_power", False))
                cfg[p.off_phantom] = 0x01 if phantom else 0x00
                self._last_state["phantom_power"] = phantom

            # 2. Hardware Preamp Gain
            saved_gain = hw_settings.get("gain_db", self._steady_gain_db)
            gain_db = max(0.0, min(p.gain_max_db, float(saved_gain)))
            self._steady_gain_db = gain_db
            scale = getattr(p, "gain_scale", 256.0)
            raw_gain = int(round(gain_db * scale))
            struct.pack_into("<H", cfg, p.off_gain, raw_gain)
            self._last_state["gain_db"] = gain_db

            # 3. Clipguard Dual-Stage Limiter
            if p.off_clipguard is not None:
                cg = bool(hw_settings.get("clipguard", True))
                cfg[p.off_clipguard] = 0x01 if cg else 0x00
                self._last_state["clipguard"] = cg

            # 4. Low-Cut Filter
            if p.off_low_cut is not None:
                lc = str(hw_settings.get("low_cut", "80Hz"))
                val = 0 if lc == "Off" else (1 if lc == "80Hz" else 2)
                cfg[p.off_low_cut] = val
                self._last_state["low_cut"] = lc

            # 5. Low Impedance Mode
            if p.off_low_z is not None:
                lz = bool(hw_settings.get("low_impedance", False))
                cfg[p.off_low_z] = 0x01 if lz else 0x00
                self._last_state["low_z"] = lz

            # 6. Headphone Volume
            saved_hp = hw_settings.get("headphone_volume", self._steady_hp_pct)
            hp_pct = max(0, min(100, int(round(float(saved_hp)))))
            self._steady_hp_pct = hp_pct
            hp_db = (hp_pct / 100.0 * 60.0) - 60.0
            raw_hp = int(hp_db * p.hp_scale)
            struct.pack_into(p.hp_fmt, cfg, p.off_hp_vol, raw_hp)
            self._last_state["hp_volume_pct"] = hp_pct
            self._last_state["hp_pct"] = hp_pct

            # 7. Monitor Mix Crossfade (0% Mic to 100% PC)
            if p.off_monitor_mix is not None:
                saved_mix = hw_settings.get("monitor_mix", self._steady_mix_pct)
                mix_pct = max(0, min(100, int(round(float(saved_mix)))))
                self._steady_mix_pct = mix_pct
                hw_pct = 100 - mix_pct
                raw_mix = hw_pct << 8
                struct.pack_into("<H", cfg, p.off_monitor_mix, raw_mix)
                self._last_state["monitor_mix_pct"] = mix_pct
                self._last_state["monitor_mix"] = mix_pct

            # 8. Dial Mode
            steady_mode = getattr(self, "_steady_dial_mode", "gain")
            if p.off_vol_select is not None:
                rev_map = {v: k for k, v in p.vol_select_map.items()}
                val = rev_map.get(steady_mode, 0x01)
                cfg[p.off_vol_select] = val
                self._last_state["dial_mode"] = steady_mode

            # 9. Mode Mutes & Hardware Mute Byte
            self._mode_mutes["gain"] = bool(hardware_mute)
            self._mode_mutes["hp"] = False
            self._mode_mutes["mix"] = False
            if p.off_mute is not None:
                cfg[p.off_mute] = self._calc_hw_mute_byte(steady_mode)
                self._last_raw_hw_mute = bool(cfg[p.off_mute])
            self._last_state["mute"] = self.get_mode_mute(steady_mode)

            # 10. LED Colors
            if led_colors:
                self._led_colors.update(led_colors)
            self._apply_led_colors_to_config(cfg, active_mode=steady_mode)

            # Single atomic USB write
            self.write_config(cfg)

            # Synchronize elgato_manager's snapshot to avoid false diff triggers on resume
            if hasattr(elgato_manager, "last_state") and isinstance(elgato_manager.last_state, dict):
                elgato_manager.last_state.update(self._last_state)

            log.info(f"Elgato {p.display_name} full configuration applied atomically (Gain={gain_db}dB, HP={hp_pct}%, Mix={mix_pct if p.off_monitor_mix else 'N/A'}%)")
            return True
        except Exception as e:
            log.warning(f"Failed to apply full config atomically: {e}")
            return False

    def get_all_state(self) -> Dict[str, Any]:
        try:
            cfg = self.read_config()
            raw_gain = struct.unpack_from("<H", cfg, self.profile.off_gain)[0]
            scale = getattr(self.profile, "gain_scale", 256.0)
            read_gain_db = round(raw_gain / scale, 1)

            dial_mode = "gain"
            if self.profile.off_vol_select is not None and len(cfg) > self.profile.off_vol_select:
                dial_mode = self.profile.vol_select_map.get(cfg[self.profile.off_vol_select], "gain")

            raw_hw_mute = bool(cfg[self.profile.off_mute]) if len(cfg) > self.profile.off_mute else False
            if self._last_raw_hw_mute is None:
                self._last_raw_hw_mute = raw_hw_mute
            elif raw_hw_mute != self._last_raw_hw_mute:
                # User physically touched capacitive mute button on hardware
                active_mode = dial_mode
                if active_mode == "mix":
                    self._mode_mutes["gain"] = raw_hw_mute
                    self._mode_mutes["hp"] = raw_hw_mute
                    self._mode_mutes["mix"] = raw_hw_mute
                else:
                    self._mode_mutes[active_mode] = raw_hw_mute
                self._last_raw_hw_mute = raw_hw_mute

            mute = self.get_mode_mute(dial_mode)

            raw_hp = struct.unpack_from(self.profile.hp_fmt, cfg, self.profile.off_hp_vol)[0]
            hp_db = raw_hp / self.profile.hp_scale
            read_hp_pct = max(0, min(100, int(round((hp_db + 60.0) / 60.0 * 100.0))))

            monitor_mix = 50
            if self.profile.off_monitor_mix is not None and len(cfg) >= self.profile.off_monitor_mix + 2:
                raw_mix = struct.unpack_from("<H", cfg, self.profile.off_monitor_mix)[0]
                hw_pct = raw_mix >> 8
                read_mix_pct = max(0, min(100, 100 - hw_pct))
            else:
                read_mix_pct = 50

            gain_db = read_gain_db
            hp_pct = read_hp_pct
            monitor_mix = read_mix_pct

            low_z = False
            if self.profile.off_low_z is not None and len(cfg) > self.profile.off_low_z:
                low_z = bool(cfg[self.profile.off_low_z])

            phantom = False
            if self.profile.off_phantom is not None and len(cfg) > self.profile.off_phantom:
                phantom = bool(cfg[self.profile.off_phantom])

            clipguard = True
            if self.profile.off_clipguard is not None and len(cfg) > self.profile.off_clipguard:
                clipguard = bool(cfg[self.profile.off_clipguard])

            low_cut = "80Hz"
            if self.profile.off_low_cut is not None and len(cfg) > self.profile.off_low_cut:
                val = cfg[self.profile.off_low_cut]
                low_cut = "Off" if val == 0 else ("80Hz" if val == 1 else "120Hz")

            return {
                "connected": True,
                "name": self.profile.display_name,
                "profile_key": self.profile.key,
                "gain_max_db": float(self.profile.gain_max_db),
                "capabilities": self.profile.capabilities,
                "gain_db": gain_db,
                "mute": mute,
                "phantom_power": phantom,
                "clipguard": clipguard,
                "low_cut": low_cut,
                "hp_volume_pct": hp_pct,
                "monitor_mix_pct": monitor_mix,
                "dial_mode": dial_mode,
                "low_impedance": low_z,
                "led_colors": dict(self._led_colors),
                "mode_mutes": dict(self._mode_mutes),
                "serial": self.dev_info.get("serial", ""),
                "fw_version": self.dev_info.get("fw_version", ""),
            }
        except Exception as e:
            log.debug(f"[ElgatoWave] get_all_state failed: {e}")
            return {"connected": False}


class ElgatoWaveFxMk2Device(ElgatoWaveDevice):
    """
    Native USB Vendor Control driver for Elgato Wave FX / MK.2 hardware
    (Wave XLR MK.2 0fd9:00b6, XLR Dock MK.2 0fd9:00c7).

    Communicates over Vendor Interface 3 (AltSetting 0, no kernel audio driver detach)
    using bmRequestType=0xC1/0x41, bRequest=0x01, wIndex=0x0203 (FW >= 1.0.15) or 0x0103 (FW 1.0.0):
      - Block 0x0000 (117 B): Identity (API version, FW version, ASCII serial)
      - Block 0x0001 (6 B):   Monitor Mix Crossfade (byte 0: 0=Mic .. 200=PC)
      - Block 0x0004 (38 B):  Input Settings + Wave FX DSP (Gain 0-80 dB, Mute, 48V,
                              Low-Cut, Expander, Voice Tune + Strength, Compressor,
                              ClipGuard 2.0, Hardware Gain Lock)
      - Block 0x0005 (2 B):   Headphone Volume (-byte0/4.0 dB) & Low-Z IEM mode (byte1 & 0x02)
    """

    def __init__(self, profile: ElgatoProfile):
        super().__init__(profile)
        self._fw_tuple: Tuple[int, int, int] = (0, 0, 0)
        self._limiter_mode: bool = False  # True on FW >= 1.0.15 (0x10 ClipGuard OFF, 0x04 Gain Lock)
        self._hw_gain_lock: bool = False
        self._has_led_block: bool = False
        self._led_len: int = MK2_LED_LEN_FW1015

    def _vendor_transfer(self, rt: int, wvalue: int, buf, length: int, timeout_ms: int = 800) -> int:
        if self._emu_mode:
            out_hex = bytes(buf[:length]).hex() if rt == RT_VENDOR_OUT else ""
            resp = _emu_rpc({
                "cmd": "control_transfer",
                "rt": rt,
                "req": VREQ_MK2,
                "wvalue": wvalue,
                "windex": self._active_windex,
                "length": length,
                "data_hex": out_hex,
            })
            if not resp:
                return -4
            ret = int(resp.get("ret", -4))
            if ret >= 0 and rt == RT_VENDOR_IN:
                raw = bytes.fromhex(resp.get("data_hex", ""))
                n = min(ret, length, len(raw))
                for i in range(n):
                    buf[i] = raw[i]
                return n
            return ret
        if not self._handle or not _lib:
            raise RuntimeError("Device not connected")
        with self._lock:
            if not self._handle or not _lib:
                raise RuntimeError("Device disconnected during transfer")
            ret = _lib.libusb_control_transfer(
                self._handle, rt, VREQ_MK2, wvalue, self._active_windex, buf, length, timeout_ms
            )
            # XLR Dock MK.2 occasionally returns LIBUSB_ERROR_IO (-1) while audio is actively streaming;
            # one immediate retry recovers cleanly without dropping the USB handle.
            if ret == -1:
                ret = _lib.libusb_control_transfer(
                    self._handle, rt, VREQ_MK2, wvalue, self._active_windex, buf, length, timeout_ms
                )
        return ret

    def _read_block(self, block: int, length: int, min_used: int = 1, is_probing: bool = False) -> bytearray:
        now = time.time()
        if now < self._backoff_until and not is_probing:
            raise RuntimeError(f"USB circuit breaker backoff active ({self._backoff_until - now:.1f}s remaining)")
        buf = (ctypes.c_ubyte * length)()
        ret = self._vendor_transfer(RT_VENDOR_IN, block, buf, length)
        if ret < 0:
            if not is_probing:
                self._consecutive_errors += 1
                if self._consecutive_errors >= 3 or ret in (-4, -99):
                    log.warning(f"Elgato {self.profile.display_name} USB connection lost (error {ret}). Releasing handle for auto-recovery.")
                    self.disconnect()
                    raise RuntimeError(f"USB connection lost (error {ret})")
            raise RuntimeError(f"MK.2 read block 0x{block:04X} failed (error {ret})")
        if ret < min_used:
            raise RuntimeError(f"MK.2 read block 0x{block:04X} short ({ret} < {min_used})")
        self._consecutive_errors = 0
        self._backoff_until = 0.0
        return bytearray(buf[:ret])

    def _write_block(self, block: int, data: bytes):
        now = time.time()
        if now < self._backoff_until:
            raise RuntimeError(f"USB circuit breaker backoff active ({self._backoff_until - now:.1f}s remaining)")
        buf = (ctypes.c_ubyte * len(data))(*data)
        ret = self._vendor_transfer(RT_VENDOR_OUT, block, buf, len(data))
        if ret < 0:
            self._consecutive_errors += 1
            if self._consecutive_errors >= 3 or ret in (-4, -99):
                log.warning(f"Elgato {self.profile.display_name} USB connection lost (error {ret}). Releasing handle for auto-recovery.")
                self.disconnect()
                raise RuntimeError(f"USB connection lost (error {ret})")
            raise RuntimeError(f"MK.2 write block 0x{block:04X} failed (error {ret})")
        self._consecutive_errors = 0
        self._backoff_until = 0.0

    def _modify_block(self, block: int, length: int, min_used: int, mutator):
        with self._lock:
            b = self._read_block(block, length, min_used=min_used)
            mutator(b)
            self._write_block(block, bytes(b))
            return b

    def _probe_bank(self, windex: int) -> bool:
        self._active_windex = windex
        for block, length in (
            (MK2_BLOCK_SETTINGS, MK2_SETTINGS_LEN),
            (MK2_BLOCK_HP, MK2_HP_LEN),
            (MK2_BLOCK_CROSSFADE, MK2_CROSSFADE_LEN),
        ):
            try:
                data = self._read_block(block, length, min_used=length, is_probing=True)
                if len(data) != length:
                    return False
            except Exception:
                return False
        return True

    def _read_initial_info(self) -> bool:
        candidates = list(getattr(self.profile, "windex_candidates", (0x0203, 0x0103)))
        selected = None
        for cand in candidates:
            if self._probe_bank(cand):
                selected = cand
                break
        if selected is None:
            log.warning(f"Could not probe MK.2 control bank for {self.profile.display_name}")
            return False

        self._active_windex = selected
        api_ver = "2.5"
        fw_ver = "Unknown"
        serial = "Unknown"
        self._fw_tuple = (0, 0, 0)
        try:
            ident = self._read_block(MK2_BLOCK_IDENTITY, MK2_IDENTITY_LEN, min_used=8, is_probing=True)
            if len(ident) >= 2:
                api_ver = f"{ident[0]}.{ident[1]}"
            if len(ident) >= 8:
                self._fw_tuple = (int(ident[5]), int(ident[6]), int(ident[7]))
                fw_ver = f"{ident[5]}.{ident[6]}.{ident[7]}"
            if len(ident) >= 51:
                raw_ser = bytes(ident[35:51]).split(b"\x00", 1)[0]
                decoded = raw_ser.decode("ascii", errors="ignore").strip()
                if decoded:
                    serial = decoded
        except Exception as e:
            log.debug(f"[ElgatoWave.MK2] Identity block read note: {e}")

        # Firmware >= 1.0.15 uses byte 2 bit 0x10 for ClipGuard OFF and 0x04 for Hardware Gain Lock
        self._limiter_mode = self._fw_tuple >= (1, 0, 15)

        try:
            s = self._read_block(MK2_BLOCK_SETTINGS, MK2_SETTINGS_LEN, min_used=11, is_probing=True)
            if self._limiter_mode:
                self._hw_gain_lock = bool(s[2] & MK2_GAIN_LOCK_MASK)
            self._last_raw_hw_mute = bool(s[1] & MK2_FLAG_MUTE)
            self._mode_mutes["gain"] = self._last_raw_hw_mute
        except Exception:
            pass

        # Probe Block 0x0016 LED ring / brightness / dial-mode register on verified RGB-ring MK.2 models
        self._has_led_block = False
        self._led_len = MK2_LED_LEN_FW1015 if self._limiter_mode else MK2_LED_LEN_FW100
        if self.profile.off_rgb_ring is not None:
            try:
                led_raw = self._read_block(MK2_BLOCK_LED, self._led_len, min_used=MK2_LED_LEN_FW100, is_probing=True)
                self._led_len = len(led_raw)
                self._has_led_block = self._led_len >= MK2_LED_LEN_FW100
                decoded_led = decode_mk2_led_block(led_raw, self.profile.vol_select_map)
                if decoded_led:
                    self._led_colors.update(decoded_led.get("led_colors") or {})
                    self._led_brightness_pct = int(decoded_led.get("led_brightness_pct", 100))
                    self._led_inner_brightness_pct = int(decoded_led.get("led_inner_brightness_pct", 100))
                    self._steady_dial_mode = str(decoded_led.get("dial_mode", "gain"))
            except Exception as e:
                log.debug(f"[ElgatoWave.MK2] LED Block 0x0016 probe note: {e}")

        self.dev_info = {
            "name": self.profile.display_name,
            "profile_key": self.profile.key,
            "api_version": api_ver,
            "fw_version": fw_ver,
            "serial": serial,
            "windex": f"0x{self._active_windex:04X}",
        }
        log.info(
            f"Elgato {self.profile.display_name} (Wave FX MK.2) Info -> FW: {fw_ver}, Serial: {serial} "
            f"(wIndex=0x{self._active_windex:04X}, limiter_mode={self._limiter_mode}, "
            f"led_block={self._led_len if self._has_led_block else 0}B)"
        )
        return True

    def _hp_byte_to_pct(self, raw_hp: int) -> int:
        db = -float(raw_hp) / 4.0  # 0.0 dB (0x00) down to -60.0 dB (0xF0)
        return max(0, min(100, int(round((db + 60.0) / 60.0 * 100.0))))

    def _pct_to_hp_byte(self, pct: int) -> int:
        pct = max(0, min(100, int(round(pct))))
        db = (pct / 100.0 * 60.0) - 60.0  # -60.0 .. 0.0 dB
        return max(0, min(240, int(round(-db * 4.0))))

    def _settings_block_for_input(self, input_idx: int = 0) -> int:
        idx = max(0, int(input_idx or 0))
        if idx > 0 and idx < int(getattr(self.profile, "input_channels", 1)):
            return MK2_BLOCK_SETTINGS + (idx << 4)
        return MK2_BLOCK_SETTINGS

    def _decode_settings_block(self, s: bytearray) -> Dict[str, Any]:
        cg_mask = MK2_LIMITER_OFF_MASK if self._limiter_mode else MK2_CLIPGUARD_OFF_LEGACY
        eq_data = decode_mk2_eq(s) if len(s) >= MK2_SETTINGS_LEN else {"enabled": False, "bands": []}
        dyn_data = decode_mk2_dynamics(s) if len(s) >= 18 else {"expander": {}, "compressor": {}}
        return {
            "gain_db": float(s[0]),
            "mute": bool(s[1] & MK2_FLAG_MUTE),
            "phantom_power": bool(s[1] & MK2_FLAG_PHANTOM) if self.profile.off_phantom is not None else False,
            "low_cut": "80Hz" if bool(s[1] & self._low_cut_flag()) else "Off",
            "clipguard": (s[2] & cg_mask) == 0,
            "expander": bool(s[1] & MK2_FLAG_EXPANDER),
            "voice_tune": bool(s[1] & MK2_FLAG_VOICE_TUNE),
            "voice_tune_strength": int(s[10]),
            "compressor": bool(s[1] & MK2_FLAG_COMPRESSOR),
            "hw_gain_lock": bool(s[2] & MK2_GAIN_LOCK_MASK) if self._limiter_mode else False,
            "hw_eq_enabled": bool(eq_data.get("enabled", False)),
            "hw_eq_bands": eq_data.get("bands", []),
            "hw_expander_params": dyn_data.get("expander", {}),
            "hw_compressor_params": dyn_data.get("compressor", {}),
        }

    def get_gain_db(self, input_idx: int = 0) -> float:
        try:
            blk = self._settings_block_for_input(input_idx)
            s = self._read_block(blk, MK2_SETTINGS_LEN, min_used=11)
            return float(s[0])
        except Exception:
            return float(self._steady_gain_db)

    def set_gain_db(self, gain_db: float, transient: bool = False, input_idx: int = 0):
        try:
            val = max(0, min(int(round(self.profile.gain_max_db)), int(round(float(gain_db)))))
            idx = max(0, int(input_idx or 0))
            if idx == 0:
                self._steady_gain_db = float(val)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, lambda b: b.__setitem__(0, val))
            if idx == 0:
                self._last_state["gain_db"] = float(val)
        except Exception as e:
            log.warning(f"Failed to set MK.2 hardware gain (input {input_idx}): {e}")

    def set_mode_mute(self, mode: str, muted: bool, transient: bool = False, input_idx: int = 0):
        idx = max(0, int(input_idx or 0))
        if idx == 0:
            self._mode_mutes[mode] = bool(muted)
        if mode in ("gain", "mix"):
            try:
                def _mut(b):
                    b[1] = (b[1] | MK2_FLAG_MUTE) if muted else (b[1] & ~MK2_FLAG_MUTE)
                blk = self._settings_block_for_input(idx)
                self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
                if idx == 0:
                    self._last_raw_hw_mute = bool(muted)
                    self._last_state["mute"] = bool(muted)
            except Exception as e:
                log.warning(f"Failed to set MK.2 mute (input {idx}): {e}")

    def _low_cut_flag(self) -> int:
        # On Wave:3 MK.2 (no 48V phantom power), the low-cut bit sits at bit 0x02 (MK2_FLAG_PHANTOM).
        if self.profile.key == "wave3_mk2":
            return MK2_FLAG_PHANTOM
        return MK2_FLAG_LOW_CUT

    def get_phantom_power(self, input_idx: int = 0) -> bool:
        if self.profile.off_phantom is None:
            return False
        try:
            blk = self._settings_block_for_input(input_idx)
            s = self._read_block(blk, MK2_SETTINGS_LEN, min_used=11)
            return bool(s[1] & MK2_FLAG_PHANTOM)
        except Exception:
            return False

    def set_phantom_power(self, enabled: bool, input_idx: int = 0):
        if self.profile.off_phantom is None:
            return
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                b[1] = (b[1] | MK2_FLAG_PHANTOM) if enabled else (b[1] & ~MK2_FLAG_PHANTOM)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
            if idx == 0:
                self._last_state["phantom_power"] = bool(enabled)
            log.info(
                f"Elgato {self.profile.display_name} Input {idx + 1} 48V Phantom Power set to {'ON' if enabled else 'OFF'}"
            )
        except Exception as e:
            log.warning(f"Failed to set MK.2 48V phantom power (input {idx}): {e}")

    def get_clipguard(self, input_idx: int = 0) -> bool:
        try:
            blk = self._settings_block_for_input(input_idx)
            s = self._read_block(blk, MK2_SETTINGS_LEN, min_used=11)
            mask = MK2_LIMITER_OFF_MASK if self._limiter_mode else MK2_CLIPGUARD_OFF_LEGACY
            return (s[2] & mask) == 0
        except Exception:
            return True

    def set_clipguard(self, enabled: bool, input_idx: int = 0):
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                if self._limiter_mode:
                    # Preserve this input block's existing MK2_GAIN_LOCK_MASK bit
                    val = b[2] & ~MK2_LIMITER_MODE_MASK
                    if not enabled:
                        val |= MK2_LIMITER_OFF_MASK
                    b[2] = val
                else:
                    b[2] = (b[2] & ~MK2_CLIPGUARD_OFF_LEGACY) if enabled else (b[2] | MK2_CLIPGUARD_OFF_LEGACY)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
            if idx == 0:
                self._last_state["clipguard"] = bool(enabled)
        except Exception as e:
            log.warning(f"Failed to set MK.2 ClipGuard (input {idx}): {e}")

    def get_low_cut(self, input_idx: int = 0) -> str:
        try:
            blk = self._settings_block_for_input(input_idx)
            s = self._read_block(blk, MK2_SETTINGS_LEN, min_used=11)
            return "80Hz" if bool(s[1] & self._low_cut_flag()) else "Off"
        except Exception:
            return "Off"

    def set_low_cut(self, mode: str, input_idx: int = 0):
        enabled = str(mode).strip().lower() not in ("off", "0", "false", "")
        lc_flag = self._low_cut_flag()
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                b[1] = (b[1] | lc_flag) if enabled else (b[1] & ~lc_flag)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
            if idx == 0:
                self._last_state["low_cut"] = "80Hz" if enabled else "Off"
        except Exception as e:
            log.warning(f"Failed to set MK.2 Low-Cut filter (input {idx}): {e}")

    # --- Wave FX Onboard DSP Controls (MK.2 Exclusive) ---
    def set_expander(self, enabled: bool, input_idx: int = 0):
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                b[1] = (b[1] | MK2_FLAG_EXPANDER) if enabled else (b[1] & ~MK2_FLAG_EXPANDER)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
            if idx == 0:
                self._last_state["expander"] = bool(enabled)
        except Exception as e:
            log.warning(f"Failed to set MK.2 Expander (input {idx}): {e}")

    def set_voice_tune(self, enabled: bool, input_idx: int = 0):
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                b[1] = (b[1] | MK2_FLAG_VOICE_TUNE) if enabled else (b[1] & ~MK2_FLAG_VOICE_TUNE)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
            if idx == 0:
                self._last_state["voice_tune"] = bool(enabled)
        except Exception as e:
            log.warning(f"Failed to set MK.2 Voice Tune (input {idx}): {e}")

    def set_voice_tune_strength(self, strength: int, input_idx: int = 0):
        val = max(0, min(100, int(round(strength))))
        idx = max(0, int(input_idx or 0))
        try:
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, lambda b: b.__setitem__(10, val))
            if idx == 0:
                self._last_state["voice_tune_strength"] = val
        except Exception as e:
            log.warning(f"Failed to set MK.2 Voice Tune strength (input {idx}): {e}")

    def set_compressor(self, enabled: bool, input_idx: int = 0):
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                b[1] = (b[1] | MK2_FLAG_COMPRESSOR) if enabled else (b[1] & ~MK2_FLAG_COMPRESSOR)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
            if idx == 0:
                self._last_state["compressor"] = bool(enabled)
        except Exception as e:
            log.warning(f"Failed to set MK.2 Compressor (input {idx}): {e}")

    def set_hardware_gain_lock(self, enabled: bool, input_idx: int = 0):
        self._hw_gain_lock = bool(enabled)
        if not self._limiter_mode:
            return
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                b[2] = (b[2] | MK2_GAIN_LOCK_MASK) if enabled else (b[2] & ~MK2_GAIN_LOCK_MASK)
            blk = self._settings_block_for_input(idx)
            self._modify_block(blk, MK2_SETTINGS_LEN, 11, _mut)
            if idx == 0:
                self._last_state["hw_gain_lock"] = bool(enabled)
        except Exception as e:
            log.warning(f"Failed to set MK.2 Hardware Gain Lock (input {idx}): {e}")

    # --- Wave FX Onboard 4-Band Parametric EQ & Dynamics (FW >= 1.0.15) ---
    def get_eq(self, input_idx: int = 0) -> Dict[str, Any]:
        try:
            blk = self._settings_block_for_input(input_idx)
            s = self._read_block(blk, MK2_SETTINGS_LEN, min_used=MK2_SETTINGS_LEN)
            return decode_mk2_eq(s)
        except Exception as e:
            log.debug(f"Failed to read MK.2 EQ: {e}")
            return {"enabled": False, "bands": []}

    def set_eq(self, enabled: Optional[bool] = None, bands: Optional[list] = None, input_idx: int = 0):
        if not self._limiter_mode:
            return
        idx = max(0, int(input_idx or 0))
        try:
            def _mut(b):
                encode_mk2_eq(b, enabled=enabled, bands=bands)
            blk = self._settings_block_for_input(idx)
            updated = self._modify_block(blk, MK2_SETTINGS_LEN, MK2_SETTINGS_LEN, _mut)
            decoded = decode_mk2_eq(updated)
            if idx == 0:
                self._last_state["hw_eq_enabled"] = decoded["enabled"]
                self._last_state["hw_eq_bands"] = decoded["bands"]
        except Exception as e:
            log.warning(f"Failed to set MK.2 EQ (input {idx}): {e}")

    def get_dynamics(self, input_idx: int = 0) -> Dict[str, Any]:
        try:
            blk = self._settings_block_for_input(input_idx)
            s = self._read_block(blk, MK2_SETTINGS_LEN, min_used=MK2_SETTINGS_LEN)
            return decode_mk2_dynamics(s)
        except Exception as e:
            log.debug(f"Failed to read MK.2 dynamics: {e}")
            return {"expander": {}, "compressor": {}}

    def set_expander_params(self, params: Dict[str, Any], input_idx: int = 0):
        if not self._limiter_mode or not params:
            return
        idx = max(0, int(input_idx or 0))
        try:
            blk = self._settings_block_for_input(idx)
            updated = self._modify_block(
                blk, MK2_SETTINGS_LEN, MK2_SETTINGS_LEN,
                lambda b: encode_mk2_dynamics(b, expander=params),
            )
            if idx == 0:
                self._last_state["hw_expander_params"] = decode_mk2_dynamics(updated)["expander"]
        except Exception as e:
            log.warning(f"Failed to set MK.2 Expander params (input {idx}): {e}")

    def set_compressor_params(self, params: Dict[str, Any], input_idx: int = 0):
        if not self._limiter_mode or not params:
            return
        idx = max(0, int(input_idx or 0))
        try:
            blk = self._settings_block_for_input(idx)
            updated = self._modify_block(
                blk, MK2_SETTINGS_LEN, MK2_SETTINGS_LEN,
                lambda b: encode_mk2_dynamics(b, compressor=params),
            )
            if idx == 0:
                self._last_state["hw_compressor_params"] = decode_mk2_dynamics(updated)["compressor"]
        except Exception as e:
            log.warning(f"Failed to set MK.2 Compressor params (input {idx}): {e}")

    # --- Headphone Volume & Low-Impedance Mode (Block 0x0005) ---
    def get_headphone_volume_pct(self) -> int:
        try:
            hp = self._read_block(MK2_BLOCK_HP, MK2_HP_LEN, min_used=2)
            return self._hp_byte_to_pct(hp[0])
        except Exception:
            return int(self._steady_hp_pct)

    def set_headphone_volume_pct(self, pct: int, transient: bool = False):
        try:
            pct = max(0, min(100, int(round(pct))))
            self._steady_hp_pct = pct
            raw = self._pct_to_hp_byte(pct)
            self._modify_block(MK2_BLOCK_HP, MK2_HP_LEN, 2, lambda b: b.__setitem__(0, raw))
            self._last_state["hp_volume_pct"] = pct
            self._last_state["hp_pct"] = pct
        except Exception as e:
            log.warning(f"Failed to set MK.2 headphone volume: {e}")

    def get_low_impedance(self) -> bool:
        if self.profile.off_low_z is None:
            return False
        try:
            hp = self._read_block(MK2_BLOCK_HP, MK2_HP_LEN, min_used=2)
            return bool(hp[1] & MK2_FLAG_LOW_Z)
        except Exception:
            return False

    def set_low_impedance(self, enabled: bool):
        if self.profile.off_low_z is None:
            return
        try:
            def _mut(b):
                b[1] = (b[1] | MK2_FLAG_LOW_Z) if enabled else (b[1] & ~MK2_FLAG_LOW_Z)
            self._modify_block(MK2_BLOCK_HP, MK2_HP_LEN, 2, _mut)
            self._last_state["low_z"] = bool(enabled)
            self._last_state["low_impedance"] = bool(enabled)
        except Exception as e:
            log.warning(f"Failed to set MK.2 low impedance mode: {e}")

    # --- Monitor Mix Crossfade (Block 0x0001: 0 = 100% Mic .. 200 = 100% PC) ---
    def get_monitor_mix(self) -> int:
        try:
            xf = self._read_block(MK2_BLOCK_CROSSFADE, MK2_CROSSFADE_LEN, min_used=1)
            return max(0, min(100, int(round(xf[0] / 2.0))))
        except Exception:
            return int(self._steady_mix_pct)

    def set_monitor_mix(self, pct: int, transient: bool = False):
        try:
            pct = max(0, min(100, int(round(pct))))
            self._steady_mix_pct = pct
            raw = max(0, min(200, int(round(pct * 2.0))))
            self._modify_block(MK2_BLOCK_CROSSFADE, MK2_CROSSFADE_LEN, 1, lambda b: b.__setitem__(0, raw))
            self._last_state["monitor_mix_pct"] = pct
            self._last_state["monitor_mix"] = pct
        except Exception as e:
            log.warning(f"Failed to set MK.2 monitor mix: {e}")

    # --- LED Ring Customization, Brightness, & Active Dial Mode (Block 0x0016) ---
    def get_dial_mode(self) -> str:
        if self._has_led_block and self._led_len >= MK2_LED_LEN_FW1015:
            try:
                blk = self._read_block(MK2_BLOCK_LED, self._led_len, min_used=MK2_LED_LEN_FW1015)
                mode = self.profile.vol_select_map.get(int(blk[MK2_LED_OFF_DIAL_MODE]), self._steady_dial_mode)
                self._steady_dial_mode = mode
                return mode
            except Exception:
                pass
        return self._steady_dial_mode

    def set_dial_mode(self, mode: str, permanent: bool = True):
        if not (self._has_led_block and self._led_len >= MK2_LED_LEN_FW1015):
            return
        rev = {v: k for k, v in self.profile.vol_select_map.items()}
        code = rev.get(str(mode))
        if code is None:
            return
        try:
            self._modify_block(
                MK2_BLOCK_LED,
                self._led_len,
                MK2_LED_LEN_FW1015,
                lambda b: b.__setitem__(MK2_LED_OFF_DIAL_MODE, code),
            )
            if permanent:
                self._steady_dial_mode = str(mode)
            self._last_state["dial_mode"] = str(mode)
        except Exception as e:
            log.warning(f"Failed to set MK.2 dial mode: {e}")

    def get_led_brightness_pct(self) -> int:
        """Returns Outer LED Ring brightness percentage (5..100%)."""
        if self._has_led_block:
            try:
                blk = self._read_block(MK2_BLOCK_LED, self._led_len, min_used=MK2_LED_LEN_FW100)
                pct = mk2_brightness_byte_to_pct(blk[MK2_LED_OFF_BRIGHTNESS])
                self._led_brightness_pct = pct
                return pct
            except Exception:
                pass
        return int(self._led_brightness_pct)

    def set_led_brightness_pct(self, pct: int):
        """Sets Outer LED Ring brightness (bytes[0..1], hardware-verified)."""
        clamped = max(5, min(100, int(round(float(pct)))))
        self._led_brightness_pct = clamped
        if not self._has_led_block:
            return
        raw_b = mk2_brightness_pct_to_byte(clamped)
        try:
            def _mut(b: bytearray):
                b[MK2_LED_OFF_BRIGHTNESS] = raw_b
                b[MK2_LED_OFF_BRIGHTNESS_OUTER_2] = raw_b

            self._modify_block(MK2_BLOCK_LED, self._led_len, MK2_LED_LEN_FW100, _mut)
            self._last_state["led_brightness_pct"] = clamped
        except Exception as e:
            log.warning(f"Failed to set MK.2 outer LED brightness: {e}")

    def get_led_inner_brightness_pct(self) -> int:
        """Returns Inner LED Ring / Meter brightness percentage (5..100%)."""
        if self._has_led_block:
            try:
                blk = self._read_block(MK2_BLOCK_LED, self._led_len, min_used=MK2_LED_LEN_FW100)
                pct = mk2_brightness_byte_to_pct(blk[MK2_LED_OFF_BRIGHTNESS_INNER])
                self._led_inner_brightness_pct = pct
                return pct
            except Exception:
                pass
        return int(self._led_inner_brightness_pct)

    def set_led_inner_brightness_pct(self, pct: int):
        """Sets Inner LED Ring / Meter & Voice Tune accent brightness (byte[2] + byte[59], hardware-verified)."""
        clamped = max(5, min(100, int(round(float(pct)))))
        self._led_inner_brightness_pct = clamped
        if not self._has_led_block:
            return
        raw_b = mk2_brightness_pct_to_byte(clamped)
        try:
            def _mut(b: bytearray):
                b[MK2_LED_OFF_BRIGHTNESS_INNER] = raw_b
                if len(b) >= MK2_LED_LEN_FW1015:
                    b[MK2_LED_OFF_BRIGHTNESS_EXTRA] = raw_b

            self._modify_block(MK2_BLOCK_LED, self._led_len, MK2_LED_LEN_FW100, _mut)
            self._last_state["led_inner_brightness_pct"] = clamped
        except Exception as e:
            log.warning(f"Failed to set MK.2 inner LED brightness: {e}")

    def set_led_colors(self, colors: Dict[str, str]):
        if not colors:
            return
        self._led_colors.update(colors)
        if not self._has_led_block:
            return
        try:
            self._modify_block(
                MK2_BLOCK_LED,
                self._led_len,
                MK2_LED_LEN_FW100,
                lambda b: encode_mk2_led_colors(b, colors),
            )
            self._last_state["led_colors"] = dict(self._led_colors)
        except Exception as e:
            log.warning(f"Failed to set MK.2 LED colors: {e}")

    def reset_led_defaults(self) -> Dict[str, Any]:
        """Restores factory outer/inner LED ring colors and 100% brightness while preserving live dial mode and unowned bytes."""
        if not self._has_led_block:
            return {
                "led_colors": dict(self._led_colors),
                "led_brightness_pct": int(self._led_brightness_pct),
                "led_inner_brightness_pct": int(self._led_inner_brightness_pct),
            }
        try:
            def _restore(b: bytearray):
                f = MK2_LED_FACTORY_DEFAULT_61
                b[MK2_LED_OFF_BRIGHTNESS:MK2_LED_OFF_BRIGHTNESS_INNER + 1] = f[MK2_LED_OFF_BRIGHTNESS:MK2_LED_OFF_BRIGHTNESS_INNER + 1]
                b[MK2_LED_OFF_MUTE:MK2_LED_OFF_MUTE + 4] = f[MK2_LED_OFF_MUTE:MK2_LED_OFF_MUTE + 4]
                b[MK2_LED_OFF_GAIN_ARC:MK2_LED_OFF_GAIN_VU + 4] = f[MK2_LED_OFF_GAIN_ARC:MK2_LED_OFF_GAIN_VU + 4]
                b[MK2_LED_OFF_HP_A:MK2_LED_OFF_HP_B + 4] = f[MK2_LED_OFF_HP_A:MK2_LED_OFF_HP_B + 4]
                b[MK2_LED_OFF_MIX:MK2_LED_OFF_MIX + 4] = f[MK2_LED_OFF_MIX:MK2_LED_OFF_MIX + 4]
                if len(b) >= MK2_LED_LEN_FW1015:
                    b[MK2_LED_OFF_VT_START:MK2_LED_OFF_BRIGHTNESS_EXTRA + 1] = f[MK2_LED_OFF_VT_START:MK2_LED_OFF_BRIGHTNESS_EXTRA + 1]

            updated = self._modify_block(MK2_BLOCK_LED, self._led_len, MK2_LED_LEN_FW100, _restore)
            decoded = decode_mk2_led_block(updated, self.profile.vol_select_map)
            if decoded:
                self._led_colors.update(decoded.get("led_colors") or {})
                self._led_brightness_pct = int(decoded.get("led_brightness_pct", 100))
                self._led_inner_brightness_pct = int(decoded.get("led_inner_brightness_pct", 100))
                self._last_state["led_colors"] = dict(self._led_colors)
                self._last_state["led_brightness_pct"] = self._led_brightness_pct
                self._last_state["led_inner_brightness_pct"] = self._led_inner_brightness_pct
            return {
                "led_colors": dict(self._led_colors),
                "led_brightness_pct": int(self._led_brightness_pct),
                "led_inner_brightness_pct": int(self._led_inner_brightness_pct),
            }
        except Exception as e:
            log.warning(f"Failed to reset MK.2 LED defaults: {e}")
            return {
                "led_colors": dict(self._led_colors),
                "led_brightness_pct": int(self._led_brightness_pct),
                "led_inner_brightness_pct": int(self._led_inner_brightness_pct),
            }

    def apply_mode_color(self, mode: str):
        # MK.2 firmware stores all mode colors simultaneously in onboard flash (Block 0x0016).
        pass

    def turn_off_leds_for_suspend(self):
        # MK.2 / XLR Dock MK.2 retains its own flash state and handles USB suspend natively;
        # avoid toggling 48V phantom power (which triggers a 12.5s mute hold on FW 1.0.15).
        self._cancel_revert_timer()

    def apply_full_config(self, hw_settings: Dict[str, Any], led_colors: Dict[str, str] = None, hardware_mute: bool = False) -> bool:
        """Applies saved WaveController settings to MK.2 hardware blocks cleanly."""
        try:
            # Read current live blocks first so we preserve untouched DSP/EQ bytes
            s = self._read_block(MK2_BLOCK_SETTINGS, MK2_SETTINGS_LEN, min_used=11)
            hp = self._read_block(MK2_BLOCK_HP, MK2_HP_LEN, min_used=2)
            xf = self._read_block(MK2_BLOCK_CROSSFADE, MK2_CROSSFADE_LEN, min_used=1)

            if "gain_db" in hw_settings:
                gain = max(0, min(int(round(self.profile.gain_max_db)), int(round(float(hw_settings["gain_db"])))))
                s[0] = gain
                self._steady_gain_db = float(gain)

            if "phantom_power" in hw_settings and self.profile.off_phantom is not None:
                s[1] = (s[1] | MK2_FLAG_PHANTOM) if hw_settings["phantom_power"] else (s[1] & ~MK2_FLAG_PHANTOM)
            if "low_cut" in hw_settings:
                lc_on = str(hw_settings["low_cut"]).strip().lower() not in ("off", "0", "false", "")
                lc_flag = self._low_cut_flag()
                s[1] = (s[1] | lc_flag) if lc_on else (s[1] & ~lc_flag)
            if "expander" in hw_settings:
                s[1] = (s[1] | MK2_FLAG_EXPANDER) if hw_settings["expander"] else (s[1] & ~MK2_FLAG_EXPANDER)
            if "voice_tune" in hw_settings:
                s[1] = (s[1] | MK2_FLAG_VOICE_TUNE) if hw_settings["voice_tune"] else (s[1] & ~MK2_FLAG_VOICE_TUNE)
            if "compressor" in hw_settings:
                s[1] = (s[1] | MK2_FLAG_COMPRESSOR) if hw_settings["compressor"] else (s[1] & ~MK2_FLAG_COMPRESSOR)
            if "voice_tune_strength" in hw_settings:
                s[10] = max(0, min(100, int(round(float(hw_settings["voice_tune_strength"])))))

            if "exclusive_mic_lock" in hw_settings and self._limiter_mode:
                self._hw_gain_lock = bool(hw_settings["exclusive_mic_lock"])
                s[2] = (s[2] | MK2_GAIN_LOCK_MASK) if self._hw_gain_lock else (s[2] & ~MK2_GAIN_LOCK_MASK)

            if "clipguard" in hw_settings:
                cg_on = bool(hw_settings["clipguard"])
                if self._limiter_mode:
                    val = s[2] & ~MK2_LIMITER_MODE_MASK
                    if not cg_on:
                        val |= MK2_LIMITER_OFF_MASK
                    s[2] = val
                else:
                    s[2] = (s[2] & ~MK2_CLIPGUARD_OFF_LEGACY) if cg_on else (s[2] | MK2_CLIPGUARD_OFF_LEGACY)

            s[1] = (s[1] | MK2_FLAG_MUTE) if hardware_mute else (s[1] & ~MK2_FLAG_MUTE)
            self._write_block(MK2_BLOCK_SETTINGS, bytes(s))

            if "headphone_volume" in hw_settings:
                hp_pct = max(0, min(100, int(round(float(hw_settings["headphone_volume"])))))
                hp[0] = self._pct_to_hp_byte(hp_pct)
                self._steady_hp_pct = hp_pct
            if "low_impedance" in hw_settings and self.profile.off_low_z is not None:
                hp[1] = (hp[1] | MK2_FLAG_LOW_Z) if hw_settings["low_impedance"] else (hp[1] & ~MK2_FLAG_LOW_Z)
            self._write_block(MK2_BLOCK_HP, bytes(hp))

            if "monitor_mix" in hw_settings:
                mix_pct = max(0, min(100, int(round(float(hw_settings["monitor_mix"])))))
                xf[0] = max(0, min(200, int(round(mix_pct * 2.0))))
                self._steady_mix_pct = mix_pct
                self._write_block(MK2_BLOCK_CROSSFADE, bytes(xf))

            if self._has_led_block and (
                led_colors
                or "led_brightness_pct" in hw_settings
                or "led_inner_brightness_pct" in hw_settings
            ):
                try:
                    led_blk = self._read_block(MK2_BLOCK_LED, self._led_len, min_used=MK2_LED_LEN_FW100)
                    if led_colors:
                        self._led_colors.update(led_colors)
                        encode_mk2_led_colors(led_blk, led_colors)
                    if "led_brightness_pct" in hw_settings:
                        bpct = max(5, min(100, int(round(float(hw_settings["led_brightness_pct"])))))
                        self._led_brightness_pct = bpct
                        raw_o = mk2_brightness_pct_to_byte(bpct)
                        led_blk[MK2_LED_OFF_BRIGHTNESS] = raw_o
                        led_blk[MK2_LED_OFF_BRIGHTNESS_OUTER_2] = raw_o
                    if "led_inner_brightness_pct" in hw_settings:
                        ipct = max(5, min(100, int(round(float(hw_settings["led_inner_brightness_pct"])))))
                        self._led_inner_brightness_pct = ipct
                        raw_i = mk2_brightness_pct_to_byte(ipct)
                        led_blk[MK2_LED_OFF_BRIGHTNESS_INNER] = raw_i
                        if len(led_blk) >= MK2_LED_LEN_FW1015:
                            led_blk[MK2_LED_OFF_BRIGHTNESS_EXTRA] = raw_i
                    self._write_block(MK2_BLOCK_LED, bytes(led_blk))
                except Exception as led_err:
                    log.debug(f"[ElgatoWave.MK2] LED block apply skipped: {led_err}")

            st = self.get_all_state()
            if st.get("connected"):
                self._last_state.update(st)
                if hasattr(elgato_manager, "last_state") and isinstance(elgato_manager.last_state, dict):
                    elgato_manager.last_state.update(st)
            return True
        except Exception as e:
            log.warning(f"Failed to apply MK.2 full config: {e}")
            return False

    def get_all_state(self) -> Dict[str, Any]:
        try:
            s = self._read_block(MK2_BLOCK_SETTINGS, MK2_SETTINGS_LEN, min_used=11)
            hp = self._read_block(MK2_BLOCK_HP, MK2_HP_LEN, min_used=2)
            xf = self._read_block(MK2_BLOCK_CROSSFADE, MK2_CROSSFADE_LEN, min_used=1)

            led_blk = None
            if self._has_led_block:
                try:
                    led_blk = self._read_block(MK2_BLOCK_LED, self._led_len, min_used=MK2_LED_LEN_FW100)
                except Exception:
                    led_blk = None

            num_inputs = max(1, int(getattr(self.profile, "input_channels", 1)))
            extra_blocks = []
            for ch_idx in range(1, num_inputs):
                try:
                    extra_blocks.append(
                        self._read_block(self._settings_block_for_input(ch_idx), MK2_SETTINGS_LEN, min_used=11)
                    )
                except Exception:
                    extra_blocks.append(None)

            raw_sig = (
                bytes(s),
                bytes(hp),
                bytes(xf),
                bytes(led_blk) if led_blk is not None else None,
                tuple(bytes(b) if b is not None else None for b in extra_blocks),
                self._limiter_mode,
            )
            cached_sig = getattr(self, "_last_mk2_raw_sig", None)
            cached_res = getattr(self, "_last_mk2_decoded_state", None)
            if cached_res is not None and cached_sig == raw_sig:
                return cached_res

            ch0 = self._decode_settings_block(s)
            hp_pct = self._hp_byte_to_pct(hp[0])
            low_z = bool(hp[1] & MK2_FLAG_LOW_Z) if self.profile.off_low_z is not None else False
            monitor_mix = max(0, min(100, int(round(xf[0] / 2.0))))

            dial_mode = self._steady_dial_mode
            if led_blk is not None:
                decoded_led = decode_mk2_led_block(led_blk, self.profile.vol_select_map)
                if decoded_led:
                    self._led_colors.update(decoded_led.get("led_colors") or {})
                    self._led_brightness_pct = int(decoded_led.get("led_brightness_pct", self._led_brightness_pct))
                    self._led_inner_brightness_pct = int(
                        decoded_led.get("led_inner_brightness_pct", self._led_inner_brightness_pct)
                    )
                    if len(led_blk) >= MK2_LED_LEN_FW1015:
                        dial_mode = str(decoded_led.get("dial_mode", dial_mode))
                        self._steady_dial_mode = dial_mode

            self._last_raw_hw_mute = ch0["mute"]
            self._mode_mutes["gain"] = ch0["mute"]

            caps = dict(self.profile.capabilities)
            caps["has_hw_gain_lock"] = bool(self._limiter_mode)
            caps["has_hw_eq"] = bool(self._limiter_mode)
            caps["has_hw_dynamics_params"] = bool(self._limiter_mode)
            caps["has_rgb_led"] = bool(self._has_led_block)
            caps["has_dual_led_rings"] = bool(self._has_led_block)
            caps["has_led_brightness"] = bool(self._has_led_block)
            caps["has_custom_mute_led"] = bool(self._has_led_block)
            caps["has_voice_tune_led"] = bool(self._has_led_block and self._led_len >= MK2_LED_LEN_FW1015)

            input_channels_state = [ch0]
            for s_extra in extra_blocks:
                if s_extra is not None:
                    input_channels_state.append(self._decode_settings_block(s_extra))
                else:
                    input_channels_state.append(dict(ch0))

            res = {
                "connected": True,
                "name": self.profile.display_name,
                "profile_key": self.profile.key,
                "gain_max_db": float(self.profile.gain_max_db),
                "capabilities": caps,
                "gain_db": ch0["gain_db"],
                "mute": ch0["mute"],
                "phantom_power": ch0["phantom_power"],
                "clipguard": ch0["clipguard"],
                "low_cut": ch0["low_cut"],
                "hp_volume_pct": hp_pct,
                "monitor_mix_pct": monitor_mix,
                "dial_mode": dial_mode,
                "low_impedance": low_z,
                "expander": ch0["expander"],
                "voice_tune": ch0["voice_tune"],
                "voice_tune_strength": ch0["voice_tune_strength"],
                "compressor": ch0["compressor"],
                "hw_gain_lock": ch0["hw_gain_lock"],
                "hw_eq_enabled": ch0["hw_eq_enabled"],
                "hw_eq_bands": ch0["hw_eq_bands"],
                "hw_expander_params": ch0["hw_expander_params"],
                "hw_compressor_params": ch0["hw_compressor_params"],
                "led_colors": dict(self._led_colors),
                "led_brightness_pct": int(self._led_brightness_pct),
                "led_inner_brightness_pct": int(self._led_inner_brightness_pct),
                "mode_mutes": dict(self._mode_mutes),
                "serial": self.dev_info.get("serial", ""),
                "fw_version": self.dev_info.get("fw_version", ""),
            }
            if num_inputs > 1:
                res["input_channels"] = input_channels_state
            self._last_mk2_raw_sig = raw_sig
            self._last_mk2_decoded_state = res
            return res
        except Exception as e:
            log.debug(f"[ElgatoWave.MK2] get_all_state failed: {e}")
            return {"connected": False}


class ElgatoManager:
    """Singleton coordinator discovering and managing attached Elgato Wave devices."""

    def __init__(self):
        self.active_device: Optional[ElgatoWaveDevice] = None
        self.last_state: Dict[str, Any] = {}
        self._stop_poll = False
        self._is_sleeping = False
        self._poll_thread: Optional[threading.Thread] = None
        self.on_state_changed = None # Callback when hardware dial/mute/48V changes physically
        # Serializes all libusb open/connect attempts: multiple threads (poll loop,
        # resume fast-restore, peak-monitor capture loop) call detect_device()/get_device()
        # concurrently, and concurrent libusb_open_device_with_vid_pid calls during a
        # post-resume USB hotplug storm segfault natively inside libusb. RLock so
        # on_system_resume() can hold it across reinit + detect_device() as one unit.
        self._detect_lock = threading.RLock()
        self._last_audio_recovery = 0.0
        # Per-PID probe backoff to prevent rapid retry log spam when an unexpected/busy USB device fails init
        self._probe_backoff_until: Dict[int, float] = {}
        self._probe_fail_count: Dict[int, int] = {}
        self._last_negative_probe_ts: float = 0.0

    @property
    def active_connected_device(self) -> Optional[ElgatoWaveDevice]:
        """Non-probing accessor returning the active connected device (never triggers USB bus scans)."""
        if self._is_sleeping:
            return None
        dev = self.active_device
        return dev if (dev and dev.is_connected()) else None

    def invalidate_negative_probe(self):
        """Clears negative-probe cooldown (call on USB hotplug or resume)."""
        self._last_negative_probe_ts = 0.0

    def _create_device(self, profile: ElgatoProfile) -> ElgatoWaveDevice:
        if getattr(profile, "protocol", "mk1") == "mk2_wavefx":
            return ElgatoWaveFxMk2Device(profile)
        return ElgatoWaveDevice(profile)

    def detect_device(self, force: bool = False) -> Optional[ElgatoWaveDevice]:
        if self._is_sleeping:
            return None
        with self._detect_lock:
            if self._is_sleeping:
                return None
            if self.active_device and self.active_device.is_connected():
                return self.active_device
            now = time.monotonic()
            # Avoid hammering 9x libusb bus scans per slider tick when no Elgato is attached
            if (
                not force
                and not _get_emu_sock()
                and self._last_negative_probe_ts > 0.0
                and (now - self._last_negative_probe_ts) < 2.5
            ):
                return None
            for p in ELGATO_PROFILES:
                if now < self._probe_backoff_until.get(p.pid, 0.0):
                    continue
                dev = self._create_device(p)
                if dev.connect():
                    self._probe_fail_count.pop(p.pid, None)
                    self._probe_backoff_until.pop(p.pid, None)
                    self._last_negative_probe_ts = 0.0
                    self.active_device = dev
                    self._start_sync_loop()
                    return dev
                # Back off only if USB device was present (handle opened) but handshake failed
                # Note: if device wasn't plugged in at all, libusb_open returns NULL cleanly without warning
                if getattr(dev, "dev_info", None):
                    fails = self._probe_fail_count.get(p.pid, 0) + 1
                    self._probe_fail_count[p.pid] = fails
                    delay = min(30.0, 2.0 * (2 ** min(fails - 1, 4)))
                    self._probe_backoff_until[p.pid] = now + delay
            self._last_negative_probe_ts = now
        return None

    def get_device(self) -> Optional[ElgatoWaveDevice]:
        if self._is_sleeping:
            return None
        if self.active_device and self.active_device.is_connected():
            return self.active_device
        return self.detect_device()

    def recover_audio_capture(self) -> bool:
        """Recovers a connected device whose USB audio capture endpoint is stuck."""
        now = time.monotonic()
        with self._detect_lock:
            if now - self._last_audio_recovery < 10.0:
                return False
            self._last_audio_recovery = now
            dev = self.active_device
            if self._is_sleeping or not dev or not dev.is_connected():
                return False

            log.warning("Elgato USB audio capture appears stuck; resetting device endpoint")
            dev.reset_usb()
            dev.disconnect()
            self.active_device = None
            time.sleep(0.5)
            _reinit_libusb_after_resume()
            restored = None
            for _ in range(12):
                time.sleep(0.25)
                restored = self.detect_device()
                if restored and restored.is_connected():
                    break
            return bool(restored and restored.is_connected())

    def on_system_suspend(self):
        """Cleanly stops background sync thread, extinguishes LEDs, and releases USB interface before suspend."""
        self._is_sleeping = True
        self._stop_poll = True
        if self._poll_thread and self._poll_thread.is_alive():
            try:
                self._poll_thread.join(timeout=0.2)
            except Exception:
                pass
        self._poll_thread = None
        with self._detect_lock:
            if self.active_device:
                try:
                    if hasattr(self.active_device, "turn_off_leds_for_suspend"):
                        self.active_device.turn_off_leds_for_suspend()
                except Exception as e:
                    log.warning(f"Error extinguishing LEDs in on_system_suspend: {e}")
                try:
                    self.active_device.disconnect()
                except Exception:
                    pass
            self.active_device = None

    def on_system_resume(self):
        """Restores background sync loop and reconnects Elgato hardware after wake."""
        self._stop_poll = False
        with self._detect_lock:
            # Keep other threads (peak-monitor capture loop, poll loop) locked out of
            # get_device()/detect_device() until libusb has a fresh post-resume context.
            _reinit_libusb_after_resume()
            self._is_sleeping = False
            self._last_negative_probe_ts = 0.0
            dev = self.detect_device(force=True)
        if dev:
            self._start_sync_loop()

    def _start_sync_loop(self):
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._stop_poll = False
        self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._poll_thread.start()

    def _poll_loop(self):
        self.last_state = {}
        last_activity_ts = time.monotonic()
        while not self._stop_poll:
            # Adaptive polling: 40 Hz for 2s around any physical dial/button change, relaxing to
            # 12.5 Hz when idle (cuts idle USB control traffic ~70% while keeping dial sync snappy).
            poll_interval = 0.025 if (time.monotonic() - last_activity_ts) < 2.0 else 0.08
            time.sleep(poll_interval)
            if self._is_sleeping:
                time.sleep(0.5)
                continue
            dev = self.active_device
            if not dev or not dev.is_connected():
                time.sleep(0.5)
                dev = self.detect_device(force=True)
                if not dev or not dev.is_connected():
                    continue
                else:
                    self.last_state = {}
                    last_activity_ts = time.monotonic()
            try:
                curr = dev.get_all_state()
                if not curr.get("connected"):
                    continue
                if not self.last_state:
                    # Establish baseline snapshot on connection
                    self.last_state = dict(curr)
                    last_activity_ts = time.monotonic()
                else:
                    changed = {}
                    for k, v in curr.items():
                        if k in self.last_state:
                            if self.last_state[k] != v:
                                changed[k] = v
                        else:
                            self.last_state[k] = v
                    if changed:
                        last_activity_ts = time.monotonic()
                        self.last_state.update(changed)
                        timer = getattr(dev, "_revert_timer", None)
                        is_peeking = bool(timer and timer.is_alive() and getattr(dev, "_is_peeking", False))

                        if is_peeking:
                            # 1. Hardware dial knob clicked physically to a different mode
                            if "dial_mode" in changed and curr.get("dial_mode") != getattr(dev, "_peek_mode", None):
                                dev._cancel_revert_timer()
                                is_peeking = False
                                new_mode = curr["dial_mode"]
                                dev._steady_dial_mode = new_mode
                                if getattr(dev.profile, "protocol", "mk1") != "mk2_wavefx":
                                    is_mode_muted = dev.get_mode_mute(new_mode)
                                    try:
                                        c = dev.read_config()
                                        c[dev.profile.off_mute] = dev._calc_hw_mute_byte(new_mode)
                                        dev._apply_led_colors_to_config(c, active_mode=new_mode)
                                        dev.write_config(c)
                                        dev._last_raw_hw_mute = bool(c[dev.profile.off_mute])
                                        dev._last_state["mute"] = is_mode_muted
                                        self.last_state["mute"] = is_mode_muted
                                    except Exception:
                                        pass
                                if self.on_state_changed:
                                    self.on_state_changed(curr, changed)

                            # 2. Hardware knob rotated or mute sensor touched during peek
                            elif any(k in changed for k in ("gain_db", "hp_volume_pct", "monitor_mix_pct", "mute")):
                                if self.on_state_changed:
                                    self.on_state_changed(curr, changed)

                        else:
                            # Steady state (not peeking)
                            if "dial_mode" in changed:
                                # User switched mode via knob click
                                new_mode = curr["dial_mode"]
                                dev._steady_dial_mode = new_mode
                                if getattr(dev.profile, "protocol", "mk1") != "mk2_wavefx":
                                    is_mode_muted = dev.get_mode_mute(new_mode)
                                    try:
                                        c = dev.read_config()
                                        c[dev.profile.off_mute] = dev._calc_hw_mute_byte(new_mode)
                                        dev._apply_led_colors_to_config(c, active_mode=new_mode)
                                        dev.write_config(c)
                                        dev._last_raw_hw_mute = bool(c[dev.profile.off_mute])
                                        dev._last_state["mute"] = is_mode_muted
                                        self.last_state["mute"] = is_mode_muted
                                    except Exception:
                                        pass

                            if self.on_state_changed:
                                self.on_state_changed(curr, changed)
            except Exception as e:
                log.warning(f"[ElgatoWave.Poll] Exception during poll loop: {e}")


elgato_manager = ElgatoManager()
