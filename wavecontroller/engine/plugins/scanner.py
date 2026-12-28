"""
Plugin Scanner for WaveController.
Indexes installed VST3, LV2, LADSPA, CLAP, and built-in audio effects.
"""

import os
import re
import json
import glob
import shutil
import time
import threading
from typing import Dict, List, Optional, Callable, Any, Tuple
from gi.repository import GLib

from .models import AudioPlugin, PluginFormat, PluginCategory, PluginParameter
from wavecontroller.utils.logger import get_logger

log = get_logger("PluginScanner")


class PluginScanner:
    """
    Asynchronously scans standard system and user directories for audio plugins.
    Supports VST3 bundles, LV2 bundles (Turtle manifest parser), LADSPA plugins,
    and WaveController's built-in vocal DSP suite.
    """

    CACHE_FILE = os.path.expanduser("~/.config/WaveController/plugins_cache.json")
    MANIFEST_FILE = os.path.expanduser("~/.config/WaveController/installed_plugins.json")

    DEFAULT_VST3_PATHS = [
        os.path.expanduser("~/.vst3"),
        "/usr/lib/vst3",
        "/usr/local/lib/vst3"
    ]

    DEFAULT_LV2_PATHS = [
        os.path.expanduser("~/.lv2"),
        "/usr/lib/lv2",
        "/usr/local/lib/lv2"
    ]

    DEFAULT_LADSPA_PATHS = [
        os.path.expanduser("~/.ladspa"),
        "/usr/lib/ladspa",
        "/usr/lib/x86_64-linux-gnu/ladspa",
        "/usr/local/lib/ladspa"
    ]

    DEFAULT_CLAP_PATHS = [
        os.path.expanduser("~/.clap"),
        "/usr/lib/clap",
        "/usr/local/lib/clap"
    ]

    def __init__(self):
        self._plugins: Dict[str, AudioPlugin] = {}
        self._is_scanning = False
        self._lock = threading.RLock()
        self._manifest: Dict[str, Dict[str, Any]] = {}
        self._ensure_user_dirs()
        self._load_manifest()
        self._load_cache()

    def _ensure_user_dirs(self):
        """Ensure standard user plugin directories exist for user convenience."""
        user_dirs = [
            os.path.expanduser("~/.vst3"),
            os.path.expanduser("~/.lv2"),
            os.path.expanduser("~/.ladspa"),
            os.path.expanduser("~/.clap"),
            os.path.expanduser("~/.config/WaveController")
        ]
        for d in user_dirs:
            try:
                os.makedirs(d, exist_ok=True)
            except Exception as e:
                log.debug(f"Could not create user directory {d}: {e}")

    @property
    def is_scanning(self) -> bool:
        with self._lock:
            return self._is_scanning

    def get_all_plugins(self) -> List[AudioPlugin]:
        """Returns all indexed audio plugins."""
        with self._lock:
            return list(self._plugins.values())

    def get_plugin(self, plugin_id: str) -> Optional[AudioPlugin]:
        """Get a specific plugin by its unique ID."""
        with self._lock:
            return self._plugins.get(plugin_id)

    # --------------------------------------------------------------------------
    # Manifest of app-installed plugins (only these are removable via the UI)
    # --------------------------------------------------------------------------
    def _load_manifest(self):
        try:
            if os.path.exists(self.MANIFEST_FILE):
                with open(self.MANIFEST_FILE, "r", encoding="utf-8") as f:
                    self._manifest = json.load(f)
        except Exception as e:
            log.warning(f"Failed to load plugin manifest: {e}")
            self._manifest = {}

    def _save_manifest(self, merge_existing: bool = True):
        try:
            os.makedirs(os.path.dirname(self.MANIFEST_FILE), exist_ok=True)
            if merge_existing and os.path.exists(self.MANIFEST_FILE):
                try:
                    with open(self.MANIFEST_FILE, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                except Exception:
                    existing = {}
                if isinstance(existing, dict):
                    existing.update(self._manifest)
                    self._manifest = existing
            tmp = f"{self.MANIFEST_FILE}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._manifest, f, indent=2)
            os.replace(tmp, self.MANIFEST_FILE)
        except Exception as e:
            log.warning(f"Failed to save plugin manifest: {e}")

    def _get_custom_scan_paths(self) -> List[str]:
        """Additional user-configured directories to scan, on top of the standard defaults."""
        try:
            from wavecontroller.engine.config_manager import config_manager
            return list(config_manager.get("custom_plugin_paths", []))
        except Exception:
            return []

    @staticmethod
    def _resolve_multi_format_package_lv2_dir(path: str) -> Optional[str]:
        """
        Detects an extracted multi-format plugin archive root (such as
        `lsp-plugins-1.2.37-Linux-x86_64/` containing sibling `LV2/`, `VST3/`, `CLAP/`
        folders of the exact same plugin bundle) and returns its `LV2` subfolder so
        WaveController indexes the richest format without redundant cross-format copies.
        Returns None for normal directories or mixed user libraries that hold unique
        VST3/CLAP plugins not present in LV2.
        """
        if not os.path.isdir(path):
            return None
        try:
            entries = os.listdir(path)
        except Exception:
            return None

        child_dirs = {
            e.lower(): os.path.join(path, e)
            for e in entries
            if os.path.isdir(os.path.join(path, e))
        }
        lv2_dir = child_dirs.get("lv2")
        if not lv2_dir:
            return None

        sibling_format_dirs = [
            child_dirs[k] for k in ("vst3", "clap", "vst2", "ladspa") if k in child_dirs
        ]
        if not sibling_format_dirs:
            return None

        def _bundle_stems(directory: str, suffix: str) -> set:
            stems = set()
            try:
                for item in os.listdir(directory):
                    if item.lower().endswith(suffix):
                        stems.add(item[:-len(suffix)].lower())
            except Exception:
                pass
            return stems

        lv2_stems = _bundle_stems(lv2_dir, ".lv2")
        if not lv2_stems:
            return None

        vst3_stems = _bundle_stems(child_dirs["vst3"], ".vst3") if "vst3" in child_dirs else set()
        clap_stems = _bundle_stems(child_dirs["clap"], ".clap") if "clap" in child_dirs else set()
        other_stems = vst3_stems | clap_stems

        # Only narrow when every sibling VST3/CLAP bundle is already covered by LV2
        # (prevents skipping unique VST3/CLAP plugins in a mixed user plugin folder).
        if other_stems and other_stems.issubset(lv2_stems):
            return lv2_dir
        if not other_stems and any(k in child_dirs for k in ("vst2", "ladspa", "standalone", "gstreamer")):
            return lv2_dir
        return None

    def normalize_custom_scan_path(self, path: str) -> Tuple[str, Optional[str]]:
        """Normalizes a user-selected scan directory and narrows multi-format archives to LV2."""
        abs_path = os.path.abspath(os.path.expanduser(path))
        lv2_sub = self._resolve_multi_format_package_lv2_dir(abs_path)
        if lv2_sub:
            return lv2_sub, (
                f"Selected LV2 subfolder from '{os.path.basename(abs_path)}' "
                "to avoid indexing duplicate plugin formats."
            )
        return abs_path, None

    def add_custom_scan_path(self, path: str) -> bool:
        """Adds an extra directory to be scanned for VST3/LV2 bundles."""
        norm_path, note = self.normalize_custom_scan_path(path)
        if not os.path.isdir(norm_path):
            return False
        if note:
            log.info(note)
        from wavecontroller.engine.config_manager import config_manager
        paths = list(config_manager.get("custom_plugin_paths", []))
        if norm_path not in paths:
            paths.append(norm_path)
            config_manager.set("custom_plugin_paths", paths, immediate=True)
        return True

    def remove_custom_scan_path(self, path: str):
        """Removes a directory from the custom scan path list (does not delete anything on disk)."""
        from wavecontroller.engine.config_manager import config_manager
        paths = list(config_manager.get("custom_plugin_paths", []))
        if path in paths:
            paths.remove(path)
            config_manager.set("custom_plugin_paths", paths, immediate=True)

    def _validate_bundle(self, path: str) -> Optional[PluginFormat]:
        """Checks whether a path is a valid VST3, LV2, or CLAP plugin. Returns the detected format, or None."""
        name = os.path.basename(path.rstrip("/"))
        if name.endswith(".clap") and (os.path.isfile(path) or os.path.isdir(path)):
            return PluginFormat.CLAP
        if not os.path.isdir(path):
            return None
        if name.endswith(".vst3"):
            for _, _, files in os.walk(path):
                if any(f.endswith(".so") for f in files):
                    return PluginFormat.VST3
            return None
        if name.endswith(".lv2"):
            if os.path.exists(os.path.join(path, "manifest.ttl")):
                return PluginFormat.LV2
            return None
        # LV2 bundles are sometimes unpacked without a .lv2 suffix, but VST3
        # bundles must be selected by the actual .vst3 directory so package
        # folders are not mistaken for a single installable plugin.
        if os.path.exists(os.path.join(path, "manifest.ttl")):
            return PluginFormat.LV2
        return None

    def _find_installable_bundles(self, source_path: str) -> List[Tuple[str, PluginFormat]]:
        """Returns concrete plugin bundle folders to install from a selected path."""
        fmt = self._validate_bundle(source_path)
        if fmt is not None:
            return [(source_path, fmt)]

        bundles: List[Tuple[str, PluginFormat]] = []
        try:
            entries = sorted(os.listdir(source_path))
        except Exception:
            return bundles

        for entry in entries:
            child_path = os.path.join(source_path, entry)
            child_fmt = self._validate_bundle(child_path)
            if child_fmt is not None:
                bundles.append((child_path, child_fmt))

        if not bundles:
            lv2_sub = self._resolve_multi_format_package_lv2_dir(source_path)
            if lv2_sub:
                return self._find_installable_bundles(lv2_sub)
        return bundles

    def install_plugin_from_path(self, source_path: str) -> tuple:
        """
        Installs VST3/LV2 bundles selected by the user by copying them into the
        standard ~/.vst3 or ~/.lv2 directory and recording ownership in the
        manifest, so they can later be safely removed via the UI.
        Returns (success: bool, message: str).
        """
        source_path = os.path.abspath(os.path.expanduser(source_path))
        if not os.path.exists(source_path):
            return False, "Please select a .vst3, .lv2, or .clap plugin bundle."

        bundles = self._find_installable_bundles(source_path)
        if not bundles:
            return False, "Please select a .vst3/.lv2/.clap plugin bundle or a folder containing plugin bundles."

        installed = []
        converted = []
        skipped = []
        errors = []

        for bundle_path, fmt in bundles:
            if fmt == PluginFormat.VST3:
                dest_dir = os.path.expanduser("~/.vst3")
            elif fmt == PluginFormat.CLAP:
                dest_dir = os.path.expanduser("~/.clap")
            else:
                dest_dir = os.path.expanduser("~/.lv2")
            os.makedirs(dest_dir, exist_ok=True)
            bundle_name = os.path.basename(bundle_path.rstrip("/"))
            dest_path = os.path.join(dest_dir, bundle_name)

            if os.path.lexists(dest_path):
                manifest_entry = self._manifest.get(dest_path, {})
                is_same_source_symlink = os.path.islink(dest_path) and os.path.realpath(dest_path) == os.path.realpath(bundle_path)
                if manifest_entry.get("source_path") == bundle_path or is_same_source_symlink:
                    if os.path.islink(dest_path):
                        try:
                            os.remove(dest_path)
                            shutil.copytree(bundle_path, dest_path, symlinks=True)
                            manifest_entry = dict(manifest_entry)
                            manifest_entry["format"] = fmt.value
                            manifest_entry["source_path"] = bundle_path
                            manifest_entry["install_path"] = dest_path
                            manifest_entry["install_method"] = "copy"
                            manifest_entry["converted_at"] = time.time()
                            manifest_entry.pop("symlink_path", None)
                            with self._lock:
                                self._manifest[dest_path] = manifest_entry
                            converted.append(bundle_name)
                        except Exception as e:
                            errors.append(f"{bundle_name}: failed to convert symlink install to copy: {e}")
                        continue
                    skipped.append(bundle_name)
                    continue
                if not manifest_entry and os.path.isdir(dest_path) and not os.path.islink(dest_path):
                    with self._lock:
                        self._manifest[dest_path] = {
                            "format": fmt.value,
                            "source_path": bundle_path,
                            "install_path": dest_path,
                            "install_method": "copy",
                            "adopted_at": time.time()
                        }
                    converted.append(bundle_name)
                    continue
                errors.append(f"'{bundle_name}' already exists at {dest_path}")
                continue

            try:
                if os.path.isdir(bundle_path):
                    shutil.copytree(bundle_path, dest_path, symlinks=True)
                else:
                    shutil.copy2(bundle_path, dest_path)
            except Exception as e:
                errors.append(f"{bundle_name}: {e}")
                continue

            with self._lock:
                self._manifest[dest_path] = {
                    "format": fmt.value,
                    "source_path": bundle_path,
                    "install_path": dest_path,
                    "install_method": "copy",
                    "installed_at": time.time()
                }
            installed.append(bundle_name)

        if installed or converted:
            with self._lock:
                self._save_manifest()
            if converted and not installed:
                return True, f"Converted {len(converted)} plugin bundle(s) to copied installs. Rescanning..."
            if converted:
                return True, f"Installed {len(installed)} and converted {len(converted)} plugin bundle(s). Rescanning..."
            return True, f"Installed {len(installed)} plugin bundle(s). Rescanning..."

        if errors:
            return False, "; ".join(errors)
        return False, f"{len(skipped)} plugin bundle(s) already installed."

    def remove_installed_plugin(self, plugin_id: str) -> tuple:
        """
        Removes a plugin previously installed via install_plugin_from_path(). Only removes
        the copied bundle WaveController created (never the original source, and never
        anything found in a system/user directory the app didn't install itself).
        Returns (success: bool, message: str).
        """
        with self._lock:
            plugin = self._plugins.get(plugin_id)
            if not plugin or not plugin.is_user_installed:
                return False, "This plugin was not installed via WaveController and cannot be removed here."
            install_path = plugin.path
            manifest_entry = self._manifest.get(install_path)

        if not manifest_entry:
            return False, "No installation record found for this plugin."

        try:
            if os.path.islink(install_path):
                os.remove(install_path)
            elif os.path.isdir(install_path):
                shutil.rmtree(install_path)
            elif os.path.exists(install_path):
                os.remove(install_path)
        except Exception as e:
            return False, f"Failed to remove plugin: {e}"

        with self._lock:
            self._manifest.pop(install_path, None)
            self._save_manifest(merge_existing=False)

        return True, f"Removed '{plugin.name}'."

    def scan_async(self, callback: Optional[Callable[[List[AudioPlugin]], None]] = None):
        """Starts plugin scanning in a background worker thread."""
        with self._lock:
            if self._is_scanning:
                log.warning("Plugin scan already in progress.")
                return
            self._is_scanning = True

        def _worker():
            try:
                log.info("Starting audio plugin discovery scan...")
                results = self._perform_scan()
                with self._lock:
                    self._plugins = results
                    self._is_scanning = False
                self._save_cache()
                log.info(f"Plugin scan complete. Found {len(results)} plugins.")

                if callback:
                    plugins_list = list(results.values())
                    GLib.idle_add(lambda: callback(plugins_list))
            except Exception as e:
                log.error(f"Error during plugin scan: {e}", exc_info=True)
                with self._lock:
                    self._is_scanning = False
                if callback:
                    with self._lock:
                        plugins_list = list(self._plugins.values())
                    GLib.idle_add(lambda: callback(plugins_list))

        t = threading.Thread(target=_worker, name="WaveController-PluginScanner", daemon=True)
        t.start()

    def _perform_scan(self) -> Dict[str, AudioPlugin]:
        """Executes discovery across all formats."""
        discovered: Dict[str, AudioPlugin] = {}

        custom_paths = self._get_custom_scan_paths()
        effective_vst3_custom: List[str] = []
        effective_lv2_custom: List[str] = []
        for cp in custom_paths:
            lv2_sub = self._resolve_multi_format_package_lv2_dir(cp)
            if lv2_sub:
                effective_lv2_custom.append(lv2_sub)
            else:
                effective_vst3_custom.append(cp)
                effective_lv2_custom.append(cp)

        # 1. Register Built-in Vocal DSP Suite
        for p in self._get_builtin_plugins():
            discovered[p.id] = p

        def _unique_dirs(paths: List[str]) -> List[str]:
            seen_real: set = set()
            unique: List[str] = []
            for p in paths:
                if not os.path.isdir(p):
                    continue
                real = os.path.realpath(p)
                if real not in seen_real:
                    seen_real.add(real)
                    unique.append(p)
            return unique

        # 2. Scan VST3
        for path in _unique_dirs(self.DEFAULT_VST3_PATHS + effective_vst3_custom):
            vst_plugins = self._scan_vst3_directory(path)
            for p in vst_plugins:
                discovered[p.id] = p

        # 3. Scan LV2
        for path in _unique_dirs(self.DEFAULT_LV2_PATHS + effective_lv2_custom):
            lv2_plugins = self._scan_lv2_directory(path)
            for p in lv2_plugins:
                discovered[p.id] = p

        # 4. Scan LADSPA
        for path in _unique_dirs(self.DEFAULT_LADSPA_PATHS):
            ladspa_plugins = self._scan_ladspa_directory(path)
            for p in ladspa_plugins:
                discovered[p.id] = p

        # 5. Scan CLAP
        for path in _unique_dirs(self.DEFAULT_CLAP_PATHS):
            clap_plugins = self._scan_clap_directory(path)
            for p in clap_plugins:
                discovered[p.id] = p

        self._disambiguate_lv2_names(discovered)

        # Mark plugins installed through WaveController's Install Effect flow as removable
        with self._lock:
            manifest_paths = set(self._manifest.keys())
        for p in discovered.values():
            if p.path in manifest_paths:
                p.is_user_installed = True

        return discovered

    @staticmethod
    def _disambiguate_lv2_names(discovered: Dict[str, AudioPlugin]) -> None:
        """
        Appends `(Mono)` / `(Stereo)` (or bundle stem fallback) when distinct LV2
        plugins declare the exact same `doap:name` (e.g. `rnnoise_mono.lv2` and
        `rnnoise_stereo.lv2` both naming themselves 'RNNoise suppression for voice').
        """
        by_name: Dict[str, List[AudioPlugin]] = {}
        for p in discovered.values():
            if p.format == PluginFormat.LV2 and p.name:
                by_name.setdefault(p.name.strip().lower(), []).append(p)

        for group in by_name.values():
            if len(group) <= 1:
                continue
            topo_labels: Dict[str, str] = {}
            for p in group:
                n_in = len(p.audio_input_ports or [])
                n_out = len(p.audio_output_ports or [])
                if n_in == 1 and n_out == 1:
                    topo_labels[p.id] = "Mono"
                elif n_in == 2 and n_out == 2:
                    topo_labels[p.id] = "Stereo"
                elif n_in == 1 and n_out == 2:
                    topo_labels[p.id] = "Mono → Stereo"
                elif n_in == 2 and n_out == 1:
                    topo_labels[p.id] = "Stereo → Mono"

            # Apply channel-topology labels when they distinguish plugins in the group
            if len(set(topo_labels.values())) > 1:
                for p in group:
                    label = topo_labels.get(p.id)
                    if label and label.lower() not in p.name.lower():
                        p.name = f"{p.name} ({label})"

            # Fallback to bundle stem if any titles still collide
            remaining: Dict[str, List[AudioPlugin]] = {}
            for p in group:
                remaining.setdefault(p.name.strip().lower(), []).append(p)
            for dup_group in remaining.values():
                if len(dup_group) <= 1:
                    continue
                for p in dup_group:
                    stem = os.path.splitext(os.path.basename((p.path or "").rstrip("/")))[0]
                    if stem and stem.lower() not in p.name.lower():
                        p.name = f"{p.name} ({stem})"

    # --------------------------------------------------------------------------
    # Built-in Plugins
    # --------------------------------------------------------------------------
    def _get_builtin_plugins(self) -> List[AudioPlugin]:
        """Defines WaveController's native PipeWire filter-chain DSP suite."""
        return [
            AudioPlugin(
                id="builtin.rnnoise",
                name="AI Noise Suppression (RNNoise)",
                format=PluginFormat.BUILTIN,
                category=PluginCategory.NOISE_REDUCTION,
                vendor="WaveController",
                version="1.0.0",
                description="Neural network based noise suppression that eliminates background fan noise, keyboard clicks, and room hum.",
                is_builtin=True,
                parameters=[
                    PluginParameter(id="vad_threshold", name="VAD Sensitivity", min_value=0.0, max_value=100.0, default_value=50.0, current_value=50.0, unit="%")
                ]
            ),
            AudioPlugin(
                id="builtin.noisegate",
                name="Broadcast Noise Gate",
                format=PluginFormat.BUILTIN,
                category=PluginCategory.NOISE_REDUCTION,
                vendor="WaveController",
                version="1.0.0",
                description="Mutes audio below a specified threshold to eliminate room bleed when silent.",
                is_builtin=True,
                parameters=[
                    PluginParameter(id="threshold_db", name="Threshold", min_value=-80.0, max_value=0.0, default_value=-45.0, current_value=-45.0, unit="dB"),
                    PluginParameter(id="attack_ms", name="Attack", min_value=1.0, max_value=100.0, default_value=10.0, current_value=10.0, unit="ms"),
                    PluginParameter(id="release_ms", name="Release", min_value=10.0, max_value=1000.0, default_value=150.0, current_value=150.0, unit="ms")
                ]
            ),
            AudioPlugin(
                id="builtin.highpass",
                name="Vocal Low-Cut / High-Pass",
                format=PluginFormat.BUILTIN,
                category=PluginCategory.EQUALIZER,
                vendor="WaveController",
                version="1.0.0",
                description="Attenuates low-frequency mechanical rumble, desk thumps, and microphone plosives.",
                is_builtin=True,
                parameters=[
                    PluginParameter(id="freq_hz", name="Cutoff Frequency", min_value=20.0, max_value=300.0, default_value=80.0, current_value=80.0, unit="Hz")
                ]
            ),
            AudioPlugin(
                id="builtin.peq3",
                name="Parametric Vocal Equalizer (3-Band)",
                format=PluginFormat.BUILTIN,
                category=PluginCategory.EQUALIZER,
                vendor="WaveController",
                version="1.0.0",
                description="Broadcast 3-band parametric EQ for bass warmth, speech clarity, and vocal air.",
                is_builtin=True,
                parameters=[
                    PluginParameter(id="low_gain_db", name="Bass (120 Hz)", min_value=-15.0, max_value=15.0, default_value=0.0, current_value=0.0, unit="dB"),
                    PluginParameter(id="mid_gain_db", name="Presence (2.5 kHz)", min_value=-15.0, max_value=15.0, default_value=2.0, current_value=2.0, unit="dB"),
                    PluginParameter(id="high_gain_db", name="Air (10 kHz)", min_value=-15.0, max_value=15.0, default_value=1.5, current_value=1.5, unit="dB")
                ]
            ),
            AudioPlugin(
                id="builtin.compressor",
                name="Broadcast Vocal Compressor",
                format=PluginFormat.BUILTIN,
                category=PluginCategory.DYNAMICS,
                vendor="WaveController",
                version="1.0.0",
                description="Controls vocal dynamic range, elevating quiet whispers while taming loud shouting.",
                is_builtin=True,
                parameters=[
                    PluginParameter(id="threshold_db", name="Threshold", min_value=-60.0, max_value=0.0, default_value=-18.0, current_value=-18.0, unit="dB"),
                    PluginParameter(id="ratio", name="Ratio", min_value=1.0, max_value=20.0, default_value=4.0, current_value=4.0, unit=":1"),
                    PluginParameter(id="attack_ms", name="Attack", min_value=1.0, max_value=100.0, default_value=15.0, current_value=15.0, unit="ms"),
                    PluginParameter(id="release_ms", name="Release", min_value=10.0, max_value=1000.0, default_value=100.0, current_value=100.0, unit="ms"),
                    PluginParameter(id="makeup_gain_db", name="Makeup Gain", min_value=0.0, max_value=24.0, default_value=3.0, current_value=3.0, unit="dB")
                ]
            ),
            AudioPlugin(
                id="builtin.deesser",
                name="Vocal De-Esser",
                format=PluginFormat.BUILTIN,
                category=PluginCategory.DYNAMICS,
                vendor="WaveController",
                version="1.0.0",
                description="Reduces harsh high-frequency sibilance ('s', 'sh', and 't' sounds).",
                is_builtin=True,
                parameters=[
                    PluginParameter(id="frequency_hz", name="Frequency", min_value=4000.0, max_value=10000.0, default_value=6000.0, current_value=6000.0, unit="Hz"),
                    PluginParameter(id="threshold_db", name="Threshold", min_value=-50.0, max_value=0.0, default_value=-24.0, current_value=-24.0, unit="dB"),
                    PluginParameter(id="amount_db", name="Reduction", min_value=0.0, max_value=20.0, default_value=6.0, current_value=6.0, unit="dB")
                ]
            ),
            AudioPlugin(
                id="builtin.limiter",
                name="Broadcast Peak Limiter",
                format=PluginFormat.BUILTIN,
                category=PluginCategory.DYNAMICS,
                vendor="WaveController",
                version="1.0.0",
                description="Brickwall peak limiter preventing digital clipping (0 dBFS ceiling guard).",
                is_builtin=True,
                parameters=[
                    PluginParameter(id="ceiling_db", name="Ceiling", min_value=-12.0, max_value=0.0, default_value=-0.5, current_value=-0.5, unit="dBFS"),
                    PluginParameter(id="release_ms", name="Release", min_value=10.0, max_value=500.0, default_value=50.0, current_value=50.0, unit="ms")
                ]
            )
        ]

    # --------------------------------------------------------------------------
    # VST3 Scanner
    # --------------------------------------------------------------------------
    def _scan_vst3_directory(self, base_path: str) -> List[AudioPlugin]:
        plugins = []
        try:
            entries = os.listdir(base_path)
        except Exception:
            return plugins

        for entry in entries:
            full_path = os.path.join(base_path, entry)
            if entry.endswith(".vst3"):
                plugin = self._parse_vst3_bundle(full_path)
                if plugin:
                    plugins.append(plugin)
            elif os.path.isdir(full_path):
                # Check subdirectories 1 level deep (vendor folders)
                try:
                    sub_entries = os.listdir(full_path)
                    for sub in sub_entries:
                        if sub.endswith(".vst3"):
                            sub_path = os.path.join(full_path, sub)
                            plugin = self._parse_vst3_bundle(sub_path, vendor_hint=entry)
                            if plugin:
                                plugins.append(plugin)
                except Exception:
                    pass

        return plugins

    def _parse_vst3_bundle(self, bundle_path: str, vendor_hint: str = "Unknown") -> Optional[AudioPlugin]:
        """Parses a standard .vst3 bundle directory."""
        if not os.path.isdir(bundle_path):
            return None

        bundle_name = os.path.basename(bundle_path)
        raw_name = os.path.splitext(bundle_name)[0]

        # Locate binary inside bundle
        binary_path = ""
        possible_bin_paths = [
            os.path.join(bundle_path, "Contents", "x86_64-linux", f"{raw_name}.so"),
            os.path.join(bundle_path, "Contents", "x86_64-linux"),
            os.path.join(bundle_path, f"{raw_name}.so")
        ]
        for p in possible_bin_paths:
            if os.path.isfile(p):
                binary_path = p
                break
            elif os.path.isdir(p):
                # Search for any .so inside x86_64-linux
                sos = glob.glob(os.path.join(p, "*.so"))
                if sos:
                    binary_path = sos[0]
                    break

        # Check for moduleinfo.json (Steinberg VST3 SDK metadata)
        info_paths = [
            os.path.join(bundle_path, "Contents", "Resources", "moduleinfo.json"),
            os.path.join(bundle_path, "moduleinfo.json")
        ]
        plugin_name = raw_name
        vendor = vendor_hint
        version = "1.0.0"
        description = f"VST3 Audio Plugin: {raw_name}"
        category = self._infer_category_from_name(raw_name)

        for ip in info_paths:
            if os.path.exists(ip):
                try:
                    with open(ip, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if "Name" in data:
                            plugin_name = data["Name"]
                        if "Vendor" in data:
                            vendor = data["Vendor"]
                        if "Version" in data:
                            version = data["Version"]
                        if "Description" in data:
                            description = data["Description"]
                        if "SubCategories" in data and isinstance(data["SubCategories"], list):
                            category = self._map_vst3_subcategories(data["SubCategories"])
                except Exception as e:
                    log.debug(f"Could not parse moduleinfo.json in {bundle_path}: {e}")

        plugin_id = f"vst3.{raw_name.lower().replace(' ', '_')}"

        return AudioPlugin(
            id=plugin_id,
            name=plugin_name,
            format=PluginFormat.VST3,
            category=category,
            vendor=vendor,
            version=version,
            description=description,
            path=bundle_path,
            binary_path=binary_path,
            is_builtin=False,
            has_custom_gui=True
        )

    # --------------------------------------------------------------------------
    # LV2 Scanner
    # --------------------------------------------------------------------------
    def _scan_lv2_directory(self, base_path: str, _depth: int = 0) -> List[AudioPlugin]:
        plugins: List[AudioPlugin] = []
        if not os.path.isdir(base_path):
            return plugins

        # Support pointing a custom scan path directly at a .lv2 bundle folder
        if (os.path.basename(base_path).endswith(".lv2")
                and os.path.exists(os.path.join(base_path, "manifest.ttl"))):
            return self._parse_lv2_bundle(base_path)

        try:
            entries = sorted(os.listdir(base_path))
        except Exception:
            return plugins

        for entry in entries:
            full_path = os.path.join(base_path, entry)
            if not os.path.isdir(full_path):
                continue
            if entry.endswith(".lv2"):
                plugins.extend(self._parse_lv2_bundle(full_path))
            elif _depth < 2 and not entry.startswith("."):
                # Also discover bundles unpacked inside a parent directory (e.g. ~/libaudio/lv2/*.lv2)
                if os.path.exists(os.path.join(full_path, "manifest.ttl")):
                    plugins.extend(self._parse_lv2_bundle(full_path))
                else:
                    plugins.extend(self._scan_lv2_directory(full_path, _depth + 1))

        return plugins

    @staticmethod
    def _split_ttl_statements(src: str) -> List[str]:
        """Splits Turtle (.ttl) text into top-level `.`-terminated statements."""
        out: List[str] = []
        cur: List[str] = []
        in_quote = False
        in_angle = False
        in_comment = False
        prev_escape = False
        bracket_depth = 0

        for ch in src:
            if in_comment:
                if ch == "\n":
                    in_comment = False
                    cur.append(ch)
                continue
            if not in_quote and not in_angle and ch == "#":
                in_comment = True
                continue
            if ch == '"' and not in_angle and not prev_escape:
                in_quote = not in_quote
            if not in_quote:
                if ch == "<":
                    in_angle = True
                elif ch == ">":
                    in_angle = False
                elif not in_angle:
                    if ch == "[":
                        bracket_depth += 1
                    elif ch == "]" and bracket_depth > 0:
                        bracket_depth -= 1
            prev_escape = (ch == "\\") and not prev_escape

            if not in_quote and not in_angle and bracket_depth == 0 and ch == ".":
                stmt = "".join(cur).strip()
                if stmt:
                    out.append(stmt)
                cur.clear()
            else:
                cur.append(ch)

        tail = "".join(cur).strip()
        if tail:
            out.append(tail)
        return out

    @staticmethod
    def _parse_ttl_prefixes(statements: List[str]) -> Dict[str, str]:
        """Extracts `@prefix alias: <base_uri>` mappings from Turtle statements."""
        prefixes: Dict[str, str] = {}
        for stmt in statements:
            m = re.match(r'(?:@prefix|PREFIX)\s+([A-Za-z0-9_-]*):\s*<([^>]+)>', stmt, re.IGNORECASE)
            if m:
                prefixes[m.group(1)] = m.group(2)
        return prefixes

    @staticmethod
    def _resolve_ttl_subject(stmt: str, prefixes: Dict[str, str]) -> str:
        """Resolves the leading Turtle subject (`<uri>` or `prefix:local`) to a full URI."""
        s = stmt.lstrip()
        if s.startswith("<"):
            end = s.find(">")
            if end > 1:
                return s[1:end]
            return ""
        m = re.match(r'([A-Za-z0-9_-]*):([A-Za-z0-9_.\-/~%]+)', s)
        if m:
            base = prefixes.get(m.group(1))
            if base:
                return f"{base}{m.group(2)}"
        return ""

    @staticmethod
    def _extract_see_also_files(stmt: str) -> List[str]:
        """Extracts all `<file.ttl>` targets referenced by `rdfs:seeAlso` in a statement."""
        files: List[str] = []
        # Match `rdfs:seeAlso <a.ttl>` as well as comma-separated `rdfs:seeAlso <a.ttl>, <b.ttl>`
        for m in re.finditer(r'rdfs:seeAlso\s+([^;]+)', stmt):
            for fmatch in re.finditer(r'<([^>]+)>', m.group(1)):
                rel = fmatch.group(1).strip()
                if rel and rel not in files:
                    files.append(rel)
        return files

    @staticmethod
    def _extract_bracket_blocks(src: str) -> List[str]:
        """Extracts top-level `[ ... ]` blocks cleanly, preserving nested `[ ... ]` (e.g. scalePoint)."""
        blocks: List[str] = []
        depth = 0
        cur: List[str] = []
        in_quote = False
        in_comment = False
        prev_escape = False

        for ch in src:
            if in_comment:
                if ch == "\n":
                    in_comment = False
                continue
            if not in_quote and ch == "#":
                in_comment = True
                continue
            if ch == '"' and not prev_escape:
                in_quote = not in_quote
            prev_escape = (ch == "\\") and not prev_escape

            if not in_quote:
                if ch == "[":
                    if depth == 0:
                        cur.clear()
                    else:
                        cur.append(ch)
                    depth += 1
                    continue
                elif ch == "]":
                    if depth > 0:
                        depth -= 1
                        if depth == 0:
                            blocks.append("".join(cur))
                            cur.clear()
                        else:
                            cur.append(ch)
                    continue
            if depth > 0:
                cur.append(ch)

        return blocks

    @staticmethod
    def _is_optional_or_sidechain_audio_port(block: str, symbol: str, name: str) -> bool:
        """Returns True for optional sidechain LV2 audio ports (e.g. LSP Autogain Mono `sc`)."""
        if "lv2:connectionOptional" in block:
            return True
        lower_block = block.lower()
        if "pg:sidechain" in lower_block or "sidechain" in lower_block:
            return True
        sym_l = symbol.lower()
        name_l = name.lower()
        if sym_l in ("sc", "sc_in", "sc_l", "sc_r", "sidechain", "sidechain_l", "sidechain_r"):
            return True
        if "sidechain" in name_l or "side-chain" in name_l or "side chain" in name_l:
            return True
        return False

    def _extract_plugin_ttl_section(self, ttl_data: str, uri: str) -> str:
        """If a single .ttl file describes multiple plugins, isolate the statement(s) for `uri`."""
        statements = self._split_ttl_statements(ttl_data)
        prefixes = self._parse_ttl_prefixes(statements)
        matching = [
            stmt for stmt in statements
            if self._resolve_ttl_subject(stmt, prefixes) == uri
        ]
        if matching:
            return "\n".join(matching)
        return ttl_data

    def _parse_lv2_bundle(self, bundle_path: str) -> List[AudioPlugin]:
        """Parses an LV2 bundle directory and extracts every plugin cleanly from manifest.ttl."""
        manifest_path = os.path.join(bundle_path, "manifest.ttl")
        if not os.path.exists(manifest_path):
            return []

        plugins: List[AudioPlugin] = []
        bundle_name = os.path.basename(bundle_path)
        default_name = os.path.splitext(bundle_name)[0]

        try:
            with open(manifest_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()

            statements = self._split_ttl_statements(content)
            prefixes = self._parse_ttl_prefixes(statements)

            # Determine LV2 core prefix aliases that map to http://lv2plug.in/ns/lv2core#
            lv2_prefixes = {"lv2"}
            for alias, base in prefixes.items():
                if base.rstrip("#/") == "http://lv2plug.in/ns/lv2core":
                    lv2_prefixes.add(alias)

            # Global fallback binary in case lv2:binary is declared on a shared statement
            global_bin_match = re.search(r'lv2:binary\s+<([^>]+)>', content)
            global_bin_name = global_bin_match.group(1) if global_bin_match else ""

            # Group statements per plugin URI (handles multi-plugin bundles like lsp-plugins.lv2)
            plugin_entries: Dict[str, Dict[str, Any]] = {}
            plugin_order: List[str] = []

            for stmt in statements:
                if stmt.startswith("@prefix") or stmt.lower().startswith("prefix "):
                    continue
                subj_uri = self._resolve_ttl_subject(stmt, prefixes)
                if not subj_uri:
                    continue

                is_plugin_decl = (
                    "http://lv2plug.in/ns/lv2core#Plugin" in stmt
                    or any(re.search(rf'\b{re.escape(pfx)}:Plugin\b', stmt) for pfx in lv2_prefixes)
                )
                if not is_plugin_decl and subj_uri not in plugin_entries:
                    continue

                if subj_uri not in plugin_entries:
                    plugin_entries[subj_uri] = {
                        "binary": "",
                        "see_also": [],
                        "manifest_stmt": stmt,
                    }
                    plugin_order.append(subj_uri)
                else:
                    plugin_entries[subj_uri]["manifest_stmt"] += "\n" + stmt

                bin_m = re.search(r'lv2:binary\s+<([^>]+)>', stmt)
                if bin_m and not plugin_entries[subj_uri]["binary"]:
                    plugin_entries[subj_uri]["binary"] = bin_m.group(1)

                for rel in self._extract_see_also_files(stmt):
                    if rel not in plugin_entries[subj_uri]["see_also"]:
                        plugin_entries[subj_uri]["see_also"].append(rel)

            ttl_file_cache: Dict[str, str] = {}
            ttl_index_cache: Dict[str, Dict[str, str]] = {}

            def _read_bundle_ttl(rel_file: str) -> str:
                if rel_file in ttl_file_cache:
                    return ttl_file_cache[rel_file]
                ttl_path = os.path.join(bundle_path, rel_file)
                data = ""
                if os.path.exists(ttl_path):
                    try:
                        with open(ttl_path, "r", encoding="utf-8", errors="ignore") as tf:
                            data = tf.read()
                    except Exception:
                        data = ""
                ttl_file_cache[rel_file] = data
                return data

            def _get_ttl_subject_index(rel_file: str, raw_ttl: str) -> Dict[str, str]:
                if rel_file in ttl_index_cache:
                    return ttl_index_cache[rel_file]
                stmts = self._split_ttl_statements(raw_ttl)
                pfx = self._parse_ttl_prefixes(stmts)
                grouped: Dict[str, List[str]] = {}
                for st in stmts:
                    subj = self._resolve_ttl_subject(st, pfx)
                    if subj:
                        grouped.setdefault(subj, []).append(st)
                idx_map = {k: "\n".join(v) for k, v in grouped.items()}
                ttl_index_cache[rel_file] = idx_map
                return idx_map

            def _build_plugin_from_ttl(uri: str, bin_name: str, see_also_files: List[str], manifest_stmt: str) -> AudioPlugin:
                plugin_ttl_chunks: List[str] = []
                for rel_file in see_also_files:
                    raw_ttl = _read_bundle_ttl(rel_file)
                    if raw_ttl:
                        if uri:
                            subj_idx = _get_ttl_subject_index(rel_file, raw_ttl)
                            plugin_ttl_chunks.append(subj_idx.get(uri, raw_ttl))
                        else:
                            plugin_ttl_chunks.append(raw_ttl)
                plugin_ttl = "\n".join(plugin_ttl_chunks)
                search_ttl = f"{plugin_ttl}\n{manifest_stmt}" if plugin_ttl else manifest_stmt

                # Extract per-plugin binary fallback from secondary ttl if omitted in manifest
                resolved_bin = bin_name
                if not resolved_bin:
                    bm = re.search(r'lv2:binary\s+<([^>]+)>', search_ttl)
                    resolved_bin = bm.group(1) if bm else global_bin_name
                binary_path = os.path.join(bundle_path, resolved_bin) if resolved_bin else ""

                # Extract per-plugin name (doap:name)
                name_match = re.search(r'doap:name\s+"([^"]+)"', search_ttl)
                if name_match:
                    name = name_match.group(1).strip()
                elif uri:
                    slug = uri.rstrip("/#").rsplit("/", 1)[-1].rsplit("#", 1)[-1]
                    name = slug.replace("_", " ").replace("-", " ").title() if slug else default_name
                else:
                    name = default_name

                # Extract vendor hint (foaf:name or LSP URI)
                vendor = "LV2"
                if "lsp-plug.in" in uri.lower() or "lsp-plugins" in bundle_name.lower():
                    vendor = "LSP Plugins"
                else:
                    foaf_m = re.search(r'foaf:name\s+"([^"]+)"', search_ttl)
                    if foaf_m:
                        vendor = foaf_m.group(1).strip()

                # Infer category strictly from THIS plugin's own TTL metadata & name
                cat_hint = name
                for cat_key in [
                    "Compressor", "Expander", "Limiter", "Gate", "Autogain", "Gain",
                    "ParaEQ", "EQ", "Reverb", "Delay", "Filter", "Dynamics", "Utility",
                ]:
                    if cat_key.lower() in name.lower():
                        cat_hint = cat_key
                        break
                else:
                    for rdf_class, mapped in [
                        ("CompressorPlugin", "Compressor"),
                        ("ExpanderPlugin", "Expander"),
                        ("LimiterPlugin", "Limiter"),
                        ("GatePlugin", "Gate"),
                        ("DynamicsPlugin", "Compressor"),
                        ("EQPlugin", "EQ"),
                        ("ParaEQPlugin", "EQ"),
                        ("ReverbPlugin", "Reverb"),
                        ("DelayPlugin", "Delay"),
                        ("FilterPlugin", "Filter"),
                        ("AmplifierPlugin", "Utility"),
                        ("UtilityPlugin", "Utility"),
                    ]:
                        if rdf_class in search_ttl:
                            cat_hint = mapped
                            break
                category = self._infer_category_from_name(cat_hint)

                in_ports, out_ports, params = self._parse_lv2_ports(search_ttl)

                if uri:
                    clean_id = f"lv2.{uri.replace('://', '_').replace('/', '_').replace('#', '_').replace('.', '_')}"
                else:
                    clean_id = f"lv2.{default_name.lower().replace(' ', '_')}"

                return AudioPlugin(
                    id=clean_id,
                    name=name,
                    format=PluginFormat.LV2,
                    category=category,
                    vendor=vendor,
                    version="1.0.0",
                    description=f"LV2 Audio Plugin: {name}",
                    path=bundle_path,
                    binary_path=binary_path,
                    plugin_uri=uri,
                    audio_input_ports=in_ports,
                    audio_output_ports=out_ports,
                    parameters=params,
                    is_builtin=False,
                    has_custom_gui=True,
                )

            if plugin_order:
                for uri in plugin_order:
                    meta = plugin_entries[uri]
                    plugins.append(
                        _build_plugin_from_ttl(
                            uri=uri,
                            bin_name=meta["binary"],
                            see_also_files=meta["see_also"],
                            manifest_stmt=meta["manifest_stmt"],
                        )
                    )
            else:
                # Fallback single bundle entry if manifest has no explicit lv2:Plugin declaration
                fallback_see_also = self._extract_see_also_files(content)
                plugins.append(
                    _build_plugin_from_ttl(
                        uri="",
                        bin_name=global_bin_name,
                        see_also_files=fallback_see_also,
                        manifest_stmt=content,
                    )
                )
        except Exception as e:
            log.debug(f"Error reading LV2 bundle {bundle_path}: {e}")

        return plugins

    def _parse_lv2_ports(self, ttl_data: str) -> Tuple[List[str], List[str], List[PluginParameter]]:
        """Extracts primary LV2 audio port symbols and input controls from Turtle metadata."""
        primary_audio_inputs: List[str] = []
        optional_audio_inputs: List[str] = []
        primary_audio_outputs: List[str] = []
        optional_audio_outputs: List[str] = []
        controls: List[PluginParameter] = []

        parsed_ports = []
        seen_indices = set()
        for block in self._extract_bracket_blocks(ttl_data):
            if "lv2:AudioPort" not in block and "lv2:ControlPort" not in block:
                continue
            symbol_match = re.search(r'lv2:symbol\s+"([^"]+)"', block)
            if not symbol_match:
                continue
            index_match = re.search(r'lv2:index\s+([0-9]+)', block)
            index = int(index_match.group(1)) if index_match else len(parsed_ports)
            if index in seen_indices:
                continue
            seen_indices.add(index)
            name_match = re.search(r'lv2:name\s+"([^"]+)"', block)
            default_match = re.search(r'lv2:default\s+([-+0-9.eE]+)', block)
            min_match = re.search(r'lv2:minimum\s+([-+0-9.eE]+)', block)
            max_match = re.search(r'lv2:maximum\s+([-+0-9.eE]+)', block)

            symbol = symbol_match.group(1)
            parsed_ports.append((index, block, symbol, name_match, default_match, min_match, max_match))

        for _, block, symbol, name_match, default_match, min_match, max_match in sorted(parsed_ports, key=lambda p: p[0]):
            pname = name_match.group(1) if name_match else symbol.replace("_", " ").title()
            if "lv2:AudioPort" in block:
                is_opt = self._is_optional_or_sidechain_audio_port(block, symbol, pname)
                if "lv2:InputPort" in block:
                    if is_opt:
                        optional_audio_inputs.append(symbol)
                    else:
                        primary_audio_inputs.append(symbol)
                elif "lv2:OutputPort" in block:
                    if is_opt:
                        optional_audio_outputs.append(symbol)
                    else:
                        primary_audio_outputs.append(symbol)
            elif "lv2:ControlPort" in block and "lv2:InputPort" in block:
                try:
                    default_value = float(default_match.group(1)) if default_match else 0.0
                    min_value = float(min_match.group(1)) if min_match else 0.0
                    max_value = float(max_match.group(1)) if max_match else 1.0
                except ValueError:
                    default_value = 0.0
                    min_value = 0.0
                    max_value = 1.0
                controls.append(PluginParameter(
                    id=symbol,
                    name=pname,
                    min_value=min_value,
                    max_value=max_value,
                    default_value=default_value,
                    current_value=default_value,
                    step=0.01
                ))

        audio_inputs = primary_audio_inputs if primary_audio_inputs else optional_audio_inputs
        audio_outputs = primary_audio_outputs if primary_audio_outputs else optional_audio_outputs
        return audio_inputs, audio_outputs, controls

    # --------------------------------------------------------------------------
    # LADSPA Scanner
    # --------------------------------------------------------------------------
    def _scan_ladspa_directory(self, base_path: str) -> List[AudioPlugin]:
        plugins = []
        try:
            entries = os.listdir(base_path)
        except Exception:
            return plugins

        for entry in entries:
            if entry.endswith(".so"):
                full_path = os.path.join(base_path, entry)
                raw_name = entry[:-3]
                cat = self._infer_category_from_name(raw_name)

                # Special-case RNNoise ladspa
                if "rnnoise" in raw_name.lower():
                    cat = PluginCategory.NOISE_REDUCTION

                plugin_id = f"ladspa.{raw_name.lower()}"
                plugins.append(AudioPlugin(
                    id=plugin_id,
                    name=raw_name.replace("_", " ").title(),
                    format=PluginFormat.LADSPA,
                    category=cat,
                    vendor="LADSPA",
                    version="1.0.0",
                    description=f"LADSPA Audio Plugin: {raw_name}",
                    path=full_path,
                    binary_path=full_path,
                    is_builtin=False,
                    has_custom_gui=False
                ))

        return plugins

    # --------------------------------------------------------------------------
    # CLAP Scanner
    # --------------------------------------------------------------------------
    def _scan_clap_directory(self, base_path: str) -> List[AudioPlugin]:
        plugins = []
        try:
            entries = os.listdir(base_path)
        except Exception:
            return plugins

        for entry in entries:
            if entry.endswith(".clap"):
                full_path = os.path.join(base_path, entry)
                raw_name = entry[:-5]
                plugin_id = f"clap.{raw_name.lower().replace(' ', '_')}"
                plugins.append(AudioPlugin(
                    id=plugin_id,
                    name=raw_name,
                    format=PluginFormat.CLAP,
                    category=self._infer_category_from_name(raw_name),
                    vendor="CLAP",
                    version="1.0.0",
                    description=f"CLAP Audio Plugin: {raw_name}",
                    path=full_path,
                    binary_path=full_path,
                    is_builtin=False,
                    has_custom_gui=True
                ))

        return plugins

    # --------------------------------------------------------------------------
    # Classification & Mapping Helpers
    # --------------------------------------------------------------------------
    def _infer_category_from_name(self, name: str) -> PluginCategory:
        n = name.lower()
        if any(k in n for k in ["noise", "denoise", "gate", "suppress", "clean"]):
            return PluginCategory.NOISE_REDUCTION
        if any(k in n for k in ["eq", "equalizer", "filter", "highpass", "lowpass", "bandpass"]):
            return PluginCategory.EQUALIZER
        if any(k in n for k in ["comp", "compressor", "limiter", "deess", "de-ess", "maximizer", "expander", "transient"]):
            return PluginCategory.DYNAMICS
        if any(k in n for k in ["reverb", "delay", "echo", "space", "room", "hall"]):
            return PluginCategory.SPATIAL
        if any(k in n for k in ["pitch", "tune", "chorus", "flanger", "phaser", "vibrato", "tremolo"]):
            return PluginCategory.PITCH
        if any(k in n for k in ["gain", "volume", "meter", "pan", "mono", "stereo", "analyzer", "utility"]):
            return PluginCategory.UTILITY
        return PluginCategory.OTHER

    def _map_vst3_subcategories(self, sub_categories: List[str]) -> PluginCategory:
        text = " ".join(sub_categories).lower()
        if "restoration" in text or "denoise" in text or "gate" in text:
            return PluginCategory.NOISE_REDUCTION
        if "eq" in text or "filter" in text:
            return PluginCategory.EQUALIZER
        if "dynamics" in text or "compressor" in text or "limiter" in text:
            return PluginCategory.DYNAMICS
        if "reverb" in text or "delay" in text:
            return PluginCategory.SPATIAL
        if "pitch" in text or "modulation" in text:
            return PluginCategory.PITCH
        if "tools" in text or "utility" in text:
            return PluginCategory.UTILITY
        return PluginCategory.OTHER

    # --------------------------------------------------------------------------
    # Cache Persistence
    # --------------------------------------------------------------------------
    def _load_cache(self):
        if not os.path.exists(self.CACHE_FILE):
            # First initialization: populate with built-ins
            for p in self._get_builtin_plugins():
                self._plugins[p.id] = p
            return

        try:
            with open(self.CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                plugins_raw = data.get("plugins", {})
                for pid, pdata in plugins_raw.items():
                    self._plugins[pid] = AudioPlugin.from_dict(pdata)
            # Ensure built-ins are always present
            for p in self._get_builtin_plugins():
                self._plugins[p.id] = p
            log.info(f"Loaded {len(self._plugins)} plugins from cache.")
        except Exception as e:
            log.warning(f"Failed to load plugins cache: {e}")
            for p in self._get_builtin_plugins():
                self._plugins[p.id] = p

    def _save_cache(self):
        try:
            os.makedirs(os.path.dirname(self.CACHE_FILE), exist_ok=True)
            with self._lock:
                plugins_dict = {pid: p.to_dict() for pid, p in self._plugins.items()}
            data = {
                "version": 1,
                "count": len(plugins_dict),
                "plugins": plugins_dict,
            }
            tmp = f"{self.CACHE_FILE}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self.CACHE_FILE)
            log.debug(f"Saved {len(plugins_dict)} plugins to cache.")
        except Exception as e:
            log.warning(f"Failed to write plugins cache: {e}")


# Singleton instance
plugin_scanner = PluginScanner()
