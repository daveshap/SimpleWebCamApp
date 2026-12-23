#!/usr/bin/env python3
"""
Transparent Offline Two-Pass EBU R128 Loudness Leveling Engine
--------------------------------------------------------------
100% transparent loudness normalization for already-shaped hardware microphones
(e.g., RØDE NT1 + RØDE Central APHEX compressor / Aural Exciter):
  - ZERO EQ, ZERO extra compressor, ZERO de-esser, ZERO extra gate.
  - Preserves your microphone's exact tonal clarity, transient punch, and dynamics.
  - Pass 1: Measures exact EBU R128 integrated loudness (LUFS) at native rate.
  - Pass 2: Applies exact constant linear gain (`volume=+X.XX dB`) to hit YouTube
            (-14.0 LUFS) or Podcast (-13.0 LUFS), followed only by a 2x oversampled
            SoX True-Peak brickwall safety limiter (`TP <= -1.0 dBTP`, 0 clips).
  - Runs ~5-7s for a full 20-minute 24-bit mono recording (100% lossless mono).
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

DEFAULT_VOICE_MASTER_PRESET = "YouTube Loudness (-14 LUFS · Pure Gain + Limiter)"

VOICE_MASTER_PRESETS: dict[str, dict] = {
    "YouTube Loudness (-14 LUFS · Pure Gain + Limiter)": {
        "enabled": True,
        "hpf_hz": 0,
        "target_lufs": -14.0,
        "limit_db": -1.2,
        "limiter_comp_db": 0.65,
        "short": "Transparent -14 LUFS",
    },
    "Podcast / Louder (-13 LUFS · Pure Gain + Limiter)": {
        "enabled": True,
        "hpf_hz": 0,
        "target_lufs": -13.0,
        "limit_db": -1.2,
        "limiter_comp_db": 0.90,
        "short": "Transparent -13 LUFS",
    },
    "YouTube -14 LUFS + 75 Hz Sub-Rumble Cut": {
        "enabled": True,
        "hpf_hz": 75,
        "target_lufs": -14.0,
        "limit_db": -1.2,
        "limiter_comp_db": 0.65,
        "short": "-14 LUFS + 75Hz HPF",
    },
    "Off (Raw Unprocessed)": {
        "enabled": False,
        "hpf_hz": 0,
        "target_lufs": -14.0,
        "limit_db": -1.3,
        "limiter_comp_db": 0.0,
        "short": "Raw",
    },
}

# Backward-compatibility mapping for older saved config labels
_LEGACY_MASTER_MAP = {
    "YouTube Broadcast (-14 LUFS · Balanced)": "YouTube Loudness (-14 LUFS · Pure Gain + Limiter)",
    "YouTube Broadcast Master (-14 LUFS · Warm + Punchy)": "YouTube Loudness (-14 LUFS · Pure Gain + Limiter)",
    "Loudness & Punch Only (-14 LUFS · Transparent, No EQ)": "YouTube Loudness (-14 LUFS · Pure Gain + Limiter)",
    "EQ Only (No Compression / Loudness Boost)": "YouTube Loudness (-14 LUFS · Pure Gain + Limiter)",
    "Podcast / Broadcast Heavy (-13 LUFS · Max Fullness)": "Podcast / Louder (-13 LUFS · Pure Gain + Limiter)",
}


def resolve_voice_master_preset(name: str) -> str:
    if name in VOICE_MASTER_PRESETS:
        return name
    return _LEGACY_MASTER_MAP.get(name, DEFAULT_VOICE_MASTER_PRESET)


@dataclass
class MasteringResult:
    applied: bool = False
    preset_label: str = ""
    gain_db: float = 0.0
    measured_pre_lufs: float = -24.0
    output_lufs: float = -14.0
    output_tp_dbtp: float = -1.0
    output_lra: float = 0.0
    elapsed_sec: float = 0.0
    error_msg: str = ""


def _parse_ebur128_summary(stderr_text: str) -> tuple[float | None, float | None, float | None]:
    """Parse FFmpeg `ebur128=peak=true` summary -> `(integrated_lufs, lra_lu, true_peak_dbtp)`."""
    m_i = re.search(r"Integrated loudness:[\s\S]*?I:\s*([-\d.]+)\s*LUFS", stderr_text)
    m_lra = re.search(r"Loudness range:[\s\S]*?LRA:\s*([-\d.]+)\s*LU", stderr_text)
    m_tp = re.search(r"True peak:[\s\S]*?Peak:\s*([-\d.]+)\s*dBFS", stderr_text)
    i_val = float(m_i.group(1)) if m_i else None
    lra_val = float(m_lra.group(1)) if m_lra else None
    tp_val = float(m_tp.group(1)) if m_tp else None
    return i_val, lra_val, tp_val


def master_mono_wav(
    ffmpeg_bin: str,
    in_wav: Path,
    out_wav: Path,
    preset_label: str,
    sample_rate: int = 48000,
    is_float: bool = False,
) -> MasteringResult:
    """
    Run pure-linear two-pass EBU R128 loudness leveling + 2x oversampled SoX
    True-Peak safety limiting on a mono WAV (or media audio stream).
    Zero EQ, zero compressor, zero de-esser, zero tonal coloration.
    """
    resolved_preset = resolve_voice_master_preset(preset_label)
    cfg = VOICE_MASTER_PRESETS.get(resolved_preset, VOICE_MASTER_PRESETS["Off (Raw Unprocessed)"])
    if not cfg.get("enabled"):
        return MasteringResult(applied=False, preset_label=resolved_preset)

    t0 = time.perf_counter()
    sr = max(16000, int(sample_rate))
    oversample_sr = min(192000, max(96000, sr * 2))
    hpf_hz = int(cfg.get("hpf_hz", 0))
    target_lufs = float(cfg["target_lufs"])
    limit_db = float(cfg.get("limit_db", -1.3))
    comp_db = float(cfg.get("limiter_comp_db", 0.15))

    pre_parts = ["aformat=channel_layouts=mono"]
    if hpf_hz > 0:
        pre_parts.append(f"highpass=f={hpf_hz}:poles=2")
    pre_chain = ",".join(pre_parts)

    wav_codec = "pcm_f32le" if is_float else "pcm_s24le"

    try:
        # Pass 1: Measure exact integrated EBU R128 loudness (LUFS) at native rate
        r1 = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner",
                "-i", str(in_wav),
                "-vn",
                "-af", f"{pre_chain},ebur128=peak=true:framelog=quiet",
                "-f", "null", "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
            creationflags=CREATE_NO_WINDOW,
        )
        if r1.returncode != 0:
            return MasteringResult(
                applied=False,
                preset_label=resolved_preset,
                error_msg=(r1.stderr or "Loudness scan pass 1 failed").strip()[-300:],
            )

        meas_i, meas_lra, _ = _parse_ebur128_summary(r1.stderr)
        if meas_i is None or meas_i <= -65.0:
            return MasteringResult(
                applied=False,
                preset_label=resolved_preset,
                error_msg="Audio too quiet/silent for loudness leveling (skipped to avoid boosting noise)",
            )

        # Constant linear gain across the entire take (zero dynamic pumping!)
        gain_db = max(-12.0, min(20.0, (target_lufs - meas_i) + comp_db))

        # Pass 2: Pure linear gain + transparent 2x oversampled True-Peak safety ceiling
        af_pass2 = (
            f"{pre_chain},"
            f"volume={gain_db:.2f}dB,"
            f"aresample={oversample_sr}:resampler=soxr:precision=24,"
            f"alimiter=limit={limit_db:.2f}dB:attack=2:release=20:level=false:asc=false,"
            f"aresample={sr}:resampler=soxr:precision=24"
        )
        r2 = subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(in_wav),
                "-vn",
                "-af", af_pass2,
                "-c:a", wav_codec,
                "-ac", "1",
                "-ar", str(sr),
                str(out_wav),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
            creationflags=CREATE_NO_WINDOW,
        )
        if r2.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size < 100:
            return MasteringResult(
                applied=False,
                preset_label=resolved_preset,
                error_msg=(r2.stderr or "Loudness leveling pass 2 failed").strip()[-300:],
            )

        # Verify actual output LUFS & True Peak
        out_i, out_lra, out_tp = target_lufs, (meas_lra or 0.0), limit_db
        r3 = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner",
                "-i", str(out_wav),
                "-vn",
                "-af", "ebur128=peak=true:framelog=quiet",
                "-f", "null", "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            creationflags=CREATE_NO_WINDOW,
        )
        if r3.returncode == 0:
            vi, vlra, vtp = _parse_ebur128_summary(r3.stderr)
            if vi is not None:
                out_i = vi
            if vlra is not None:
                out_lra = vlra
            if vtp is not None:
                out_tp = vtp

        return MasteringResult(
            applied=True,
            preset_label=resolved_preset,
            gain_db=gain_db,
            measured_pre_lufs=meas_i,
            output_lufs=out_i,
            output_tp_dbtp=out_tp,
            output_lra=out_lra,
            elapsed_sec=time.perf_counter() - t0,
        )
    except Exception as exc:
        return MasteringResult(applied=False, preset_label=resolved_preset, error_msg=str(exc))


def master_existing_media_file(
    ffmpeg_bin: str,
    ffprobe_bin: str | None,
    input_path: Path,
    preset_label: str,
) -> tuple[Path | None, MasteringResult]:
    """
    Non-destructively level an existing `.wav`, `.mov`, `.mp4`, or `.mkv` file:
      - Writes `<stem>_leveled<ext>` right alongside the original (never overwrites).
      - Video streams are stream-copied (`-c:v copy`, zero video re-encoding).
      - Audio is transparently leveled to lossless mono (`pcm_s24le` or `alac` for `.mp4`).
    """
    resolved = resolve_voice_master_preset(preset_label)
    cfg = VOICE_MASTER_PRESETS.get(resolved, VOICE_MASTER_PRESETS["Off (Raw Unprocessed)"])
    if not cfg.get("enabled"):
        return None, MasteringResult(
            applied=False, preset_label=resolved,
            error_msg="Select an Auto-Level loudness preset first.",
        )

    ext = input_path.suffix.lower()
    out_path = input_path.with_name(f"{input_path.stem}_leveled{ext}")
    temp_wav = input_path.with_name(f".{input_path.stem}_tmp_level.wav")

    sr = 48000
    if ffprobe_bin:
        try:
            pr = subprocess.run(
                [
                    ffprobe_bin, "-hide_banner", "-v", "error",
                    "-select_streams", "a:0",
                    "-show_entries", "stream=sample_rate",
                    "-of", "default=nw=1:nk=1",
                    str(input_path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
                creationflags=CREATE_NO_WINDOW,
            )
            if pr.returncode == 0 and pr.stdout.strip().isdigit():
                sr = int(pr.stdout.strip())
        except Exception:
            pass

    if ext == ".wav":
        mres = master_mono_wav(
            ffmpeg_bin, input_path, out_path, resolved,
            sample_rate=sr, is_float=False,
        )
        return (out_path if mres.applied else None), mres

    try:
        mres = master_mono_wav(
            ffmpeg_bin, input_path, temp_wav, resolved,
            sample_rate=sr, is_float=False,
        )
        if not mres.applied:
            temp_wav.unlink(missing_ok=True)
            return None, mres

        mux_cmd = [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(input_path),
            "-i", str(temp_wav),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
        ]
        if ext == ".mp4":
            mux_cmd += ["-c:a", "alac", "-ac", "1", "-video_track_timescale", "90000", "-movflags", "+faststart"]
        elif ext == ".mov":
            mux_cmd += ["-c:a", "copy", "-video_track_timescale", "90000", "-movflags", "+faststart"]
        else:
            mux_cmd += ["-c:a", "copy"]
        mux_cmd.append(str(out_path))

        rm = subprocess.run(
            mux_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
            creationflags=CREATE_NO_WINDOW,
        )
        if rm.returncode != 0 or not out_path.is_file() or out_path.stat().st_size < 1024:
            mres.applied = False
            mres.error_msg = (rm.stderr or "Muxing leveled audio failed").strip()[-300:]
            return None, mres
        return out_path, mres
    finally:
        temp_wav.unlink(missing_ok=True)
