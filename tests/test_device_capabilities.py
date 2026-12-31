"""
Regression tests verifying strict per-device hardware capability boundaries across
all Elgato Wave / Corsair models, generic USB audio interfaces (e.g. Fifine),
and Bluetooth headsets — preventing LED, 48V, Clipguard, Monitor Mix, and Wave FX
controls from leaking onto hardware that does not support them.
"""

from __future__ import annotations

from unittest import mock

from wavecontroller.engine import usb_hardware as uh
from wavecontroller.engine.elgato_wave import (
    ELGATO_PROFILES,
    PROFILE_WAVE_1,
    PROFILE_WAVE_3,
    PROFILE_WAVE_3_MK2,
    PROFILE_WAVE_NEO,
    PROFILE_WAVE_XLR,
    PROFILE_WAVE_XLR_MK2,
    PROFILE_WAVE_XLR_PRO,
    PROFILE_XLR_DOCK,
    PROFILE_XLR_DOCK_MK2,
    is_elgato_audio_hint,
)
from wavecontroller.views.channel_card import ChannelCard
from wavecontroller.views.fx_sidebar import FXSidebar


def test_elgato_profile_capability_truth_table():
    """Every Elgato profile must declare accurate physical hardware capabilities."""
    expected_rgb = {PROFILE_WAVE_XLR.key, PROFILE_WAVE_XLR_MK2.key}
    expected_mk2_led = {PROFILE_WAVE_XLR_MK2.key}
    expected_phantom = {
        PROFILE_WAVE_XLR.key,
        PROFILE_WAVE_XLR_MK2.key,
        PROFILE_WAVE_XLR_PRO.key,
        PROFILE_XLR_DOCK.key,
        PROFILE_XLR_DOCK_MK2.key,
    }
    expected_dial = {
        PROFILE_WAVE_XLR.key,
        PROFILE_WAVE_XLR_MK2.key,
        PROFILE_WAVE_XLR_PRO.key,
        PROFILE_WAVE_3.key,
        PROFILE_WAVE_3_MK2.key,
    }
    expected_no_mix = {PROFILE_WAVE_NEO.key}
    expected_wave_fx = {
        PROFILE_WAVE_XLR_MK2.key,
        PROFILE_WAVE_XLR_PRO.key,
        PROFILE_WAVE_3_MK2.key,
        PROFILE_XLR_DOCK_MK2.key,
    }

    for prof in ELGATO_PROFILES:
        caps = prof.capabilities
        assert caps["is_elgato"] is True
        assert caps["has_rgb_led"] is (prof.key in expected_rgb), prof.key
        assert caps["has_dual_led_rings"] is (prof.key in expected_mk2_led), prof.key
        assert caps["has_led_brightness"] is (prof.key in expected_mk2_led), prof.key
        assert caps["has_voice_tune_led"] is (prof.key in expected_mk2_led), prof.key
        assert caps["has_custom_mute_led"] is (prof.key in expected_mk2_led), prof.key
        assert caps["has_phantom"] is (prof.key in expected_phantom), prof.key
        assert caps["has_dial_modes"] is (prof.key in expected_dial), prof.key
        assert caps["has_monitor_mix"] is (prof.key not in expected_no_mix), prof.key
        assert caps["has_wave_fx_dsp"] is (prof.key in expected_wave_fx), prof.key

    # Wave Neo specifically has no Clipguard, no Low-Cut, no Low-Z, no Monitor Mix, no RGB LED
    neo = PROFILE_WAVE_NEO.capabilities
    assert neo["has_clipguard"] is False
    assert neo["has_low_cut"] is False
    assert neo["has_low_z"] is False
    assert neo["has_monitor_mix"] is False
    assert neo["has_rgb_led"] is False

    # UAC-only Wave Go and Corsair Voxara must not trigger libusb Elgato Wave XLR controls
    assert is_elgato_audio_hint("Elgato Wave Go") is False
    assert is_elgato_audio_hint("Corsair Voxara") is False
    assert is_elgato_audio_hint("fifine Microphone") is False


def _make_hw_mgr_with_mixed_devices(connected_profile=PROFILE_XLR_DOCK_MK2):
    hw = uh.USBHardwareManager.__new__(uh.USBHardwareManager)
    hw.device_name = "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00"
    hw.device_type = "elgato"
    hw.discovered_devices = {
        "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00": {
            "device_key": "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00",
            "name": "Elgato Wave XLR Dock MK.2",
            "card_name": "alsa_card.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00",
            "is_elgato": True,
            "sinks": [{"name": "alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo"}],
            "sources": [{"name": "alsa_input.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo"}],
        },
        "usb-3142_fifine_Microphone-00": {
            "device_key": "usb-3142_fifine_Microphone-00",
            "name": "fifine Microphone",
            "card_name": "alsa_card.usb-3142_fifine_Microphone-00",
            "is_elgato": False,
            "sinks": [{"name": "alsa_output.usb-3142_fifine_Microphone-00.iec958-stereo"}],
            "sources": [{"name": "alsa_input.usb-3142_fifine_Microphone-00.analog-stereo"}],
        },
        "usb-3142_fifine_SC3_XLR-00": {
            "device_key": "usb-3142_fifine_SC3_XLR-00",
            "name": "FIFINE SC3 XLR",
            "card_name": "alsa_card.usb-3142_fifine_SC3_XLR-00",
            "is_elgato": False,
            "sinks": [],
            "sources": [{"name": "alsa_input.usb-3142_fifine_SC3_XLR-00.analog-stereo"}],
        },
        "bluez_card.00_A4_1C_17_2D_6B": {
            "device_key": "bluez_card.00_A4_1C_17_2D_6B",
            "name": "WH-CH720N",
            "card_name": "bluez_card.00_A4_1C_17_2D_6B",
            "is_elgato": False,
            "sinks": [{"name": "bluez_output.00:A4:1C:17:2D:6B"}],
            "sources": [{"name": "bluez_input.00:A4:1C:17:2D:6B"}],
        },
        "usb-Elgato_Wave_Go-00": {
            "device_key": "usb-Elgato_Wave_Go-00",
            "name": "Elgato Wave Go",
            "card_name": "alsa_card.usb-Elgato_Wave_Go-00",
            "is_elgato": False,
            "sinks": [],
            "sources": [{"name": "alsa_input.usb-Elgato_Wave_Go-00.analog-mono"}],
        },
        "usb-Corsair_Voxara-00": {
            "device_key": "usb-Corsair_Voxara-00",
            "name": "Corsair Voxara",
            "card_name": "alsa_card.usb-Corsair_Voxara-00",
            "is_elgato": False,
            "sinks": [],
            "sources": [{"name": "alsa_input.usb-Corsair_Voxara-00.analog-stereo"}],
        },
    }
    hw.inactive_devices = {}
    hw.get_device_display_name = lambda k: hw.discovered_devices.get(k, {}).get("name", str(k))
    fake_elg_dev = mock.Mock()
    fake_elg_dev.is_connected.return_value = True
    fake_elg_dev.profile = connected_profile
    return hw, fake_elg_dev


def test_get_device_capabilities_never_bleeds_elgato_onto_generic_or_uac_devices():
    hw, fake_elg_dev = _make_hw_mgr_with_mixed_devices(PROFILE_XLR_DOCK_MK2)

    with mock.patch.object(uh, "elgato_manager") as mock_mgr, \
         mock.patch.object(uh.config_manager, "get", side_effect=lambda k, d=None: "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00" if k in ("default_output_device", "primary_device_key") else d):
        mock_mgr.active_connected_device = fake_elg_dev
        mock_mgr.get_device.return_value = fake_elg_dev

        # XLR Dock MK.2: Wave FX + 48V + Monitor Mix, NO RGB LED ring, NO rotary dial
        dock = hw.get_device_capabilities("usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00")
        assert dock["is_elgato"] is True
        assert dock["has_phantom"] is True
        assert dock["has_monitor_mix"] is True
        assert dock["has_wave_fx_dsp"] is True
        assert dock["has_rgb_led"] is False
        assert dock["has_dial_modes"] is False

        # "default" resolves to XLR Dock MK.2 -> still has_rgb_led=False
        default_caps = hw.get_device_capabilities("default")
        assert default_caps["profile_key"] == "xlr_dock_mk2"
        assert default_caps["has_rgb_led"] is False

        # Wave XLR Gen 1 by name/PID -> has_rgb_led=True, has_dial_modes=True, has_wave_fx_dsp=False
        wxlr = hw.get_device_capabilities("Elgato Wave XLR")
        assert wxlr["is_elgato"] is True
        assert wxlr["has_rgb_led"] is True
        assert wxlr["has_dial_modes"] is True
        assert wxlr["has_wave_fx_dsp"] is False

        # Generic USB, generic XLR, Bluetooth, Wave Go, Corsair Voxara, and "none" MUST NEVER inherit Elgato capabilities
        for non_elgato_key in (
            "usb-3142_fifine_Microphone-00",
            "alsa_input.usb-3142_fifine_Microphone-00.analog-stereo",
            "usb-3142_fifine_SC3_XLR-00",
            "FIFINE SC3 XLR",
            "bluez_card.00_A4_1C_17_2D_6B",
            "bluez_output.00:A4:1C:17:2D:6B",
            "usb-Elgato_Wave_Go-00",
            "Elgato Wave Go",
            "usb-Corsair_Voxara-00",
            "Corsair Voxara",
            "none",
            "",
        ):
            caps = hw.get_device_capabilities(non_elgato_key)
            assert caps["is_elgato"] is False, f"Leaked is_elgato onto {non_elgato_key}"
            assert caps["has_rgb_led"] is False, f"Leaked has_rgb_led onto {non_elgato_key}"
            assert caps["has_phantom"] is False, f"Leaked has_phantom onto {non_elgato_key}"
            assert caps["has_clipguard"] is False, f"Leaked has_clipguard onto {non_elgato_key}"
            assert caps["has_monitor_mix"] is False, f"Leaked has_monitor_mix onto {non_elgato_key}"
            assert caps["has_wave_fx_dsp"] is False, f"Leaked has_wave_fx_dsp onto {non_elgato_key}"


def test_channel_card_and_fx_sidebar_strictly_scope_capabilities_per_channel():
    hw, fake_elg_dev = _make_hw_mgr_with_mixed_devices(PROFILE_XLR_DOCK_MK2)

    with mock.patch.object(uh, "elgato_manager") as mock_mgr:
        mock_mgr.active_connected_device = fake_elg_dev
        mock_mgr.get_device.return_value = fake_elg_dev

        # ChannelCard capability lookup helper
        card = ChannelCard.__new__(ChannelCard)
        card.hardware_mgr = hw

        fifine_caps = card._resolve_channel_device_capabilities(
            "fifine_mic", "fifine microphone", True, ["usb-3142_fifine_Microphone-00"]
        )
        assert fifine_caps["is_elgato"] is False
        assert fifine_caps["has_phantom"] is False
        assert fifine_caps["has_rgb_led"] is False

        # Generic USB interface with "XLR" in name must never get Elgato 48V or LEDs
        sc3_caps = card._resolve_channel_device_capabilities(
            "sc3_mic", "fifine sc3 xlr", True, ["usb-3142_fifine_SC3_XLR-00"]
        )
        assert sc3_caps["is_elgato"] is False
        assert sc3_caps["has_phantom"] is False
        assert sc3_caps["has_rgb_led"] is False

        # XLR Dock MK.2 channel: 48V yes, RGB LED no
        dock_caps = card._resolve_channel_device_capabilities(
            "mic", "elgato wave xlr dock mk.2", True, ["usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00"]
        )
        assert dock_caps["is_elgato"] is True
        assert dock_caps["has_phantom"] is True
        assert dock_caps["has_rgb_led"] is False

        # FXSidebar Hardware Wave FX gating: Fifine must return None even when MK.2 Elgato is connected!
        pw = mock.Mock()
        sb = FXSidebar.__new__(FXSidebar)
        sb.hardware_mgr = hw
        sb.pipewire_mgr = pw

        pw.get_assigned_apps.return_value = ["usb-3142_fifine_Microphone-00"]
        sb.channel_info = {"id": "fifine_ch", "type": "input", "name": "fifine Microphone"}
        assert sb._resolve_wave_fx_input_index() is None

        # Gen-1 Wave XLR has no Wave FX DSP -> must return None
        pw.get_assigned_apps.return_value = ["Elgato Wave XLR"]
        sb.channel_info = {"id": "wxlr_ch", "type": "source", "name": "Elgato Wave XLR"}
        assert sb._resolve_wave_fx_input_index() is None

        # XLR Dock MK.2 mic channel -> returns hardware input 0
        pw.get_assigned_apps.return_value = ["usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00"]
        sb.channel_info = {"id": "mic", "type": "source", "name": "Elgato Wave XLR Dock MK.2"}
        assert sb._resolve_wave_fx_input_index() == 0

        # Wave XLR Pro Line In -> non-XLR bus returns None
        pw.get_assigned_apps.return_value = ["Elgato Wave XLR Pro Line Input"]
        sb.channel_info = {"id": "pro_line", "type": "source", "name": "Elgato Wave XLR Pro", "subtitle": "Line In"}
        assert sb._resolve_wave_fx_input_index() is None
