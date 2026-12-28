#!/usr/bin/env python3
"""
WaveController Hardware Pre-Initialization Helper
Executed by Udev / Systemd at kernel boot or USB hotplug to restore
the user's last saved gain (dB), headphone volume, phantom power,
Clipguard, and LED colors to Elgato Wave hardware before GDM login.
"""

import os
import re
import sys
import glob
import json
import shutil
import struct
import ctypes
import ctypes.util
import argparse
import subprocess

# USB Protocol Constants
BREQUEST_READ = 0x85
BREQUEST_WRITE = 0x05
RT_CLASS_IN = 0xA1
RT_CLASS_OUT = 0x21

PROFILES = [
    {
        "name": "Wave XLR",
        "vid": 0x0FD9,
        "pid": 0x007D,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 34,
        "off_gain": 0,
        "gain_max_db": 75.0,
        "gain_raw_max": 0x4B00,
        "off_mute": 4,
        "off_phantom": 6,
        "off_clipguard": 7,
        "off_low_cut": 8,
        "off_hp_vol": 9,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": 14,
        "off_low_z": 33,
        "off_monitor_mix": 12,
        "off_rgb_mute": 15,
        "off_rgb_ring": 18,
    },
    {
        "name": "Wave XLR MK2",
        "vid": 0x0FD9,
        "pid": 0x00B6,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 34,
        "off_gain": 0,
        "gain_max_db": 80.0,
        "gain_raw_max": 0x5000,
        "off_mute": 4,
        "off_phantom": 6,
        "off_clipguard": 7,
        "off_low_cut": 8,
        "off_hp_vol": 9,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": 14,
        "off_low_z": 33,
        "off_monitor_mix": 12,
        "off_rgb_mute": 15,
        "off_rgb_ring": 18,
    },
    {
        "name": "Wave XLR Pro",
        "vid": 0x0FD9,
        "pid": 0x00B4,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 34,
        "off_gain": 0,
        "gain_max_db": 80.0,
        "gain_raw_max": 0x5000,
        "off_mute": 4,
        "off_phantom": 6,
        "off_clipguard": 7,
        "off_low_cut": 8,
        "off_hp_vol": 9,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": 14,
        "off_low_z": 33,
        "off_monitor_mix": 12,
        "off_rgb_mute": 15,
        "off_rgb_ring": 18,
    },
    {
        "name": "Wave:3",
        "vid": 0x0FD9,
        "pid": 0x0070,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 16,
        "off_gain": 0,
        "gain_max_db": 40.0,
        "gain_raw_max": 0x2800,
        "off_mute": 4,
        "off_phantom": None,
        "off_clipguard": 5,
        "off_low_cut": 6,
        "off_hp_vol": 7,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": 12,
        "off_low_z": None,
        "off_monitor_mix": 10,
        "off_rgb_mute": None,
        "off_rgb_ring": None,
    },
    {
        "name": "Wave:3 MK.2",
        "vid": 0x0FD9,
        "pid": 0x00CA,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 16,
        "off_gain": 0,
        "gain_max_db": 40.0,
        "gain_raw_max": 0x2800,
        "off_mute": 4,
        "off_phantom": None,
        "off_clipguard": 5,
        "off_low_cut": 6,
        "off_hp_vol": 7,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": 12,
        "off_low_z": None,
        "off_monitor_mix": 10,
        "off_rgb_mute": None,
        "off_rgb_ring": None,
    },
    {
        "name": "Wave:1",
        "vid": 0x0FD9,
        "pid": 0x006E,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 16,
        "off_gain": 0,
        "gain_max_db": 40.0,
        "gain_raw_max": 0x2800,
        "off_mute": 4,
        "off_phantom": None,
        "off_clipguard": 5,
        "off_low_cut": 6,
        "off_hp_vol": 7,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": None,
        "off_low_z": None,
        "off_monitor_mix": 10,
        "off_rgb_mute": None,
        "off_rgb_ring": None,
    },
    {
        "name": "Wave Neo",
        "vid": 0x0FD9,
        "pid": 0x0098,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 16,
        "off_gain": 0,
        "gain_max_db": 30.0,
        "gain_raw_max": 0x1E00,
        "off_mute": 4,
        "off_phantom": None,
        "off_clipguard": None,
        "off_low_cut": None,
        "off_hp_vol": 7,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": None,
        "off_low_z": None,
        "off_monitor_mix": None,
        "off_rgb_mute": None,
        "off_rgb_ring": None,
    },
    {
        "name": "XLR Dock",
        "vid": 0x0FD9,
        "pid": 0x00A6,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 34,
        "off_gain": 0,
        "gain_max_db": 75.0,
        "gain_raw_max": 0x4B00,
        "off_mute": 4,
        "off_phantom": 6,
        "off_clipguard": 7,
        "off_low_cut": 8,
        "off_hp_vol": 9,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": None,
        "off_low_z": 33,
        "off_monitor_mix": 12,
        "off_rgb_mute": None,
        "off_rgb_ring": None,
    },
    {
        "name": "XLR Dock MK.2",
        "vid": 0x0FD9,
        "pid": 0x00C7,
        "wvalue_config": 0x0000,
        "windex": 0x3303,
        "config_len": 34,
        "off_gain": 0,
        "gain_max_db": 80.0,
        "gain_raw_max": 0x5000,
        "off_mute": 4,
        "off_phantom": 6,
        "off_clipguard": 7,
        "off_low_cut": 8,
        "off_hp_vol": 9,
        "hp_fmt": "<h",
        "hp_scale": 256.0,
        "off_vol_select": None,
        "off_low_z": 33,
        "off_monitor_mix": 12,
        "off_rgb_mute": None,
        "off_rgb_ring": None,
    }
]

def find_saved_config() -> dict:
    """Finds the most recently updated WaveController config.json."""
    candidates = []
    
    # Check SUDO_USER if run via sudo/udev
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        p = f"/home/{sudo_user}/.config/WaveController/config.json"
        if os.path.isfile(p):
            candidates.append(p)

    # Check all user home directories
    for user_cfg in glob.glob("/home/*/.config/WaveController/config.json"):
        if os.path.isfile(user_cfg):
            candidates.append(user_cfg)
            
    # Check system-wide default
    if os.path.isfile("/etc/wavecontroller/config.json"):
        candidates.append("/etc/wavecontroller/config.json")

    if not candidates:
        return {}

    # Sort by last modification time (newest first)
    candidates.sort(key=lambda x: os.path.getmtime(x), reverse=True)
    try:
        with open(candidates[0], "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("hardware_settings", {})
    except Exception:
        return {}

def init_libusb():
    lib_path = ctypes.util.find_library("usb-1.0") or "libusb-1.0.so.0" or "libusb-1.0.so"
    try:
        lib = ctypes.CDLL(lib_path)
        lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.libusb_init.restype = ctypes.c_int
        lib.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
        lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
        lib.libusb_close.argtypes = [ctypes.c_void_p]
        lib.libusb_close.restype = None
        lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_claim_interface.restype = ctypes.c_int
        lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_release_interface.restype = ctypes.c_int
        lib.libusb_control_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
            ctypes.c_uint16, ctypes.c_uint16,
            ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint16, ctypes.c_uint,
        ]
        lib.libusb_control_transfer.restype = ctypes.c_int
        
        ctx = ctypes.c_void_p()
        ret = lib.libusb_init(ctypes.byref(ctx))
        if ret != 0:
            return None, None
        return lib, ctx
    except Exception:
        return None, None

ALSA_WAVE_USBIDS = {
    "0fd9:007d": {"name": "Wave XLR", "gain_max_db": 75.0},
    "0fd9:00b6": {"name": "Wave XLR MK2", "gain_max_db": 80.0},
    "0fd9:00b4": {"name": "Wave XLR Pro", "gain_max_db": 80.0},
    "0fd9:0070": {"name": "Wave:3", "gain_max_db": 40.0},
    "0fd9:00ca": {"name": "Wave:3 MK.2", "gain_max_db": 40.0},
    "0fd9:006e": {"name": "Wave:1", "gain_max_db": 40.0},
    "0fd9:0098": {"name": "Wave Neo", "gain_max_db": 30.0},
    "0fd9:00a6": {"name": "XLR Dock", "gain_max_db": 75.0},
    "0fd9:00c7": {"name": "XLR Dock MK2", "gain_max_db": 80.0},
}


def find_wave_alsa_cards(asound_root: str = "/proc/asound") -> list:
    """Finds attached Elgato Wave ALSA cards by reading /proc/asound/card*/usbid."""
    cards = []
    for usbid_path in sorted(glob.glob(os.path.join(asound_root, "card*", "usbid"))):
        card_dir = os.path.basename(os.path.dirname(usbid_path))
        if not card_dir.startswith("card"):
            continue
        card_num = card_dir[4:]
        if not card_num.isdigit():
            continue
        try:
            with open(usbid_path, "r", encoding="utf-8") as f:
                usbid = f.read().strip().lower()
        except Exception:
            continue
        if usbid in ALSA_WAVE_USBIDS:
            cards.append((card_num, usbid, ALSA_WAVE_USBIDS[usbid]))
    return cards


def compute_alsa_step(
    target_db: float,
    target_fraction: float,
    raw_min: int,
    raw_max: int,
    db_min=None,
    db_max=None,
) -> int:
    """Maps a target dB (or 0..1 fraction fallback) into an ALSA integer control step."""
    if raw_max <= raw_min:
        return raw_min
    if db_min is not None and db_max is not None and db_max > db_min:
        ratio = (target_db - db_min) / (db_max - db_min)
    else:
        ratio = target_fraction
    ratio = max(0.0, min(1.0, float(ratio)))
    return int(round(raw_min + ratio * (raw_max - raw_min)))


def parse_amixer_cget(cget_output: str) -> dict:
    """Parses min/max/values/dBminmax metadata from `amixer cget` output."""
    meta = {"values": 1, "min": None, "max": None, "db_min": None, "db_max": None}
    m_vals = re.search(r"\bvalues=(\d+)", cget_output)
    if m_vals:
        meta["values"] = max(1, int(m_vals.group(1)))
    m_range = re.search(r"\bmin=(-?\d+),max=(-?\d+)", cget_output)
    if m_range:
        meta["min"] = int(m_range.group(1))
        meta["max"] = int(m_range.group(2))
    m_db = re.search(r"dBminmax-min=(-?\d+(?:\.\d+)?)dB,max=(-?\d+(?:\.\d+)?)dB", cget_output)
    if m_db:
        meta["db_min"] = float(m_db.group(1))
        meta["db_max"] = float(m_db.group(2))
    return meta


def sync_alsa_mixer(gain_db: float, hp_pct: int, asound_root: str = "/proc/asound") -> int:
    """
    Synchronizes Linux ALSA UAC2 mixer controls for attached Elgato Wave cards
    to match the user's saved gain (dB) and headphone volume (%).

    Prevents snd-usb-audio's kernel ALSA cache and /var/lib/alsa/asound.state
    from holding 100% (+75 dB gain / 0 dB HP), which causes 90-alsa-restore.rules
    and alsa-restore.service to blast the hardware preamp to +75 dB on boot.
    """
    amixer = shutil.which("amixer") or ("/usr/bin/amixer" if os.path.isfile("/usr/bin/amixer") else None)
    if not amixer:
        return 0

    clamped_hp = max(0, min(100, int(hp_pct)))
    hp_db = (clamped_hp / 100.0 * 60.0) - 60.0
    cards_synced = 0

    for card_num, _usbid, meta in find_wave_alsa_cards(asound_root=asound_root):
        gain_max_db = float(meta["gain_max_db"])
        clamped_gain = max(0.0, min(gain_max_db, float(gain_db)))
        try:
            controls_out = subprocess.check_output(
                [amixer, "-c", card_num, "controls"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception as e:
            print(
                f"[WaveController Boot Init] Warning: Could not query ALSA controls for card {card_num}: {e}",
                file=sys.stderr,
            )
            continue

        card_updated = False
        for line in controls_out.splitlines():
            m = re.match(r"numid=(\d+),iface=MIXER,name='([^']+)'", line.strip())
            if not m:
                continue
            numid, ctl_name = m.group(1), m.group(2)
            ctl_low = ctl_name.lower()

            try:
                cget_out = subprocess.check_output(
                    [amixer, "-c", card_num, "cget", f"numid={numid}"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
            except Exception:
                continue

            info = parse_amixer_cget(cget_out)
            val_count = info["values"]

            if "capture volume" in ctl_low and info["min"] is not None and info["max"] is not None:
                step = compute_alsa_step(
                    target_db=clamped_gain,
                    target_fraction=(clamped_gain / gain_max_db) if gain_max_db > 0 else 0.0,
                    raw_min=info["min"],
                    raw_max=info["max"],
                    db_min=info["db_min"],
                    db_max=info["db_max"],
                )
                val_arg = ",".join([str(step)] * val_count)
                subprocess.run(
                    [amixer, "-c", card_num, "-q", "cset", f"numid={numid}", "--", val_arg],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                card_updated = True
            elif "playback volume" in ctl_low and info["min"] is not None and info["max"] is not None:
                step = compute_alsa_step(
                    target_db=hp_db,
                    target_fraction=clamped_hp / 100.0,
                    raw_min=info["min"],
                    raw_max=info["max"],
                    db_min=info["db_min"],
                    db_max=info["db_max"],
                )
                val_arg = ",".join([str(step)] * val_count)
                subprocess.run(
                    [amixer, "-c", card_num, "-q", "cset", f"numid={numid}", "--", val_arg],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                card_updated = True
            elif "capture switch" in ctl_low or "playback switch" in ctl_low:
                val_arg = ",".join(["on"] * val_count)
                subprocess.run(
                    [amixer, "-c", card_num, "-q", "cset", f"numid={numid}", "--", val_arg],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                card_updated = True

        if card_updated:
            cards_synced += 1
            print(
                f"[WaveController Boot Init] Synced ALSA card {card_num} ({meta['name']}) -> "
                f"Gain: {clamped_gain:.1f}dB, HP Vol: {clamped_hp}%"
            )

    return cards_synced


def persist_alsa_state() -> bool:
    """Persists current ALSA mixer state to /var/lib/alsa/asound.state via alsactl."""
    alsactl = shutil.which("alsactl") or ("/usr/sbin/alsactl" if os.path.isfile("/usr/sbin/alsactl") else None)
    if not alsactl:
        return False
    try:
        os.makedirs("/run/alsa", exist_ok=True)
    except Exception:
        pass
    try:
        res = subprocess.run(
            [alsactl, "-E", "HOME=/run/alsa", "-E", "XDG_RUNTIME_DIR=/run/alsa/runtime", "store"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            print("[WaveController Boot Init] Persisted safe ALSA state to /var/lib/alsa/asound.state")
            return True
        if res.stderr.strip():
            print(f"[WaveController Boot Init] Warning: alsactl store failed: {res.stderr.strip()}", file=sys.stderr)
    except Exception as e:
        print(f"[WaveController Boot Init] Warning: alsactl store error: {e}", file=sys.stderr)
    return False


def apply_hardware_settings(sync_alsa_only: bool = False, persist_alsa: bool = False):
    hw_settings = find_saved_config()
    gain_db = float(hw_settings.get("gain_db", 30))
    hp_pct = int(hw_settings.get("headphone_volume", 50))
    phantom = bool(hw_settings.get("phantom_power", False))
    clipguard = bool(hw_settings.get("clipguard", True))
    low_cut_str = str(hw_settings.get("low_cut", "80Hz"))
    low_z = bool(hw_settings.get("low_impedance", False))
    monitor_mix_pct = int(hw_settings.get("monitor_mix", 50))
    led_colors = hw_settings.get("led_colors", {
        "gain": "#2ECC71",
        "hp": "#613583",
        "mix": "#FF9500",
        "mute": "#FF0000"
    })

    # Always synchronize ALSA UAC2 mixer controls first so snd-usb-audio's kernel cache
    # matches the user's saved gain/HP levels before atomic USB DSP configuration.
    cards_synced = sync_alsa_mixer(gain_db=gain_db, hp_pct=hp_pct)

    if sync_alsa_only:
        if persist_alsa and cards_synced > 0:
            persist_alsa_state()
        return cards_synced

    lib, ctx = init_libusb()
    if not lib or not ctx:
        print("[WaveController Boot Init] Failed to initialize libusb", file=sys.stderr)
        sys.exit(1)

    devices_configured = 0
    for prof in PROFILES:
        handle = lib.libusb_open_device_with_vid_pid(ctx, prof["vid"], prof["pid"])
        if not handle:
            continue

        claim_result = -1
        try:
            claim_result = lib.libusb_claim_interface(handle, 3)
        except Exception as e:
            print(
                f"[WaveController Boot Init] Warning: Could not claim interface 3 for {prof['name']}: {e}; "
                "trying control transfer",
                file=sys.stderr,
            )
        else:
            if claim_result != 0:
                print(
                    f"[WaveController Boot Init] Warning: Could not claim interface 3 for {prof['name']} "
                    f"(libusb error {claim_result}); trying control transfer",
                    file=sys.stderr,
                )

        try:
            # 1. Read current config buffer
            length = prof["config_len"]
            buf = (ctypes.c_ubyte * length)()
            ret = lib.libusb_control_transfer(
                handle, RT_CLASS_IN, BREQUEST_READ, prof["wvalue_config"], prof["windex"],
                buf, length, 1000
            )
            if ret < 0:
                print(
                    f"[WaveController Boot Init] Failed to read {prof['name']} configuration "
                    f"(libusb error {ret})",
                    file=sys.stderr,
                )
                continue
            if ret != length:
                print(
                    f"[WaveController Boot Init] Incomplete {prof['name']} configuration "
                    f"({ret}/{length} bytes)",
                    file=sys.stderr,
                )
                continue

            cfg = bytearray(buf[:ret])

            # 2. Apply Preamp Gain
            clamped_gain = max(0.0, min(prof["gain_max_db"], gain_db))
            raw_gain = int(round((clamped_gain / prof["gain_max_db"]) * prof["gain_raw_max"]))
            struct.pack_into("<H", cfg, prof["off_gain"], raw_gain)

            # 3. Apply Hardware Mute Byte (0x00 = Unmuted)
            if prof.get("off_mute") is not None:
                cfg[prof["off_mute"]] = 0x00

            # 4. Apply 48V Phantom Power
            if prof.get("off_phantom") is not None:
                cfg[prof["off_phantom"]] = 0x01 if phantom else 0x00

            # 5. Apply Clipguard
            if prof.get("off_clipguard") is not None:
                cfg[prof["off_clipguard"]] = 0x01 if clipguard else 0x00

            # 6. Apply Low-Cut Filter
            if prof.get("off_low_cut") is not None:
                val = 0 if low_cut_str == "Off" else (1 if low_cut_str == "80Hz" else 2)
                cfg[prof["off_low_cut"]] = val

            # 7. Apply Headphone Volume
            if prof.get("off_hp_vol") is not None:
                clamped_hp = max(0, min(100, hp_pct))
                db = (clamped_hp / 100.0 * 60.0) - 60.0
                raw_hp = int(round(db * prof["hp_scale"]))
                struct.pack_into(prof["hp_fmt"], cfg, prof["off_hp_vol"], raw_hp)

            # 8. Apply Monitor Mix (0% Mic to 100% PC)
            if prof.get("off_monitor_mix") is not None:
                clamped_mix = max(0, min(100, monitor_mix_pct))
                hw_mix = 100 - clamped_mix
                raw_mix = hw_mix << 8
                struct.pack_into("<H", cfg, prof["off_monitor_mix"], raw_mix)

            # 9. Apply Low-Impedance Mode (Wave XLR only)
            if prof.get("off_low_z") is not None:
                cfg[prof["off_low_z"]] = 0x01 if low_z else 0x00

            # 10. Apply Dial Mode (Mode 1: Gain)
            if prof.get("off_vol_select") is not None:
                cfg[prof["off_vol_select"]] = 0x01

            # 11. Apply LED Colors
            if prof.get("off_rgb_mute") is not None:
                gain_hex = led_colors.get("gain", "#2ECC71").lstrip("#")
                if len(gain_hex) == 6:
                    try:
                        mr, mg, mb = int(gain_hex[0:2], 16), int(gain_hex[2:4], 16), int(gain_hex[4:6], 16)
                        cfg[prof["off_rgb_mute"]] = mr
                        cfg[prof["off_rgb_mute"] + 1] = mg
                        cfg[prof["off_rgb_mute"] + 2] = mb
                    except Exception:
                        pass

            if prof.get("off_rgb_ring") is not None:
                gain_hex = led_colors.get("gain", "#2ECC71").lstrip("#")
                if len(gain_hex) == 6:
                    try:
                        r, g, b = int(gain_hex[0:2], 16), int(gain_hex[2:4], 16), int(gain_hex[4:6], 16)
                        for off in [prof["off_rgb_ring"], prof["off_rgb_ring"] + 3, prof["off_rgb_ring"] + 6]:
                            if off + 2 < len(cfg):
                                cfg[off] = r
                                cfg[off + 1] = g
                                cfg[off + 2] = b
                    except Exception:
                        pass

            # 12. Send Write Control Transfer
            write_buf = (ctypes.c_ubyte * len(cfg))(*cfg)
            write_result = lib.libusb_control_transfer(
                handle, RT_CLASS_OUT, BREQUEST_WRITE, prof["wvalue_config"], prof["windex"],
                write_buf, len(cfg), 1000
            )
            if write_result != len(cfg):
                print(
                    f"[WaveController Boot Init] Failed to write {prof['name']} configuration "
                    f"({write_result}/{len(cfg)} bytes)",
                    file=sys.stderr,
                )
                continue
            devices_configured += 1
            print(
                f"[WaveController Boot Init] Successfully initialized {prof['name']} -> "
                f"Gain: {gain_db}dB, HP Vol: {hp_pct}%, Mix: {monitor_mix_pct}%, 48V: {phantom}"
            )
        except Exception as e:
            print(f"[WaveController Boot Init] Warning: Failed to configure {prof['name']}: {e}", file=sys.stderr)
        finally:
            if claim_result == 0:
                try:
                    lib.libusb_release_interface(handle, 3)
                except Exception:
                    pass
            try:
                lib.libusb_close(handle)
            except Exception:
                pass

    try:
        lib.libusb_exit(ctx)
    except Exception:
        pass

    if persist_alsa and (cards_synced > 0 or devices_configured > 0):
        persist_alsa_state()

    return devices_configured


def main(argv=None):
    parser = argparse.ArgumentParser(description="WaveController Elgato Wave hardware boot pre-initialization helper")
    parser.add_argument(
        "--sync-alsa-only",
        action="store_true",
        help="Only synchronize ALSA UAC2 mixer controls without opening libusb.",
    )
    parser.add_argument(
        "--persist-alsa-state",
        action="store_true",
        help="Persist ALSA mixer state to /var/lib/alsa/asound.state after syncing.",
    )
    args = parser.parse_args(argv)
    apply_hardware_settings(sync_alsa_only=args.sync_alsa_only, persist_alsa=args.persist_alsa_state)


if __name__ == "__main__":
    main()
