"""
High-Speed Audio Capture Driver & Studio Peak Math
==================================================
Reads unbuffered raw PCM streams from PipeWire (pw-record) and converts
linear sample amplitudes into OBS/Wave Link studio-grade decibel perceptual curves.
"""

import os
import math
import array
import fcntl
import logging
import subprocess
import threading

try:
    import numpy as _np
except ImportError:
    _np = None

log = logging.getLogger("WaveController.PeakMonitor")

# pw-record writes a Sun AU header (".snd", or "dns." when little-endian) before PCM sent to a pipe.
_AU_HEADER_BYTEORDER = {b".snd": "big", b"dns.": "little"}
_AU_MIN_HEADER_SIZE = 24
_AU_MAX_HEADER_SIZE = 4096

def calc_perceptual_peak(peak_raw: float, rms: float) -> float:
    """Translates raw linear PCM samples into studio-grade decibel/perceptual meter levels.
    
    Uses an OBS/Wave Link broadcast curve from -54 dBFS (0%) to 0 dBFS (100%):
    - Whisper / Background noise (-46 dB): ~10%
    - Speech / Vocals (-18 dB): ~60% - 65%
    - Mastered music (-12 dB to -6 dB): ~80% - 92%
    - True peak transients / 0 dBFS limit: 95% - 100%
    """
    mag = max(peak_raw, rms * 1.8)
    if mag <= 0.002:
        return 0.0
    if mag <= 0.005:
        return (mag - 0.002) / (0.005 - 0.002) * 0.02
    if mag <= 0.025:
        return 0.02 + ((mag - 0.005) / (0.025 - 0.005)) * 0.18
    if mag <= 0.150:
        return 0.20 + ((mag - 0.025) / (0.150 - 0.025)) * 0.40
    if mag <= 0.450:
        return 0.60 + ((mag - 0.150) / (0.450 - 0.150)) * 0.25
    if mag <= 0.850:
        return 0.85 + ((mag - 0.450) / (0.850 - 0.450)) * 0.10
    
    val = 0.95 + ((min(1.0, mag) - 0.850) / 0.150) * 0.05
    return min(1.0, val)

def open_pw_record(node_name: str, target: str = None, channels: int = 2, is_sink: bool = False):
    """Spawns an unbuffered background pw-record process for real-time VU meter telemetry with strict zero-fallback autoconnect gating."""
    cmd = [
        'pw-record',
        '-P', f'node.name={node_name}',
        '-P', f'node.description={node_name}',
        '-P', 'node.autoconnect=false',
        '-P', 'stream.dont-remix=true',
        '-P', 'application.id=org.PulseAudio.pavucontrol',
        '-P', 'application.name=pavucontrol',
        '-P', 'application.icon_name=pavucontrol',
        '-P', 'application.process.binary=pavucontrol',
        '-P', 'media.role=volume-control',
        '--format=s16',
        '--rate=48000',
        f'--channels={channels}',
        '--latency=20ms'
    ]
    target_low = str(target or "").lower()
    is_target_sink = is_sink or bool(target and ('sink' in target_low or 'wavecontroller_submix_' in target_low or 'wavecontroller_channel_' in target_low))
    is_target_source = bool(
        target
        and not is_target_sink
        and (
            target_low.startswith(('alsa_input.', 'bluez_input.'))
            or (not target_low.startswith(('wavecontroller_', 'wave_')) and target_low.endswith(('_source', '.source')))
        )
    )
    if is_target_sink:
        cmd.extend(['-P', 'stream.capture.sink=true'])
    if target and (is_target_sink or is_target_source):
        cmd.extend(['--target', target])
    cmd.append('-')
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.stdout is None:
            raise RuntimeError("PipeWire capture process has no PCM output stream")
        fd = proc.stdout.fileno()
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        threading.Thread(
            target=_log_process_errors,
            args=(proc.stderr, node_name),
            daemon=True,
        ).start()
        return proc
    except Exception as e:
        if proc:
            try:
                proc.terminate()
            except OSError:
                pass
        log.error("Failed to start PipeWire capture for %s: %s", node_name, e)
        return None


def _log_process_errors(stderr, node_name: str):
    if stderr is None:
        return
    try:
        for line in stderr:
            message = line.strip()
            if message:
                log.warning("PipeWire capture for %s: %s", node_name, message)
    except OSError as e:
        log.warning("Could not read PipeWire capture diagnostics for %s: %s", node_name, e)


def _strip_stream_header(proc, data: bytes) -> bytes:
    """Remove the AU header from the start of a pw-record stream so it is never analyzed as PCM."""
    if getattr(proc, "_wavecontroller_header_done", False):
        return data

    pending = getattr(proc, "_wavecontroller_header_pending", b"") + data
    byteorder = _AU_HEADER_BYTEORDER.get(pending[:4])
    if byteorder is None:
        if len(pending) < 4 and any(magic.startswith(pending) for magic in _AU_HEADER_BYTEORDER):
            proc._wavecontroller_header_pending = pending
            return b""
        proc._wavecontroller_header_done = True
        proc._wavecontroller_header_pending = b""
        return pending

    if len(pending) < 8:
        proc._wavecontroller_header_pending = pending
        return b""
    header_size = int.from_bytes(pending[4:8], byteorder)
    if not _AU_MIN_HEADER_SIZE <= header_size <= _AU_MAX_HEADER_SIZE:
        header_size = _AU_MIN_HEADER_SIZE
    if len(pending) < header_size:
        proc._wavecontroller_header_pending = pending
        return b""

    proc._wavecontroller_header_done = True
    proc._wavecontroller_header_pending = b""
    return pending[header_size:]


def drain_and_calc_peaks_with_activity(
    proc, channels: int = 2
) -> tuple[float, float, bool, bool]:
    """Return perceptual peaks, whether PCM arrived, and whether any sample was nonzero."""
    if not proc or proc.poll() is not None:
        return 0.0, 0.0, False, False

    if proc.stdout is None:
        return 0.0, 0.0, False, False

    fd = proc.stdout.fileno()
    all_data = []
    while True:
        try:
            chunk = os.read(fd, 16384)
            if not chunk:
                break
            all_data.append(chunk)
        except (BlockingIOError, InterruptedError):
            break
        except OSError as e:
            if not getattr(proc, "_wavecontroller_pcm_read_error_logged", False):
                proc._wavecontroller_pcm_read_error_logged = True
                log.warning("Could not read PipeWire PCM capture stream: %s", e)
            break

    if not all_data:
        return 0.0, 0.0, False, False

    combined = _strip_stream_header(proc, b"".join(all_data))
    if len(combined) < 2:
        return 0.0, 0.0, False, False

    if len(combined) % 2 != 0:
        combined = combined[:-1]

    if channels != 1 and len(combined) < 4:
        return 0.0, 0.0, False, False

    # Analyze the most recent audio window (up to last 8192 bytes ≈ 42ms)
    window = combined[-8192:] if len(combined) > 8192 else combined
    if _np is not None:
        arr = _np.frombuffer(window, dtype="<i2")
        n_samples = int(arr.size)
        if n_samples < 1:
            return 0.0, 0.0, True, False
        has_signal = bool(_np.any(arr))
        if not has_signal:
            return 0.0, 0.0, True, False
        if channels == 1:
            f = arr.astype(_np.float32)
            rms = math.sqrt(float(_np.dot(f, f)) / n_samples) / 32768.0
            peak_raw = float(_np.max(_np.abs(f))) / 32768.0
            val = calc_perceptual_peak(peak_raw, rms)
            return val, val, True, True
        n_pairs = n_samples // 2
        if n_pairs < 1:
            return 0.0, 0.0, True, True
        stereo = arr[: n_pairs * 2].reshape(n_pairs, 2).astype(_np.float32)
        left_ch = stereo[:, 0]
        right_ch = stereo[:, 1]
        rms_l = math.sqrt(float(_np.dot(left_ch, left_ch)) / n_pairs) / 32768.0
        rms_r = math.sqrt(float(_np.dot(right_ch, right_ch)) / n_pairs) / 32768.0
        peak_l_raw = float(_np.max(_np.abs(left_ch))) / 32768.0
        peak_r_raw = float(_np.max(_np.abs(right_ch))) / 32768.0
        return calc_perceptual_peak(peak_l_raw, rms_l), calc_perceptual_peak(peak_r_raw, rms_r), True, True

    samples = array.array('h', window)
    n_samples = len(samples)
    if n_samples < 1:
        return 0.0, 0.0, True, False
    has_signal = any(samples)
    if not has_signal:
        return 0.0, 0.0, True, False

    # Mono 1-channel capture
    if channels == 1:
        sum_sq = 0
        peak_val = 0
        for s in samples:
            sum_sq += s * s
            a = abs(s)
            if a > peak_val:
                peak_val = a
        rms = math.sqrt(sum_sq / n_samples) / 32768.0
        peak_raw = peak_val / 32768.0
        val = calc_perceptual_peak(peak_raw, rms)
        return val, val, True, has_signal

    # Stereo 2-channel interleaved capture
    sum_sq_l = 0
    sum_sq_r = 0
    peak_val_l = 0
    peak_val_r = 0
    n_pairs = n_samples // 2
    if n_pairs < 1:
        return 0.0, 0.0, True, has_signal

    for i in range(0, n_samples - 1, 2):
        sl = samples[i]
        sr = samples[i+1]
        sum_sq_l += sl * sl
        sum_sq_r += sr * sr
        al = abs(sl)
        ar = abs(sr)
        if al > peak_val_l:
            peak_val_l = al
        if ar > peak_val_r:
            peak_val_r = ar

    rms_l = math.sqrt(sum_sq_l / n_pairs) / 32768.0
    rms_r = math.sqrt(sum_sq_r / n_pairs) / 32768.0
    peak_l_raw = peak_val_l / 32768.0
    peak_r_raw = peak_val_r / 32768.0

    val_l = calc_perceptual_peak(peak_l_raw, rms_l)
    val_r = calc_perceptual_peak(peak_r_raw, rms_r)
    return val_l, val_r, True, has_signal


def drain_and_calc_peaks(proc, channels: int = 2) -> tuple[float, float]:
    """Non-blocking high-speed drain of PCM audio and return perceptual peaks."""
    left, right, _, _ = drain_and_calc_peaks_with_activity(proc, channels=channels)
    return left, right
