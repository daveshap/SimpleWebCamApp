#!/usr/bin/env python3
"""
Simple 4K Studio Recorder v4 (Zero-Lag Win32 GDI Viewfinder + Lossless Mono WASAPI + GPU)
-----------------------------------------------------------------------------------------
Fixes & upgrades:
  1. Studio Lossless Single-Channel Mono Audio (Native Win32 WASAPI RAW):
     Captures directly from Windows Core Audio WASAPI in RAW mode
     (`AUDCLNT_STREAMOPTIONS_RAW`, bypassing Windows APO enhancements/AGC) under
     MMCSS "Pro Audio" priority — delivering bit-exact 24-bit ADC precision
     (or 32-bit IEEE float) at the microphone's native sample rate (e.g. 48 kHz)
     with ZERO 16-bit DirectShow truncation, ZERO 44.1kHz double resampling,
     and ZERO lossy stereo AAC compression.
  2. Lossless Mono Containers + Synced Master .WAV + Sub-ms QPC/UTC A/V Sync:
     Defaults to QuickTime `.mov` (+faststart) with uncompressed 24-bit Mono PCM
     (`pcm_s24le`) plus an optional sample-aligned studio master `.wav` sidecar,
     with hardware QPC crystal-drift tracking so audio stays 100% bit-exact.
  3. Live Studio dBFS Audio Meter (Peak + RMS + Peak Hold + Clip Latch + Mute Alert).
  4. Native Win32 GDI Zero-Copy Triple-Buffered Viewfinder (30 / 60 FPS) &
     low-latency MJPEG/NV12 capture (`-threads 2` / `-threads 1`).
"""

from __future__ import annotations

import ctypes
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

if sys.platform == "win32":
    from ctypes import wintypes

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

try:
    from wasapi_audio import (
        AudioMeterSnapshot,
        WasapiAudioEngine,
        WasapiTakeResult,
        align_mono_wav_bit_exact,
        list_wasapi_capture_devices,
    )
    HAS_WASAPI = (sys.platform == "win32")
except Exception:
    HAS_WASAPI = False
    WasapiAudioEngine = None  # type: ignore[assignment,misc]
    WasapiTakeResult = None  # type: ignore[assignment,misc]
    AudioMeterSnapshot = None  # type: ignore[assignment,misc]

try:
    from uvc_camera import (
        UsbSpeedInfo,
        UvcPropertyState,
        get_camera_focus,
        probe_usb_speed_from_alt_name,
        set_camera_focus,
    )
    HAS_UVC = (sys.platform == "win32")
except Exception:
    HAS_UVC = False
    UsbSpeedInfo = None  # type: ignore[assignment,misc]
    UvcPropertyState = None  # type: ignore[assignment,misc]

try:
    from audio_mastering import (
        DEFAULT_VOICE_MASTER_PRESET,
        VOICE_MASTER_PRESETS,
        MasteringResult,
        master_existing_media_file,
        master_mono_wav,
        resolve_voice_master_preset,
    )
    HAS_MASTERING = True
except Exception:
    HAS_MASTERING = False
    DEFAULT_VOICE_MASTER_PRESET = "Off (Raw Unprocessed)"
    VOICE_MASTER_PRESETS = {"Off (Raw Unprocessed)": {"enabled": False, "short": "Raw"}}
    MasteringResult = None  # type: ignore[assignment,misc]
    resolve_voice_master_preset = lambda s: "Off (Raw Unprocessed)"  # type: ignore[assignment]

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

# Exact 16:9 (864 = 16*54, 486 = 9*54) & 32-pixel aligned width for SIMD/GDI
PREVIEW_W = 864
PREVIEW_H = 486
# Downsampled recording viewfinder (exact 16:9, exact integer divisor of 4K/1440p/1080p/720p,
# 64-byte SIMD aligned -> ~45% less CPU swscale + pipe transfer while recording 4K!)
REC_PREVIEW_W = 640
REC_PREVIEW_H = 360
BYTES_PER_PIXEL = 4  # 32-bit BGR0 matches Windows DWM desktop surfaces 1:1
FRAME_BYTES = PREVIEW_W * PREVIEW_H * BYTES_PER_PIXEL

CONFIG_PATH = Path.home() / ".simple_4k_recorder_v4.json"
DEFAULT_OUTPUT_DIR = Path.home() / "Videos" / "Simple4KCaptures"

QUALITY_PRESETS = {
    "YouTube 4K Master (~45-65 Mbps, CQ 18)": {
        "cq": "18",
        "bitrate": "45M",
        "maxrate": "65M",
        "bufsize": "90M",
    },
    "Studio Archive / Max Sharpness (~85-120 Mbps, CQ 14)": {
        "cq": "14",
        "bitrate": "85M",
        "maxrate": "120M",
        "bufsize": "160M",
    },
    "Compact 4K (~25-35 Mbps, CQ 22)": {
        "cq": "22",
        "bitrate": "25M",
        "maxrate": "35M",
        "bufsize": "50M",
    },
}

DEFAULT_AUDIO_FORMAT = "MOV · 24-bit PCM Mono (Studio Master — Recommended)"

AUDIO_FORMAT_PRESETS: dict[str, dict] = {
    "MOV · 24-bit PCM Mono (Studio Master — Recommended)": {
        "ext": ".mov",
        "codec": "pcm_s24le",
        "bit_depth": 24,
        "is_float": False,
        "faststart": True,
        "dshow_codec": "pcm_s24le",
        "short": "24-bit PCM Mono",
    },
    "MOV · 32-bit Float PCM Mono (Max Headroom)": {
        "ext": ".mov",
        "codec": "pcm_f32le",
        "bit_depth": 32,
        "is_float": True,
        "faststart": True,
        "dshow_codec": "pcm_f32le",
        "short": "32-bit Float Mono",
    },
    "MKV · 24-bit FLAC Mono (Lossless Compressed)": {
        "ext": ".mkv",
        "codec": "flac",
        "bit_depth": 24,
        "is_float": False,
        "faststart": False,
        "dshow_codec": "flac",
        "short": "24-bit FLAC Mono",
    },
    "MKV · 24-bit PCM Mono (Uncompressed)": {
        "ext": ".mkv",
        "codec": "pcm_s24le",
        "bit_depth": 24,
        "is_float": False,
        "faststart": False,
        "dshow_codec": "pcm_s24le",
        "short": "24-bit PCM Mono",
    },
    "MP4 · 24-bit ALAC Mono (Apple Lossless)": {
        "ext": ".mp4",
        "codec": "alac",
        "bit_depth": 24,
        "is_float": False,
        "faststart": True,
        "dshow_codec": "alac",
        "short": "24-bit ALAC Mono",
    },
}

DEFAULT_MONO_SOURCE = "Auto (Native Mono / L+R Sum)"

MONO_SOURCE_OPTIONS: dict[str, str] = {
    "Auto (Native Mono / L+R Sum)": "auto",
    "Channel 1 (Left Only)": "ch1",
    "Channel 2 (Right Only)": "ch2",
}


# ----------------------------------------------------------------------
# Zero-Copy Triple-Buffered Win32 GDI Video Presenter
# ----------------------------------------------------------------------
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 1),
    ]


class Win32GdiVideoRenderer:
    """
    Lock-free-style triple-buffered video renderer:
      - Pipe reader fills `bufs[write_idx]` directly via C `FileIO.readinto()`
        (zero allocations, zero copies, never blocks FFmpeg `pipe:1`).
      - Dedicated GDI presenter thread blits `bufs[front_idx]` directly onto
        the preview Frame's Win32 HWND via `StretchDIBits` (<0.5 ms/frame).
    """

    DIB_RGB_COLORS = 0
    SRCCOPY = 0x00CC0020
    BLACKNESS = 0x00000042
    COLORONCOLOR = 3

    def __init__(self, width: int, height: int) -> None:
        self.max_width = width
        self.max_height = height
        self.width = width
        self.height = height
        self.max_frame_bytes = width * height * 4
        self.frame_bytes = self.max_frame_bytes

        FrameBufType = ctypes.c_uint8 * self.max_frame_bytes
        self._bufs = [FrameBufType(), FrameBufType(), FrameBufType()]
        self._mvs = [memoryview(b).cast("B") for b in self._bufs]
        self._ptrs = [ctypes.addressof(b) for b in self._bufs]

        self._swap_lock = threading.Lock()
        self._write_idx = 0
        self._ready_idx = 1
        self._front_idx = 2
        self._has_new_frame = False
        self._has_valid_front = False

        self._frame_event = threading.Event()
        self._gdi_lock = threading.Lock()
        self._active = False
        self._hwnd: int = 0
        self._shutdown = False

        self.measured_fps: float = 0.0
        self._fps_frames = 0
        self._fps_ts = time.perf_counter()

        # Setup Win32 GDI signatures (64-bit pointer safe)
        self._use_win32 = (sys.platform == "win32")
        if self._use_win32:
            self._bmi = BITMAPINFO()
            self._bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            self._bmi.bmiHeader.biWidth = width
            self._bmi.bmiHeader.biHeight = -height  # Negative = top-down scanlines
            self._bmi.bmiHeader.biPlanes = 1
            self._bmi.bmiHeader.biBitCount = 32
            self._bmi.bmiHeader.biCompression = 0  # BI_RGB
            self._bmi.bmiHeader.biSizeImage = self.frame_bytes
            self._bmi_ptr = ctypes.byref(self._bmi)

            self._user32 = ctypes.windll.user32
            self._gdi32 = ctypes.windll.gdi32

            self._user32.GetDC.argtypes = [wintypes.HWND]
            self._user32.GetDC.restype = wintypes.HDC
            self._user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
            self._user32.ReleaseDC.restype = ctypes.c_int
            self._user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            self._user32.GetClientRect.restype = wintypes.BOOL

            self._gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
            self._gdi32.SetStretchBltMode.restype = ctypes.c_int
            self._gdi32.PatBlt.argtypes = [
                wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.DWORD
            ]
            self._gdi32.PatBlt.restype = wintypes.BOOL
            self._gdi32.StretchDIBits.argtypes = [
                wintypes.HDC,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_void_p, ctypes.c_void_p,
                wintypes.UINT, wintypes.DWORD,
            ]
            self._gdi32.StretchDIBits.restype = ctypes.c_int

            self._presenter_thread = threading.Thread(target=self._present_loop, daemon=True)
            self._presenter_thread.start()

    @property
    def is_win32_active(self) -> bool:
        return self._use_win32

    def start_session(self, hwnd: int, width: int | None = None, height: int | None = None) -> None:
        w = self.max_width if width is None else min(self.max_width, int(width))
        h = self.max_height if height is None else min(self.max_height, int(height))
        fbytes = w * h * 4
        with self._swap_lock:
            self._has_new_frame = False
            self._has_valid_front = False
            self._frame_event.clear()
        with self._gdi_lock:
            self.width = w
            self.height = h
            self.frame_bytes = fbytes
            if self._use_win32:
                self._bmi.bmiHeader.biWidth = w
                self._bmi.bmiHeader.biHeight = -h
                self._bmi.bmiHeader.biSizeImage = fbytes
            self._hwnd = hwnd
            self._active = True
            self.measured_fps = 0.0
            self._fps_frames = 0
            self._fps_ts = time.perf_counter()

    def stop_session(self) -> None:
        with self._gdi_lock:
            self._active = False
            self.measured_fps = 0.0
        with self._swap_lock:
            self._has_new_frame = False
            self._has_valid_front = False
            self._frame_event.clear()

    def shutdown(self) -> None:
        self._shutdown = True
        self.stop_session()
        self._frame_event.set()

    def get_write_memoryview(self) -> memoryview:
        return self._mvs[self._write_idx][:self.frame_bytes]

    def publish_written_frame(self) -> None:
        """Atomically swap write buffer into ready slot and wake presenter."""
        with self._swap_lock:
            self._write_idx, self._ready_idx = self._ready_idx, self._write_idx
            self._has_new_frame = True
            self._frame_event.set()

    def get_latest_bytes_fallback(self) -> tuple[bytes, int, int] | None:
        """Non-Win32 fallback frame accessor."""
        with self._swap_lock:
            if not self._has_new_frame:
                return None
            self._front_idx, self._ready_idx = self._ready_idx, self._front_idx
            self._has_new_frame = False
            self._has_valid_front = True
            idx = self._front_idx
        return bytes(self._mvs[idx][:self.frame_bytes]), self.width, self.height

    def repaint_on_expose(self) -> None:
        """Immediately redraw last presented frame if Windows sends WM_PAINT."""
        if not self._use_win32:
            return
        with self._swap_lock:
            if not self._has_valid_front:
                return
            idx = self._front_idx
        self._blit_index(idx, count_fps=False)

    def _present_loop(self) -> None:
        while not self._shutdown:
            self._frame_event.wait(timeout=0.1)
            if self._shutdown:
                break
            with self._swap_lock:
                if not self._has_new_frame:
                    self._frame_event.clear()
                    continue
                self._front_idx, self._ready_idx = self._ready_idx, self._front_idx
                self._has_new_frame = False
                self._has_valid_front = True
                self._frame_event.clear()
                front_idx = self._front_idx

            self._blit_index(front_idx, count_fps=True)

    def _blit_index(self, buf_idx: int, count_fps: bool) -> None:
        with self._gdi_lock:
            if not self._active or not self._hwnd:
                return
            hwnd = self._hwnd
            rect = wintypes.RECT()
            if not self._user32.GetClientRect(hwnd, ctypes.byref(rect)):
                return
            cw = rect.right - rect.left
            ch = rect.bottom - rect.top
            if cw <= 4 or ch <= 4:
                return

            # Preserve exact 16:9 aspect ratio with clean letterbox/pillarbox
            if cw * self.height >= ch * self.width:
                draw_h = ch
                draw_w = (ch * self.width) // self.height
            else:
                draw_w = cw
                draw_h = (cw * self.height) // self.width
            x_off = (cw - draw_w) // 2
            y_off = (ch - draw_h) // 2

            hdc = self._user32.GetDC(hwnd)
            if not hdc:
                return
            try:
                if x_off > 0:
                    self._gdi32.PatBlt(hdc, 0, 0, x_off, ch, self.BLACKNESS)
                    self._gdi32.PatBlt(hdc, x_off + draw_w, 0, cw - (x_off + draw_w), ch, self.BLACKNESS)
                if y_off > 0:
                    self._gdi32.PatBlt(hdc, 0, 0, cw, y_off, self.BLACKNESS)
                    self._gdi32.PatBlt(hdc, 0, y_off + draw_h, cw, ch - (y_off + draw_h), self.BLACKNESS)

                if draw_w != self.width or draw_h != self.height:
                    self._gdi32.SetStretchBltMode(hdc, self.COLORONCOLOR)

                self._gdi32.StretchDIBits(
                    hdc,
                    x_off, y_off, draw_w, draw_h,
                    0, 0, self.width, self.height,
                    self._ptrs[buf_idx],
                    self._bmi_ptr,
                    self.DIB_RGB_COLORS,
                    self.SRCCOPY,
                )
            finally:
                self._user32.ReleaseDC(hwnd, hdc)

            if count_fps:
                self._fps_frames += 1
                now = time.perf_counter()
                dt = now - self._fps_ts
                if dt >= 0.5:
                    self.measured_fps = self._fps_frames / dt
                    self._fps_frames = 0
                    self._fps_ts = now


@dataclass(frozen=True)
class CameraMode:
    label: str
    fmt_kind: str        # "pixel_format" | "vcodec"
    fmt_val: str         # e.g. "nv12", "yuyv422", "mjpeg"
    resolution: str      # e.g. "3840x2160"
    width: int
    height: int
    nominal_fps: int     # e.g. 30, 24, 60
    raw_fps_str: str     # exact string from DirectShow if needed, e.g. "30" or "29.97003"
    pin_name: str = ""


FALLBACK_KIYO_MODES: list[CameraMode] = [
    CameraMode(
        label="[4K 30] 3840x2160 @ 30 fps — MJPEG (Max 4K Frame Rate)",
        fmt_kind="vcodec", fmt_val="mjpeg",
        resolution="3840x2160", width=3840, height=2160,
        nominal_fps=30, raw_fps_str="30",
    ),
    CameraMode(
        label="[4K 24] 3840x2160 @ 24 fps — NV12 Uncompressed (Purest 4K Sharpness)",
        fmt_kind="pixel_format", fmt_val="nv12",
        resolution="3840x2160", width=3840, height=2160,
        nominal_fps=24, raw_fps_str="24",
    ),
    CameraMode(
        label="[1440p 30] 2560x1440 @ 30 fps — NV12 Uncompressed",
        fmt_kind="pixel_format", fmt_val="nv12",
        resolution="2560x1440", width=2560, height=1440,
        nominal_fps=30, raw_fps_str="30",
    ),
    CameraMode(
        label="[1440p 30] 2560x1440 @ 30 fps — MJPEG",
        fmt_kind="vcodec", fmt_val="mjpeg",
        resolution="2560x1440", width=2560, height=1440,
        nominal_fps=30, raw_fps_str="30",
    ),
    CameraMode(
        label="[1080p 60] 1920x1080 @ 60 fps — NV12 Uncompressed (Needs 1/60s+ Shutter & HDR Off)",
        fmt_kind="pixel_format", fmt_val="nv12",
        resolution="1920x1080", width=1920, height=1080,
        nominal_fps=60, raw_fps_str="60",
    ),
    CameraMode(
        label="[1080p 60] 1920x1080 @ 60 fps — YUYV422 Uncompressed (Needs 1/60s+ Shutter & HDR Off)",
        fmt_kind="pixel_format", fmt_val="yuyv422",
        resolution="1920x1080", width=1920, height=1080,
        nominal_fps=60, raw_fps_str="60",
    ),
    CameraMode(
        label="[1080p 30] 1920x1080 @ 30 fps — NV12 Uncompressed",
        fmt_kind="pixel_format", fmt_val="nv12",
        resolution="1920x1080", width=1920, height=1080,
        nominal_fps=30, raw_fps_str="30",
    ),
]


def find_ffmpeg(custom_path: str = "") -> str | None:
    """Locate ffmpeg.exe across PATH and common Windows package manager folders."""
    if custom_path and Path(custom_path).is_file():
        return custom_path

    found = shutil.which("ffmpeg")
    if found:
        return found

    candidates: list[str] = []
    local_app = os.environ.get("LOCALAPPDATA", "")
    user_prof = os.environ.get("USERPROFILE", "")
    if local_app:
        candidates.extend(
            glob.glob(
                os.path.join(local_app, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "**", "ffmpeg.exe"),
                recursive=True,
            )
        )
    if user_prof:
        candidates.append(os.path.join(user_prof, "scoop", "shims", "ffmpeg.exe"))
    candidates.extend([
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
    ])
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def find_ffprobe(ffmpeg_bin: str | None) -> str | None:
    """Locate ffprobe.exe alongside ffmpeg.exe or on PATH."""
    if ffmpeg_bin:
        p = Path(ffmpeg_bin)
        for name in ("ffprobe.exe", "ffprobe.EXE", "ffprobe"):
            cand = p.with_name(name)
            if cand.is_file():
                return str(cand)
    return shutil.which("ffprobe")


def probe_video_timing(ffprobe_bin: str | None, video_path: Path) -> tuple[float, float]:
    """Return `(duration_sec, start_time_sec)` for video stream 0 using ffprobe."""
    if not ffprobe_bin or not video_path.is_file():
        return 0.0, 0.0
    try:
        res = subprocess.run(
            [
                ffprobe_bin,
                "-hide_banner",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=duration,start_time:format=duration,start_time",
                "-of", "json",
                str(video_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            return 0.0, 0.0
        info = json.loads(res.stdout)
        streams = info.get("streams") or []
        fmt = info.get("format") or {}
        dur = 0.0
        start_t = 0.0
        if streams:
            s0 = streams[0]
            if s0.get("duration") not in (None, "N/A"):
                dur = float(s0["duration"])
            if s0.get("start_time") not in (None, "N/A"):
                start_t = float(s0["start_time"])
        if dur <= 0.0 and fmt.get("duration") not in (None, "N/A"):
            dur = float(fmt["duration"])
        return dur, start_t
    except Exception:
        return 0.0, 0.0


def parse_dshow_devices_with_alt(stderr_text: str) -> tuple[list[str], list[str], dict[str, str]]:
    """Parse DirectShow friendly names and ASCII @device Alternative names."""
    videos: list[str] = []
    audios: list[str] = []
    alt_map: dict[str, str] = {}
    current_section: str | None = None
    last_dev_name: str | None = None

    for line in stderr_text.splitlines():
        if "Alternative name" in line:
            m_alt = re.search(r'Alternative name\s+"([^"]+)"', line)
            if m_alt and last_dev_name and last_dev_name not in alt_map:
                alt_map[last_dev_name] = m_alt.group(1).strip()
            continue

        low = line.lower()
        if "directshow video devices" in low:
            current_section = "video"
            last_dev_name = None
            continue
        if "directshow audio devices" in low:
            current_section = "audio"
            last_dev_name = None
            continue

        m_typed = re.search(r'"([^"]+)"\s*\(([^)]+)\)', line)
        if m_typed:
            dev_name = m_typed.group(1).strip()
            dev_type = m_typed.group(2).lower()
            if "video" in dev_type:
                if dev_name not in videos:
                    videos.append(dev_name)
                last_dev_name = dev_name
            elif "audio" in dev_type:
                if dev_name not in audios:
                    audios.append(dev_name)
                last_dev_name = dev_name
            continue

        if current_section in ("video", "audio"):
            m_plain = re.search(r'"([^"]+)"', line)
            if m_plain:
                dev_name = m_plain.group(1).strip()
                if current_section == "video" and dev_name not in videos:
                    videos.append(dev_name)
                elif current_section == "audio" and dev_name not in audios:
                    audios.append(dev_name)
                last_dev_name = dev_name

    return videos, audios, alt_map


def _res_tier_tag(width: int, height: int, fps: int) -> str:
    if width >= 3840:
        return f"[4K {fps}]"
    if height == 1440:
        return f"[1440p {fps}]"
    if height == 1080:
        return f"[1080p {fps}]"
    if height == 720:
        return f"[720p {fps}]"
    return f"[{width}x{height} {fps}]"


def _format_badge(fmt_kind: str, fmt_val: str, width: int, fps: int) -> str:
    fv = fmt_val.upper()
    if fmt_kind == "pixel_format":
        if width >= 3840:
            return f"{fv} Uncompressed (Purest 4K Sharpness)"
        if fps >= 60:
            return f"{fv} Uncompressed (Needs 1/60s+ Shutter & HDR Off)"
        return f"{fv} Uncompressed"
    if fmt_val.lower() == "mjpeg":
        if width >= 3840 and fps >= 30:
            return "MJPEG (Max 4K Frame Rate)"
        if fps >= 60:
            return "MJPEG (Needs 1/60s+ Shutter & HDR Off)"
        return "MJPEG"
    return f"{fv} Camera Stream"


def _format_priority(fmt_kind: str, fmt_val: str) -> int:
    fv = fmt_val.lower()
    if fmt_kind == "pixel_format":
        if fv == "nv12":
            return 50
        if fv in ("yuyv422", "uyvy422"):
            return 45
        if fv in ("bgr24", "rgb24", "bgr0"):
            return 40
        return 35
    if fv == "mjpeg":
        return 30
    if fv in ("h264", "hevc"):
        return 5
    return 1


def parse_dshow_camera_modes(stderr_text: str) -> list[CameraMode]:
    """Parse `ffmpeg -list_options true -f dshow -i video=...` into ranked CameraMode entries."""
    line_re = re.compile(
        r"(pixel_format|vcodec)=(\S+)\s+min\s+s=(\d+)x(\d+)\s+fps=([\d.]+|inf)\s+max\s+s=(\d+)x(\d+)\s+fps=([\d.]+|inf)",
        re.IGNORECASE,
    )
    pin_re = re.compile(r'Pin\s+"([^"]+)"', re.IGNORECASE)

    raw_caps: list[tuple[str, str, str, int, int, float, float, str]] = []
    current_pin = ""

    for line in stderr_text.splitlines():
        mp = pin_re.search(line)
        if mp:
            current_pin = mp.group(1).strip()
            continue
        m = line_re.search(line)
        if not m:
            continue
        fmt_kind = m.group(1).lower()
        fmt_val = m.group(2).lower()
        w = int(m.group(6))
        h = int(m.group(7))
        min_fps_s, max_fps_s = m.group(5).lower(), m.group(8).lower()
        min_fps = 120.0 if min_fps_s == "inf" else float(min_fps_s)
        max_fps = 120.0 if max_fps_s == "inf" else float(max_fps_s)
        raw_fps_str = "60" if max_fps_s == "inf" else m.group(8)
        raw_caps.append((current_pin, fmt_kind, fmt_val, w, h, min_fps, max_fps, raw_fps_str))

    if not raw_caps:
        return []

    non_still = [c for c in raw_caps if "still" not in c[0].lower()]
    if non_still:
        raw_caps = non_still

    hd_caps = [c for c in raw_caps if c[3] >= 1280 and c[4] >= 720]
    if hd_caps:
        raw_caps = hd_caps

    clean_caps = [c for c in raw_caps if c[2] not in ("h264", "hevc")]
    if clean_caps:
        raw_caps = clean_caps

    has_raw_fps: set[tuple[int, int, int]] = set()
    for _, fk, _, w, h, mn, mx, _ in raw_caps:
        if fk == "pixel_format":
            for target in (60, 30, 24):
                if mn - 0.15 <= target <= mx + 0.15:
                    has_raw_fps.add((w, h, target))

    best_by_key: dict[tuple[str, str, int, int, int], CameraMode] = {}
    standard_rates = (60, 30, 24)

    for pin_name, fk, fv, w, h, mn, mx, raw_max_s in raw_caps:
        matched_rates: list[tuple[int, str]] = []
        for target in standard_rates:
            if mn - 0.15 <= target <= mx + 0.15:
                raw_s = raw_max_s if abs(mx - target) <= 0.15 else str(target)
                matched_rates.append((target, raw_s))

        if not matched_rates:
            nom = max(1, int(round(mx)))
            matched_rates.append((nom, raw_max_s))

        for nom_fps, raw_s in matched_rates:
            if fk == "vcodec" and fv == "mjpeg" and nom_fps == 24 and mx >= 29.8 and (w, h, 24) in has_raw_fps:
                continue
            key = (fk, fv, w, h, nom_fps)
            if key not in best_by_key:
                res = f"{w}x{h}"
                tag = _res_tier_tag(w, h, nom_fps)
                badge = _format_badge(fk, fv, w, nom_fps)
                label = f"{tag} {res} @ {nom_fps} fps — {badge}"
                best_by_key[key] = CameraMode(
                    label=label,
                    fmt_kind=fk,
                    fmt_val=fv,
                    resolution=res,
                    width=w,
                    height=h,
                    nominal_fps=nom_fps,
                    raw_fps_str=raw_s,
                    pin_name=pin_name,
                )

    modes = list(best_by_key.values())
    modes.sort(
        key=lambda m: (
            m.width * m.height,
            m.nominal_fps,
            _format_priority(m.fmt_kind, m.fmt_val),
        ),
        reverse=True,
    )
    return modes


def probe_working_encoders(ffmpeg_bin: str) -> dict[str, str]:
    """Fast GPU encoder probe — short-circuits vendor fallbacks once primary GPU succeeds."""
    candidates = [
        ("NVIDIA NVENC H.264 (GPU - YouTube Native)", "h264_nvenc"),
        ("NVIDIA NVENC HEVC / H.265 (GPU - High Efficiency)", "hevc_nvenc"),
        ("NVIDIA NVENC H.264 (GPU - Legacy Preset)", "h264_nvenc_legacy"),
        ("AMD AMF H.264 (GPU)", "h264_amf"),
        ("Intel QuickSync H.264 (GPU)", "h264_qsv"),
    ]
    available: dict[str, str] = {}
    has_nvenc = False

    for label, codec_key in candidates:
        if codec_key == "h264_nvenc_legacy" and has_nvenc:
            continue
        if has_nvenc and codec_key in ("h264_amf", "h264_qsv"):
            continue

        test_args = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.05:r=30",
        ]
        if codec_key == "h264_nvenc":
            test_args += ["-c:v", "h264_nvenc", "-preset", "p5", "-pix_fmt", "yuv420p"]
        elif codec_key == "h264_nvenc_legacy":
            test_args += ["-c:v", "h264_nvenc", "-preset", "slow", "-pix_fmt", "yuv420p"]
        elif codec_key == "hevc_nvenc":
            test_args += ["-c:v", "hevc_nvenc", "-preset", "p5", "-pix_fmt", "yuv420p"]
        elif codec_key == "h264_amf":
            test_args += ["-c:v", "h264_amf", "-pix_fmt", "yuv420p"]
        elif codec_key == "h264_qsv":
            test_args += ["-c:v", "h264_qsv", "-pix_fmt", "nv12"]

        test_args += ["-frames:v", "1", "-f", "null", "-"]
        try:
            res = subprocess.run(
                test_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=2.5,
                creationflags=CREATE_NO_WINDOW,
            )
            if res.returncode == 0:
                available[label] = codec_key
                if "nvenc" in codec_key:
                    has_nvenc = True
        except Exception:
            continue

    available["CPU x264 (Software Fallback)"] = "libx264"
    return available


def build_video_encoder_flags(
    codec_key: str,
    preset_cfg: dict[str, str],
    fps: int,
    input_pix_fmt: str = "",
) -> list[str]:
    gop = max(12, fps // 2)
    cq = preset_cfg["cq"]
    bv = preset_cfg["bitrate"]
    maxr = preset_cfg["maxrate"]
    buf = preset_cfg["bufsize"]
    # Keep NV12 native into NVENC to avoid 300 MB/s CPU planar conversion on 4K NV12
    nvenc_pix_fmt = "nv12" if input_pix_fmt.lower() == "nv12" else "yuv420p"

    rec709_flags = [
        "-color_range", "tv",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
    ]

    if codec_key == "h264_nvenc":
        return [
            "-c:v", "h264_nvenc",
            "-preset", "p5",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", cq,
            "-b:v", bv,
            "-maxrate", maxr,
            "-bufsize", buf,
            "-profile:v", "high",
            "-bf", "0",
            "-delay", "0",
            "-g", str(gop),
            "-pix_fmt", nvenc_pix_fmt,
            *rec709_flags,
        ]
    if codec_key == "h264_nvenc_legacy":
        return [
            "-c:v", "h264_nvenc",
            "-preset", "slow",
            "-rc", "vbr",
            "-cq", cq,
            "-b:v", bv,
            "-maxrate", maxr,
            "-bufsize", buf,
            "-profile:v", "high",
            "-bf", "0",
            "-g", str(gop),
            "-pix_fmt", nvenc_pix_fmt,
            *rec709_flags,
        ]
    if codec_key == "hevc_nvenc":
        return [
            "-c:v", "hevc_nvenc",
            "-preset", "p5",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", cq,
            "-b:v", bv,
            "-maxrate", maxr,
            "-bufsize", buf,
            "-bf", "0",
            "-delay", "0",
            "-g", str(gop),
            "-pix_fmt", nvenc_pix_fmt,
            *rec709_flags,
        ]
    if codec_key == "h264_amf":
        return [
            "-c:v", "h264_amf",
            "-quality", "quality",
            "-rc", "vbr_peak",
            "-b:v", bv,
            "-maxrate", maxr,
            "-bufsize", buf,
            "-profile:v", "high",
            "-g", str(gop),
            "-pix_fmt", "yuv420p",
            *rec709_flags,
        ]
    if codec_key == "h264_qsv":
        return [
            "-c:v", "h264_qsv",
            "-global_quality", cq,
            "-b:v", bv,
            "-maxrate", maxr,
            "-g", str(gop),
            "-pix_fmt", "nv12",
            *rec709_flags,
        ]
    return [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", cq,
        "-maxrate", maxr,
        "-bufsize", buf,
        "-profile:v", "high",
        "-bf", "2",
        "-g", str(gop),
        "-pix_fmt", "yuv420p",
        *rec709_flags,
    ]


def build_preview_video_filter(cam_mode: CameraMode, focus_zoom: bool) -> str:
    """
    Build viewfinder filter:
      - Normal: fast bilinear full-frame downscale to PREVIEW_W x PREVIEW_H BGR0.
      - 1:1 Focus Zoom: native 1:1 sensor pixel crop centered horizontally and on
        the upper-center eye line (38% from top) with ZERO downscaling softness.
    """
    if not focus_zoom:
        return f"scale={PREVIEW_W}:{PREVIEW_H}:flags=fast_bilinear,format=bgr0"
    cw = min(PREVIEW_W, cam_mode.width)
    ch = min(PREVIEW_H, cam_mode.height)
    cx = max(0, (cam_mode.width - cw) // 2)
    cy = max(0, min(cam_mode.height - ch, int(round(cam_mode.height * 0.38 - ch / 2.0))))
    if cw == PREVIEW_W and ch == PREVIEW_H:
        return f"crop={cw}:{ch}:{cx}:{cy},format=bgr0"
    return f"crop={cw}:{ch}:{cx}:{cy},scale={PREVIEW_W}:{PREVIEW_H}:flags=neighbor,format=bgr0"


def build_recording_video_filter(cam_mode: CameraMode, want_preview: bool) -> tuple[str, str]:
    """
    Build recording video filter normalizing color signaling to proper Rec.709 TV range:
      - MJPEG (`pc` full-range `yuvj*`): converts full -> TV range cleanly into Rec.709 `yuv420p`.
      - Uncompressed NV12/YUYV422 (already `tv` range): tags Rec.709 with zero pixel conversion.
    Returns `(filter_graph_fragment, output_video_map)`.
    """
    if cam_mode.fmt_kind == "vcodec":
        rec_chain = (
            "scale=in_range=full:out_range=tv:in_color_matrix=bt709:out_color_matrix=bt709,"
            "format=yuv420p,"
            "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
        )
    else:
        rec_chain = "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"

    if want_preview:
        frag = (
            f"[0:v]split=2[v_raw][v_prev];"
            f"[v_raw]{rec_chain}[v_rec];"
            f"[v_prev]scale={REC_PREVIEW_W}:{REC_PREVIEW_H}:flags=fast_bilinear,format=bgr0[v_out]"
        )
        return frag, "[v_rec]"
    return f"[0:v]{rec_chain}[v_rec]", "[v_rec]"


def build_audio_filter(delay_ms: int, mono_source: str = "auto") -> str:
    """
    Build clean single-channel (mono) audio filter chain for DirectShow fallback.
    Uses gentle drift correction (`async=1:min_comp=0.010`) instead of aggressive
    `async=1000` sample warping.
    """
    stages: list[str] = []
    if mono_source == "ch1":
        stages.append("pan=mono|c0=c0")
    elif mono_source == "ch2":
        stages.append("pan=mono|c0=c1")
    else:
        stages.append("aformat=channel_layouts=mono")

    if delay_ms > 0:
        stages.append(f"adelay={delay_ms}:all=1")
        stages.append("aresample=async=1:min_comp=0.010:first_pts=0")
    elif delay_ms < 0:
        trim_sec = abs(delay_ms) / 1000.0
        stages.append(f"atrim=start={trim_sec:.3f}")
        stages.append("asetpts=PTS-STARTPTS")
        stages.append("aresample=async=1:min_comp=0.010")
    else:
        stages.append("aresample=async=1:min_comp=0.010:first_pts=0")
    return ",".join(stages)


def build_dshow_attempt_chain(
    mode: CameraMode,
    cam_friendly: str,
    mic_friendly: str,
    include_audio: bool,
    alt_map: dict[str, str],
    low_latency_preview_only: bool = False,
    wallclock_video_only: bool = False,
) -> list[tuple[str, list[str], bool]]:
    """
    Build DirectShow input argument attempts with:
      - When `wallclock_video_only=True` (paired with native WASAPI RAW audio):
        captures video-only stamped with `-use_wallclock_as_timestamps 1` so
        FFmpeg logs exact UTC epoch `Input #0 ... start:` for sub-ms alignment
        to WASAPI hardware QPC timestamps.
      - When `include_audio=True` (DirectShow fallback): explicitly requests
        native 48 kHz / 16-bit / 1-ch mono so DirectShow never silently drops
        to 44.1 kHz stereo.
      - `-threads 2` (MJPEG) / `-threads 1` (raw NV12/YUYV422) to eliminate the
        16-frame (~533ms) multi-thread decoder lag.
    """
    has_mic = (not wallclock_video_only) and include_audio and bool(mic_friendly) and mic_friendly != "None (Video Only)"
    cam_alt = alt_map.get(cam_friendly, cam_friendly)
    mic_alt = alt_map.get(mic_friendly, mic_friendly)

    def make_input(
        fk: str,
        fv: str,
        fps_str: str | None,
        use_alt_names: bool,
        use_audio_buf: bool,
        use_vdt_flag: bool = True,
        explicit_mono_48k: bool = True,
    ) -> tuple[list[str], bool]:
        c_id = cam_alt if use_alt_names else cam_friendly
        m_id = mic_alt if use_alt_names else mic_friendly

        # Limit input decode frame-threading queue: 2 threads for 4K MJPEG (1-frame = 33ms
        # pipeline vs 16-frame = 533ms default!), 1 thread for zero-decode raw NV12/YUYV422.
        dec_threads = "2" if fk == "vcodec" else "1"

        # Ensure probesize exceeds at least 2 full uncompressed frames (4K NV12 = 12.4 MB/frame!)
        if fk == "pixel_format" and mode.width >= 2560:
            probe_sz = "32M"
        elif fk == "pixel_format" and mode.width >= 1920:
            probe_sz = "16M"
        else:
            probe_sz = "4M" if low_latency_preview_only else "8M"

        args: list[str] = []
        if low_latency_preview_only:
            args += ["-fflags", "nobuffer", "-analyzeduration", "150000", "-probesize", probe_sz]
        elif wallclock_video_only:
            # Video-only recording (WASAPI handles audio): zero demuxer pre-buffering
            # so live recording viewfinder stays as snappy as standalone preview!
            args += ["-fflags", "nobuffer", "-analyzeduration", "100000", "-probesize", probe_sz]
        else:
            args += ["-analyzeduration", "250000", "-probesize", probe_sz]

        if wallclock_video_only or not use_vdt_flag:
            args += ["-use_wallclock_as_timestamps", "1"]

        q_size = "64" if low_latency_preview_only else ("256" if fk == "pixel_format" and mode.width >= 2560 else "512")
        rt_buf = "256M" if low_latency_preview_only else "512M"

        args += [
            "-threads", dec_threads,
            "-f", "dshow",
            "-rtbufsize", rt_buf,
            "-thread_queue_size", q_size,
        ]
        if use_vdt_flag and not wallclock_video_only:
            args += ["-use_video_device_timestamps", "false"]
        if fk == "pixel_format":
            args += ["-pixel_format", fv]
        elif fk == "vcodec":
            args += ["-vcodec", fv]
        args += ["-video_size", mode.resolution]
        if fps_str is not None:
            args += ["-framerate", fps_str]

        if has_mic:
            audio_fmt_args = (
                ["-sample_rate", "48000", "-sample_size", "16", "-channels", "1"]
                if explicit_mono_48k
                else []
            )
            if ":" not in c_id and ":" not in m_id:
                args += audio_fmt_args
                if use_audio_buf:
                    args += ["-audio_buffer_size", "50"]
                args += ["-i", f"video={c_id}:audio={m_id}"]
                return args, False
            else:
                dual = [
                    "-use_wallclock_as_timestamps", "1", *args, "-i", f"video={c_id}",
                    "-use_wallclock_as_timestamps", "1", "-f", "dshow",
                    "-rtbufsize", "128M", "-thread_queue_size", "512",
                    *audio_fmt_args,
                ]
                if use_audio_buf:
                    dual += ["-audio_buffer_size", "50"]
                dual += ["-i", f"audio={m_id}"]
                return dual, True
        else:
            args += ["-i", f"video={c_id}"]
            return args, False

    attempts: list[tuple[str, list[str], bool]] = []

    a1, d1 = make_input(mode.fmt_kind, mode.fmt_val, str(mode.nominal_fps), False, True, True, True)
    attempts.append((f"{mode.resolution}@{mode.nominal_fps} ({mode.fmt_val})", a1, d1))

    if mode.raw_fps_str and mode.raw_fps_str != str(mode.nominal_fps):
        a2, d2 = make_input(mode.fmt_kind, mode.fmt_val, mode.raw_fps_str, False, True, True, True)
        attempts.append((f"{mode.resolution}@{mode.raw_fps_str} ({mode.fmt_val} exact clock)", a2, d2))

    a3, d3 = make_input(mode.fmt_kind, mode.fmt_val, None, False, False, True, True)
    attempts.append((f"{mode.resolution} ({mode.fmt_val} native pin clock)", a3, d3))

    if cam_alt != cam_friendly or (has_mic and mic_alt != mic_friendly):
        a4, d4 = make_input(mode.fmt_kind, mode.fmt_val, str(mode.nominal_fps), True, False, True, False)
        attempts.append((f"{mode.resolution}@{mode.nominal_fps} ({mode.fmt_val} via hardware ID)", a4, d4))

    a5, d5 = make_input(mode.fmt_kind, mode.fmt_val, str(mode.nominal_fps), True, False, False, False)
    attempts.append((f"{mode.resolution}@{mode.nominal_fps} (legacy wallclock)", a5, d5))

    return attempts


class Simple4KRecorderApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Simple 4K Studio Recorder v4 (60fps Zero-Copy GDI + Lossless Mono WASAPI + GPU)")
        self.root.geometry("980x850")
        self.root.minsize(960, 780)
        self.root.configure(bg="#14161a")

        self._winmm_timer_active = False
        if sys.platform == "win32":
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
                self._winmm_timer_active = True
            except Exception:
                pass

        self.gdi_renderer = Win32GdiVideoRenderer(PREVIEW_W, PREVIEW_H)
        self.audio_engine = WasapiAudioEngine() if (HAS_WASAPI and WasapiAudioEngine is not None) else None

        self.config_data = self._load_config()
        self.ffmpeg_bin = find_ffmpeg(self.config_data.get("ffmpeg_bin", ""))
        self.ffprobe_bin = find_ffprobe(self.ffmpeg_bin)
        self.encoders_map: dict[str, str] = {"CPU x264 (Software Fallback)": "libx264"}
        self.alt_device_map: dict[str, str] = {}
        self.camera_modes: list[CameraMode] = list(FALLBACK_KIYO_MODES)
        self.modes_by_label: dict[str, CameraMode] = {m.label: m for m in self.camera_modes}
        self.last_raw_modes_report: str = ""

        self.ff_proc: subprocess.Popen | None = None
        self.mode: str = "idle"
        self.current_photo = None
        self.stderr_tail: list[str] = []
        self.proc_launch_ts: float = 0.0
        self.record_start_ts: float = 0.0
        self.active_mkv_path: Path | None = None
        self.active_raw_wav_path: Path | None = None
        self.active_synced_wav_path: Path | None = None
        self.active_mastered_wav_path: Path | None = None
        self.active_master_wav_path: Path | None = None
        self.active_raw_backup_wav_path: Path | None = None
        self.active_final_path: Path | None = None
        self.active_using_wasapi: bool = False
        self.active_has_audio: bool = False
        self.active_audio_preset: dict = AUDIO_FORMAT_PRESETS[DEFAULT_AUDIO_FORMAT]
        self.active_voice_master_preset: str = DEFAULT_VOICE_MASTER_PRESET
        self.active_audio_delay_ms: int = 0
        self.active_save_master_wav: bool = True
        self.active_video_start_utc: float | None = None
        self._parsing_input0: bool = False
        self.auto_stop_after_sec: int | None = None
        self.open_after_remux: bool = False
        self.countdown_cancel: bool = False
        self.user_requested_stop: bool = False

        self.pending_attempts: list[tuple[str, list[str]]] = []
        self.pending_attempt_idx: int = 0
        self.pending_target_mode: str = "idle"
        self.pending_expect_pipe: bool = False

        # Live UVC Focus & 1:1 Focus-Check Zoom state
        self.focus_supported: bool = False
        self.focus_min: int = 1
        self.focus_max: int = 450
        self.focus_step: int = 1
        self.focus_zoom_active: bool = False
        self._focus_programmatic: bool = False
        self._focus_debounce_after_id: str | None = None
        self._focus_write_lock = threading.Lock()
        self._focus_pending_cmd: tuple[str, int, bool] | None = None
        self._focus_worker_running: bool = False

        self._setup_styles()
        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._initialize_backends)
        self.root.after(60, self._audio_meter_tick)
        if not self.gdi_renderer.is_win32_active:
            self.root.after(16, self._fallback_ui_frame_tick)

    def _load_config(self) -> dict:
        if CONFIG_PATH.is_file():
            try:
                return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_config(self) -> None:
        data = {
            "ffmpeg_bin": self.ffmpeg_bin or "",
            "video_device": self.video_var.get(),
            "audio_device": self.audio_var.get(),
            "camera_mode": self.mode_var.get(),
            "encoder": self.enc_var.get(),
            "quality": self.qual_var.get(),
            "audio_format": self.audio_fmt_var.get(),
            "mono_source": self.mono_src_var.get(),
            "voice_master_preset": self.voice_master_var.get(),
            "save_master_wav": self.save_wav_var.get(),
            "audio_delay_ms": self.delay_var.get(),
            "countdown_sec": self.countdown_var.get(),
            "live_preview_rec": self.live_prev_var.get(),
            "force_cfr_pad": self.cfr_pad_var.get(),
            "output_dir": self.outdir_var.get(),
            "focus_manual_enabled": bool(self.focus_supported and not self.focus_auto_var.get()),
            "focus_manual_value": int(self.focus_val_var.get()),
            "focus_manual_camera": self.video_var.get().strip(),
        }
        try:
            CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _setup_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        bg = "#14161a"
        card = "#1e2229"
        fg = "#eef1f6"
        accent = "#3b82f6"

        style.configure("TFrame", background=bg)
        style.configure("Card.TFrame", background=card)
        style.configure("TLabel", background=card, foreground=fg, font=("Segoe UI", 10))
        style.configure("Header.TLabel", background=bg, foreground=fg, font=("Segoe UI Semibold", 13))
        style.configure("Status.TLabel", background="#0f1115", foreground="#93c5fd", font=("Consolas", 10))
        style.configure("TCheckbutton", background=card, foreground=fg, font=("Segoe UI", 10))
        style.configure("TButton", font=("Segoe UI Semibold", 10), padding=(10, 6))
        style.configure("Rec.TButton", background="#dc2626", foreground="white", font=("Segoe UI Bold", 11), padding=(16, 8))
        style.map("Rec.TButton", background=[("active", "#ef4444"), ("disabled", "#552222")])
        style.configure("Stop.TButton", background="#f59e0b", foreground="#111111", font=("Segoe UI Bold", 11), padding=(16, 8))
        style.map("Stop.TButton", background=[("active", "#fbbf24")])
        style.configure("Accent.TButton", background=accent, foreground="white")
        style.map("Accent.TButton", background=[("active", "#60a5fa")])

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=16, pady=(10, 4))
        ttk.Label(top, text="Simple 4K Studio Recorder v4", style="Header.TLabel").pack(side="left")
        self.ffmpeg_btn = ttk.Button(top, text="Locate ffmpeg.exe...", command=self._browse_ffmpeg)
        self.ffmpeg_btn.pack(side="right")
        self.usb_badge = tk.Label(
            top,
            text=" Checking USB speed... ",
            bg="#1f2937",
            fg="#9ca3af",
            font=("Consolas", 9, "bold"),
            padx=8,
            pady=3,
        )
        self.usb_badge.pack(side="right", padx=(0, 10))

        # Dedicated Win32 HWND Video Surface (resizable 16:9)
        preview_wrap = tk.Frame(self.root, bg="#000000", bd=1, relief="solid")
        preview_wrap.pack(fill="both", expand=True, padx=16, pady=4)

        self.video_surface = tk.Frame(
            preview_wrap,
            width=720,
            height=405,
            bg="#000000",
        )
        self.video_surface.pack(fill="both", expand=True)
        self.video_surface.pack_propagate(False)
        self.video_surface.bind("<Expose>", lambda _e: self.gdi_renderer.repaint_on_expose())

        self.overlay_label = tk.Label(
            self.video_surface,
            text="Probing camera USB modes...",
            bg="#000000",
            fg="#7d8594",
            font=("Segoe UI", 12),
        )
        self.overlay_label.place(relx=0.5, rely=0.5, anchor="center")

        # Status bar packed at bottom before card/controls so layout never clips
        status_bar = tk.Frame(self.root, bg="#0f1115", padx=12, pady=6)
        status_bar.pack(fill="x", side="bottom")
        self.status_var = tk.StringVar(value="Initializing FFmpeg, GPU encoders, and camera USB modes...")
        ttk.Label(status_bar, textvariable=self.status_var, style="Status.TLabel").pack(side="left")

        # Bottom Controls Bar
        ctrl = ttk.Frame(self.root)
        ctrl.pack(fill="x", side="bottom", padx=16, pady=(2, 8))

        self.refresh_btn = ttk.Button(ctrl, text="Refresh Devices", command=self._refresh_devices)
        self.refresh_btn.pack(side="left", padx=(0, 8))

        self.preview_btn = ttk.Button(ctrl, text="Toggle Preview", command=self._toggle_preview)
        self.preview_btn.pack(side="left", padx=(0, 8))

        self.synctest_btn = ttk.Button(
            ctrl,
            text="5s Clap Sync Test",
            style="Accent.TButton",
            command=lambda: self._initiate_recording(test_duration_sec=5),
        )
        self.synctest_btn.pack(side="left")

        self.stop_btn = ttk.Button(
            ctrl,
            text="■ STOP & SAVE MOV",
            style="Stop.TButton",
            command=self._stop_active_process,
            state="disabled",
        )
        self.stop_btn.pack(side="right")

        self.rec_btn = ttk.Button(
            ctrl,
            text="● START RECORDING",
            style="Rec.TButton",
            command=lambda: self._initiate_recording(test_duration_sec=None),
        )
        self.rec_btn.pack(side="right", padx=(0, 10))

        # Settings Card
        card = ttk.Frame(self.root, style="Card.TFrame", padding=(12, 8))
        card.pack(fill="x", side="bottom", padx=16, pady=(4, 6))
        for col in (1, 3):
            card.columnconfigure(col, weight=1)

        # Live Studio Audio Meter Bar (directly below viewfinder, above Settings Card)
        meter_card = tk.Frame(self.root, bg="#111318", bd=1, relief="solid", padx=10, pady=5)
        meter_card.pack(fill="x", side="bottom", padx=16, pady=(2, 2))

        meter_top = tk.Frame(meter_card, bg="#111318")
        meter_top.pack(fill="x")
        tk.Label(
            meter_top,
            text="MONO AUDIO",
            bg="#1e293b",
            fg="#93c5fd",
            font=("Consolas", 8, "bold"),
            padx=6,
            pady=1,
        ).pack(side="left", padx=(0, 8))

        self.audio_info_var = tk.StringVar(value="Initializing native WASAPI RAW mono monitor...")
        tk.Label(
            meter_top,
            textvariable=self.audio_info_var,
            bg="#111318",
            fg="#cbd5e1",
            font=("Consolas", 9),
            anchor="w",
        ).pack(side="left", fill="x", expand=True)

        self.clip_badge = tk.Label(
            meter_top,
            text=" OK ",
            bg="#14532d",
            fg="#86efac",
            font=("Consolas", 8, "bold"),
            padx=6,
            pady=1,
            cursor="hand2",
        )
        self.clip_badge.pack(side="right", padx=(8, 0))
        self.clip_badge.bind("<Button-1>", lambda _e: self._clear_audio_clip_latch())

        self.meter_canvas = tk.Canvas(
            meter_card,
            height=18,
            bg="#090b0f",
            highlightthickness=1,
            highlightbackground="#272c36",
            cursor="hand2",
        )
        self.meter_canvas.pack(fill="x", pady=(4, 0))
        self.meter_canvas.bind("<Button-1>", lambda _e: self._clear_audio_clip_latch())

        # Live Lens Focus & 1:1 Pixel Focus-Check Toolbar (directly under viewfinder)
        focus_bar = tk.Frame(self.root, bg="#111318", bd=1, relief="solid", padx=10, pady=4)
        focus_bar.pack(fill="x", side="bottom", padx=16, pady=(2, 2))

        tk.Label(
            focus_bar,
            text="LENS FOCUS",
            bg="#1e293b",
            fg="#93c5fd",
            font=("Consolas", 8, "bold"),
            padx=6,
            pady=1,
        ).pack(side="left", padx=(0, 8))

        self.focus_auto_var = tk.BooleanVar(value=True)
        self.focus_auto_chk = tk.Checkbutton(
            focus_bar,
            text="Auto Focus",
            variable=self.focus_auto_var,
            command=self._on_focus_auto_toggled,
            bg="#111318",
            fg="#e5e7eb",
            activebackground="#111318",
            activeforeground="#ffffff",
            selectcolor="#1e293b",
            font=("Segoe UI", 9),
            bd=0,
            highlightthickness=0,
        )
        self.focus_auto_chk.pack(side="left", padx=(0, 8))

        self.focus_minus_btn = tk.Button(
            focus_bar,
            text="−",
            command=lambda: self._nudge_manual_focus(-2),
            bg="#1f2937",
            fg="#e5e7eb",
            activebackground="#374151",
            activeforeground="#ffffff",
            font=("Consolas", 10, "bold"),
            bd=0,
            padx=7,
            pady=0,
            cursor="hand2",
        )
        self.focus_minus_btn.pack(side="left", padx=(0, 4))

        self.focus_val_var = tk.IntVar(value=100)
        self.focus_scale = tk.Scale(
            focus_bar,
            from_=1,
            to=450,
            orient="horizontal",
            variable=self.focus_val_var,
            command=self._on_focus_slider_moved,
            showvalue=False,
            bg="#111318",
            fg="#93c5fd",
            troughcolor="#1f2937",
            activebackground="#60a5fa",
            highlightthickness=0,
            bd=0,
            sliderrelief="flat",
            sliderlength=16,
            width=12,
        )
        self.focus_scale.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.focus_plus_btn = tk.Button(
            focus_bar,
            text="+",
            command=lambda: self._nudge_manual_focus(2),
            bg="#1f2937",
            fg="#e5e7eb",
            activebackground="#374151",
            activeforeground="#ffffff",
            font=("Consolas", 10, "bold"),
            bd=0,
            padx=7,
            pady=0,
            cursor="hand2",
        )
        self.focus_plus_btn.pack(side="left", padx=(0, 8))

        self.focus_readout_var = tk.StringVar(value="Probing lens...")
        tk.Label(
            focus_bar,
            textvariable=self.focus_readout_var,
            bg="#111318",
            fg="#cbd5e1",
            font=("Consolas", 9),
            width=15,
            anchor="w",
        ).pack(side="left", padx=(0, 8))

        self.zoom_btn = tk.Button(
            focus_bar,
            text="1:1 Focus Zoom (Eyes)",
            command=self._toggle_focus_zoom,
            bg="#1d4ed8",
            fg="#ffffff",
            activebackground="#2563eb",
            activeforeground="#ffffff",
            font=("Segoe UI Semibold", 9),
            bd=0,
            padx=10,
            pady=2,
            cursor="hand2",
        )
        self.zoom_btn.pack(side="right")

        # Row 0: Camera & Mic
        ttk.Label(card, text="4K Camera:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
        self.video_var = tk.StringVar(value=self.config_data.get("video_device", ""))
        self.video_cb = ttk.Combobox(card, textvariable=self.video_var, state="readonly")
        self.video_cb.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=4)
        self.video_cb.bind("<<ComboboxSelected>>", lambda _e: self._probe_selected_camera_async())

        ttk.Label(card, text="Microphone:").grid(row=0, column=2, sticky="w", padx=(0, 8), pady=4)
        self.audio_var = tk.StringVar(value=self.config_data.get("audio_device", ""))
        self.audio_cb = ttk.Combobox(card, textvariable=self.audio_var, state="readonly")
        self.audio_cb.grid(row=0, column=3, sticky="ew", pady=4)
        self.audio_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_microphone_changed())

        # Row 1: Verified Hardware Mode + Camera Exposure / UVC Settings button
        ttk.Label(card, text="Verified Mode:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        mode_row = ttk.Frame(card, style="Card.TFrame")
        mode_row.grid(row=1, column=1, columnspan=3, sticky="ew", pady=4)

        self.mode_var = tk.StringVar(value=self.camera_modes[0].label)
        self.mode_cb = ttk.Combobox(
            mode_row,
            textvariable=self.mode_var,
            values=[m.label for m in self.camera_modes],
            state="readonly",
        )
        self.mode_cb.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.uvc_btn = ttk.Button(
            mode_row,
            text="Camera Exposure / 60fps...",
            command=self._open_camera_uvc_dialog,
        )
        self.uvc_btn.pack(side="left", padx=(0, 6))
        ttk.Button(mode_row, text="Re-Scan Modes", command=self._probe_selected_camera_async).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(mode_row, text="Raw USB Table", command=self._show_raw_modes_dialog).pack(side="left")

        # Row 2: GPU Encoder & Quality Preset
        ttk.Label(card, text="GPU Encoder:").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
        self.enc_var = tk.StringVar(value=self.config_data.get("encoder", ""))
        self.enc_cb = ttk.Combobox(card, textvariable=self.enc_var, state="readonly")
        self.enc_cb.grid(row=2, column=1, sticky="ew", padx=(0, 12), pady=4)

        ttk.Label(card, text="Sharpness / Bitrate:").grid(row=2, column=2, sticky="w", padx=(0, 8), pady=4)
        self.qual_var = tk.StringVar(
            value=self.config_data.get("quality", "YouTube 4K Master (~45-65 Mbps, CQ 18)")
        )
        self.qual_cb = ttk.Combobox(
            card,
            textvariable=self.qual_var,
            values=list(QUALITY_PRESETS.keys()),
            state="readonly",
        )
        self.qual_cb.grid(row=2, column=3, sticky="ew", pady=4)

        # Row 3: Lossless Mono Audio Format & Source / Master WAV Sidecar
        ttk.Label(card, text="Lossless Audio:").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=4)
        saved_afmt = self.config_data.get("audio_format", DEFAULT_AUDIO_FORMAT)
        if saved_afmt not in AUDIO_FORMAT_PRESETS:
            saved_afmt = DEFAULT_AUDIO_FORMAT
        self.audio_fmt_var = tk.StringVar(value=saved_afmt)
        self.audio_fmt_cb = ttk.Combobox(
            card,
            textvariable=self.audio_fmt_var,
            values=list(AUDIO_FORMAT_PRESETS.keys()),
            state="readonly",
        )
        self.audio_fmt_cb.grid(row=3, column=1, sticky="ew", padx=(0, 12), pady=4)
        self.audio_fmt_cb.bind("<<ComboboxSelected>>", lambda _e: self._update_stop_btn_label())

        ttk.Label(card, text="Mono Input:").grid(row=3, column=2, sticky="w", padx=(0, 8), pady=4)
        audio_opts_frame = ttk.Frame(card, style="Card.TFrame")
        audio_opts_frame.grid(row=3, column=3, sticky="ew", pady=4)

        saved_msrc = self.config_data.get("mono_source", DEFAULT_MONO_SOURCE)
        if saved_msrc not in MONO_SOURCE_OPTIONS:
            saved_msrc = DEFAULT_MONO_SOURCE
        self.mono_src_var = tk.StringVar(value=saved_msrc)
        self.mono_src_cb = ttk.Combobox(
            audio_opts_frame,
            textvariable=self.mono_src_var,
            values=list(MONO_SOURCE_OPTIONS.keys()),
            width=25,
            state="readonly",
        )
        self.mono_src_cb.pack(side="left", fill="x", expand=True)
        self.mono_src_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_mono_source_changed())

        self.save_wav_var = tk.BooleanVar(value=bool(self.config_data.get("save_master_wav", True)))
        ttk.Checkbutton(
            audio_opts_frame,
            text="+ Master .WAV",
            variable=self.save_wav_var,
        ).pack(side="left", padx=(8, 6))

        ttk.Button(
            audio_opts_frame,
            text="Mic Gain...",
            command=self._open_windows_mic_settings,
        ).pack(side="left")

        # Row 4: Transparent Two-Pass Loudness Leveling (Zero EQ / Zero Extra Compression)
        ttk.Label(card, text="Auto-Level:").grid(row=4, column=0, sticky="w", padx=(0, 8), pady=4)
        level_frame = ttk.Frame(card, style="Card.TFrame")
        level_frame.grid(row=4, column=1, columnspan=3, sticky="ew", pady=4)

        saved_vm = resolve_voice_master_preset(
            self.config_data.get("voice_master_preset", DEFAULT_VOICE_MASTER_PRESET)
        )
        self.voice_master_var = tk.StringVar(value=saved_vm)
        self.voice_master_cb = ttk.Combobox(
            level_frame,
            textvariable=self.voice_master_var,
            values=list(VOICE_MASTER_PRESETS.keys()),
            state="readonly",
        )
        self.voice_master_cb.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.voice_master_cb.bind("<<ComboboxSelected>>", lambda _e: self._save_config())

        self.master_file_btn = ttk.Button(
            level_frame,
            text="Level Existing File...",
            command=self._master_existing_file_dialog,
        )
        self.master_file_btn.pack(side="left")

        # Row 5: Audio Sync Delay (ms) & Countdown Timer
        ttk.Label(card, text="Mic Sync Delay (ms):").grid(row=5, column=0, sticky="w", padx=(0, 8), pady=4)
        sync_frame = ttk.Frame(card, style="Card.TFrame")
        sync_frame.grid(row=5, column=1, sticky="ew", padx=(0, 12), pady=4)

        self.delay_var = tk.IntVar(value=int(self.config_data.get("audio_delay_ms", 150)))
        self.delay_spin = ttk.Spinbox(
            sync_frame,
            from_=-500,
            to=1500,
            increment=10,
            textvariable=self.delay_var,
            width=8,
        )
        self.delay_spin.pack(side="left")
        ttk.Label(sync_frame, text=" (+ delays mic to match cam)").pack(side="left", padx=(4, 0))

        ttk.Label(card, text="Start Timer:").grid(row=5, column=2, sticky="w", padx=(0, 8), pady=4)
        timer_frame = ttk.Frame(card, style="Card.TFrame")
        timer_frame.grid(row=5, column=3, sticky="ew", pady=4)

        self.countdown_var = tk.StringVar(value=str(self.config_data.get("countdown_sec", "0s (Instant)")))
        self.countdown_cb = ttk.Combobox(
            timer_frame,
            textvariable=self.countdown_var,
            values=["0s (Instant)", "3s Countdown", "5s Countdown", "10s Countdown"],
            width=14,
            state="readonly",
        )
        self.countdown_cb.pack(side="left")

        self.live_prev_var = tk.BooleanVar(value=bool(self.config_data.get("live_preview_rec", True)))
        ttk.Checkbutton(
            timer_frame,
            text="Viewfinder",
            variable=self.live_prev_var,
        ).pack(side="left", padx=(10, 0))

        self.cfr_pad_var = tk.BooleanVar(value=bool(self.config_data.get("force_cfr_pad", False)))
        ttk.Checkbutton(
            timer_frame,
            text="Pad to strict CFR",
            variable=self.cfr_pad_var,
        ).pack(side="left", padx=(10, 0))

        # Row 6: Output Folder
        ttk.Label(card, text="Save Folder:").grid(row=6, column=0, sticky="w", padx=(0, 8), pady=4)
        out_frame = ttk.Frame(card, style="Card.TFrame")
        out_frame.grid(row=6, column=1, columnspan=3, sticky="ew", pady=4)

        default_dir = self.config_data.get("output_dir", str(DEFAULT_OUTPUT_DIR))
        self.outdir_var = tk.StringVar(value=default_dir)
        ttk.Entry(out_frame, textvariable=self.outdir_var).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(out_frame, text="Browse...", command=self._browse_outdir).pack(side="left", padx=(0, 6))
        ttk.Button(out_frame, text="Open Folder", command=self._open_outdir).pack(side="left")

        self._update_stop_btn_label()

    def _show_overlay_message(self, text: str, fg: str = "#7d8594", font: tuple = ("Segoe UI", 12)) -> None:
        self.gdi_renderer.stop_session()
        self.overlay_label.configure(text=text, fg=fg, font=font)
        self.overlay_label.place(relx=0.5, rely=0.5, anchor="center")
        self.video_surface.configure(bg="#000000")

    def _prepare_surface_for_live_video(self, width: int = PREVIEW_W, height: int = PREVIEW_H) -> None:
        self.overlay_label.place_forget()
        self.video_surface.update_idletasks()
        if self.gdi_renderer.is_win32_active:
            self.gdi_renderer.start_session(self.video_surface.winfo_id(), width=width, height=height)

    def _initialize_backends(self) -> None:
        if not self.ffmpeg_bin:
            self.status_var.set(
                "FFmpeg not found! Run 'winget install Gyan.FFmpeg' in PowerShell or click 'Locate ffmpeg.exe...'."
            )
            return

        def worker() -> None:
            encoders = probe_working_encoders(self.ffmpeg_bin)
            videos, audios, alt_map = self._query_dshow_devices()
            saved_cam = self.config_data.get("video_device", "")
            if saved_cam in videos:
                target_cam = saved_cam
            else:
                target_cam = next((v for v in videos if "kiyo" in v.lower() or "razer" in v.lower()), None) or (
                    videos[0] if videos else ""
                )
            modes, raw_report = self._query_camera_modes_sync(target_cam, alt_map) if target_cam else ([], "")
            usb_info = probe_usb_speed_from_alt_name(alt_map.get(target_cam, "")) if (HAS_UVC and target_cam) else None
            focus_state = get_camera_focus(target_cam) if (HAS_UVC and target_cam) else None
            self.root.after(
                0,
                lambda: self._apply_backend_discovery(
                    encoders, videos, audios, alt_map, modes, raw_report, usb_info, focus_state
                ),
            )

        threading.Thread(target=worker, daemon=True).start()

    def _query_dshow_devices(self) -> tuple[list[str], list[str], dict[str, str]]:
        if not self.ffmpeg_bin:
            return [], [], {}
        try:
            res = subprocess.run(
                [self.ffmpeg_bin, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            return parse_dshow_devices_with_alt(res.stderr)
        except Exception:
            return [], [], {}

    def _query_camera_modes_sync(
        self,
        cam_name: str,
        alt_map: dict[str, str],
    ) -> tuple[list[CameraMode], str]:
        if not self.ffmpeg_bin or not cam_name:
            return [], ""
        for candidate in (cam_name, alt_map.get(cam_name, "")):
            if not candidate:
                continue
            try:
                res = subprocess.run(
                    [self.ffmpeg_bin, "-hide_banner", "-list_options", "true", "-f", "dshow", "-i", f"video={candidate}"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    creationflags=CREATE_NO_WINDOW,
                )
                modes = parse_dshow_camera_modes(res.stderr)
                if modes:
                    return modes, res.stderr
                if res.stderr:
                    self.last_raw_modes_report = res.stderr
            except Exception:
                continue
        return [], self.last_raw_modes_report

    def _apply_backend_discovery(
        self,
        encoders: dict[str, str],
        videos: list[str],
        audios: list[str],
        alt_map: dict[str, str],
        modes: list[CameraMode],
        raw_report: str,
        usb_info: UsbSpeedInfo | None = None,
        focus_state: UvcPropertyState | None = None,
    ) -> None:
        self.alt_device_map = alt_map
        self.encoders_map = encoders
        enc_labels = list(encoders.keys())
        self.enc_cb["values"] = enc_labels
        saved_enc = self.config_data.get("encoder", "")
        if saved_enc in enc_labels:
            self.enc_var.set(saved_enc)
        elif enc_labels:
            self.enc_var.set(enc_labels[0])

        self._populate_device_combos(videos, audios)
        self._apply_scanned_modes(modes, raw_report)
        self._apply_usb_speed_badge(usb_info)
        self._apply_focus_state(focus_state, restore_saved_manual=True)
        self._start_audio_monitor_async()

        self._show_overlay_message("Preview Idle — Click 'Toggle Preview' or 'Start Recording'")
        gpu_tag = self.enc_var.get().split("(")[0].strip()
        renderer_tag = "Win32 GDI Zero-Copy" if self.gdi_renderer.is_win32_active else "Tk Fallback"
        audio_tag = "WASAPI RAW Lossless Mono" if self.audio_engine is not None else "DirectShow Lossless Mono"
        self.status_var.set(
            f"Ready | {gpu_tag} | {audio_tag} | Viewfinder: {renderer_tag} | {len(self.camera_modes)} USB mode(s)"
        )

    # ------------------------------------------------------------------
    # USB SuperSpeed Indicator & Live UVC Manual Focus Controls
    # ------------------------------------------------------------------
    def _apply_usb_speed_badge(self, usb_info: UsbSpeedInfo | None) -> None:
        if usb_info is None or not usb_info.found:
            cam = self.video_var.get().strip()
            alt = self.alt_device_map.get(cam, "")
            if "device_sw_" in alt.lower() or "virtual" in cam.lower() or "broadcast" in cam.lower():
                self.usb_badge.configure(text=" Virtual Camera ", bg="#1f2937", fg="#94a3b8")
            else:
                self.usb_badge.configure(text=" USB Speed: Unknown ", bg="#1f2937", fg="#9ca3af")
            return

        if usb_info.is_usb3:
            self.usb_badge.configure(
                text=f" ✓ {usb_info.speed_label} · {usb_info.detail} ",
                bg="#14532d",
                fg="#86efac",
            )
        else:
            self.usb_badge.configure(
                text=f" ⚠ {usb_info.speed_label} — Plug into USB 3.0 for 4K/RAW! ",
                bg="#991b1b",
                fg="#fecaca",
            )

    def _apply_focus_state(
        self,
        focus_state: UvcPropertyState | None,
        restore_saved_manual: bool = False,
    ) -> None:
        if focus_state is None or not focus_state.supported:
            self.focus_supported = False
            self.focus_readout_var.set("No UVC Focus")
            self.focus_auto_chk.configure(state="disabled")
            self.focus_scale.configure(state="disabled")
            self.focus_minus_btn.configure(state="disabled")
            self.focus_plus_btn.configure(state="disabled")
            return

        self.focus_supported = True
        self.focus_min = focus_state.min_val
        self.focus_max = focus_state.max_val
        self.focus_step = focus_state.step
        self.focus_auto_chk.configure(state="normal")
        self.focus_scale.configure(state="normal", from_=self.focus_min, to=self.focus_max)
        self.focus_minus_btn.configure(state="normal")
        self.focus_plus_btn.configure(state="normal")

        cam = self.video_var.get().strip()
        want_restore_manual = (
            restore_saved_manual
            and bool(self.config_data.get("focus_manual_enabled", False))
            and self.config_data.get("focus_manual_camera", "") == cam
        )
        if want_restore_manual:
            saved_val = int(self.config_data.get("focus_manual_value", focus_state.value))
            saved_val = max(self.focus_min, min(self.focus_max, saved_val))
            self._focus_programmatic = True
            try:
                self.focus_auto_var.set(False)
                self.focus_val_var.set(saved_val)
            finally:
                self._focus_programmatic = False
            self.focus_readout_var.set(f"{saved_val} (MANUAL)")
            self._enqueue_uvc_focus_write(cam, saved_val, auto=False)
            return

        self._focus_programmatic = True
        try:
            self.focus_auto_var.set(focus_state.is_auto)
            self.focus_val_var.set(focus_state.value)
        finally:
            self._focus_programmatic = False
        mode_tag = "AUTO" if focus_state.is_auto else "MANUAL"
        self.focus_readout_var.set(f"{focus_state.value} ({mode_tag})")

    def _enqueue_uvc_focus_write(self, cam: str, value: int, auto: bool) -> None:
        if not HAS_UVC or not cam:
            return
        with self._focus_write_lock:
            self._focus_pending_cmd = (cam, int(value), bool(auto))
            if self._focus_worker_running:
                return
            self._focus_worker_running = True

        def worker() -> None:
            while True:
                with self._focus_write_lock:
                    cmd = self._focus_pending_cmd
                    self._focus_pending_cmd = None
                    if cmd is None:
                        self._focus_worker_running = False
                        return
                c_name, f_val, f_auto = cmd
                try:
                    set_camera_focus(c_name, f_val, auto=f_auto)
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_focus_auto_toggled(self) -> None:
        if self._focus_programmatic or not self.focus_supported:
            return
        cam = self.video_var.get().strip()
        is_auto = bool(self.focus_auto_var.get())
        if is_auto:
            val = int(self.focus_val_var.get())
            self.focus_readout_var.set(f"{val} (AUTO)")
            self._enqueue_uvc_focus_write(cam, val, auto=True)
            self._save_config()
            return

        # Switching Auto -> Manual: read live hardware AF distance first so focus locks cleanly in place
        def lock_current() -> None:
            st = get_camera_focus(cam) if HAS_UVC else None
            val = st.value if (st and st.supported) else int(self.focus_val_var.get())
            val = max(self.focus_min, min(self.focus_max, val))
            set_camera_focus(cam, val, auto=False)

            def sync_ui() -> None:
                self._focus_programmatic = True
                try:
                    self.focus_val_var.set(val)
                finally:
                    self._focus_programmatic = False
                self.focus_readout_var.set(f"{val} (MANUAL)")
                self._save_config()

            self.root.after(0, sync_ui)

        threading.Thread(target=lock_current, daemon=True).start()

    def _on_focus_slider_moved(self, raw_val: str) -> None:
        if self._focus_programmatic or not self.focus_supported:
            return
        try:
            val = int(round(float(raw_val)))
        except Exception:
            return
        val = max(self.focus_min, min(self.focus_max, val))

        if self.focus_auto_var.get():
            self._focus_programmatic = True
            try:
                self.focus_auto_var.set(False)
            finally:
                self._focus_programmatic = False
        self.focus_readout_var.set(f"{val} (MANUAL)")

        if self._focus_debounce_after_id is not None:
            try:
                self.root.after_cancel(self._focus_debounce_after_id)
            except Exception:
                pass
        cam = self.video_var.get().strip()
        self._focus_debounce_after_id = self.root.after(
            35,
            lambda c=cam, v=val: self._commit_manual_focus(c, v),
        )

    def _commit_manual_focus(self, cam: str, val: int) -> None:
        self._focus_debounce_after_id = None
        self._enqueue_uvc_focus_write(cam, val, auto=False)
        self._save_config()

    def _nudge_manual_focus(self, delta: int) -> None:
        if not self.focus_supported:
            return
        val = max(self.focus_min, min(self.focus_max, int(self.focus_val_var.get()) + delta))
        self._focus_programmatic = True
        try:
            self.focus_auto_var.set(False)
            self.focus_val_var.set(val)
        finally:
            self._focus_programmatic = False
        self.focus_readout_var.set(f"{val} (MANUAL)")
        self._enqueue_uvc_focus_write(self.video_var.get().strip(), val, auto=False)
        self._save_config()

    def _update_zoom_button_ui(self) -> None:
        if self.focus_zoom_active:
            self.zoom_btn.configure(
                text="✕ Exit 1:1 Focus Zoom",
                bg="#d97706",
                activebackground="#f59e0b",
            )
        else:
            self.zoom_btn.configure(
                text="1:1 Focus Zoom (Eyes)",
                bg="#1d4ed8",
                activebackground="#2563eb",
            )

    def _toggle_focus_zoom(self) -> None:
        if self.mode not in ("idle", "preview"):
            return
        if not self._validate_ready():
            return

        self.focus_zoom_active = not self.focus_zoom_active
        self._update_zoom_button_ui()

        if self.mode == "idle":
            if self.focus_zoom_active:
                self._start_preview_process()
            return

        # Restart live preview cleanly with USB 3.0 UVC settle time
        self.zoom_btn.configure(state="disabled")
        self.mode = "transitioning"
        self.user_requested_stop = True
        self.gdi_renderer.stop_session()
        cam_mode = self._get_selected_mode()
        settle_sec = 0.9 if (cam_mode.fmt_kind == "pixel_format" and cam_mode.width >= 2560) else 0.45

        def restart_worker() -> None:
            self._terminate_ffmpeg_blocking()
            time.sleep(settle_sec)

            def relaunch() -> None:
                self.zoom_btn.configure(state="normal")
                if self.mode == "transitioning":
                    self.mode = "idle"
                    self._start_preview_process()

            self.root.after(0, relaunch)

        threading.Thread(target=restart_worker, daemon=True).start()

    def _update_stop_btn_label(self) -> None:
        cfg = AUDIO_FORMAT_PRESETS.get(self.audio_fmt_var.get(), AUDIO_FORMAT_PRESETS[DEFAULT_AUDIO_FORMAT])
        ext_tag = cfg["ext"].lstrip(".").upper()
        self.stop_btn.configure(text=f"■ STOP & SAVE {ext_tag}")

    def _on_microphone_changed(self) -> None:
        self._save_config()
        self._start_audio_monitor_async()

    def _on_mono_source_changed(self) -> None:
        self._save_config()
        if self.audio_engine is not None:
            msrc = MONO_SOURCE_OPTIONS.get(self.mono_src_var.get(), "auto")
            self.audio_engine.set_mono_source(msrc)

    def _clear_audio_clip_latch(self) -> None:
        if self.audio_engine is not None:
            self.audio_engine.clear_clip_latch()

    def _open_windows_mic_settings(self) -> None:
        if sys.platform == "win32":
            try:
                subprocess.Popen(["control.exe", "mmsys.cpl,,1"], creationflags=CREATE_NO_WINDOW)
            except Exception:
                pass

    def _master_existing_file_dialog(self) -> None:
        """Non-destructively apply pure transparent loudness leveling to an existing recording."""
        if not HAS_MASTERING or not self.ffmpeg_bin:
            messagebox.showwarning("Unavailable", "FFmpeg or audio_mastering module is not available.")
            return
        if self.mode != "idle":
            messagebox.showinfo("Recorder Busy", "Stop preview or recording before leveling an existing file.")
            return
        preset = self.voice_master_var.get()
        if not VOICE_MASTER_PRESETS.get(preset, {}).get("enabled"):
            messagebox.showinfo(
                "Select an Auto-Level Preset",
                "Auto-Level is currently set to 'Off (Raw Unprocessed)'.\n\n"
                "Choose 'YouTube Loudness (-14 LUFS)' or 'Podcast (-13 LUFS)' first.",
            )
            return

        picked = filedialog.askopenfilename(
            title="Select Recording to Loudness-Level (Non-Destructive)",
            initialdir=self.outdir_var.get(),
            filetypes=[
                ("Video & Audio Recordings", "*.mp4 *.mov *.mkv *.wav"),
                ("All Files", "*.*"),
            ],
        )
        if not picked:
            return

        in_path = Path(picked)
        self.mode = "remuxing"
        self._set_buttons_for_active(True)
        self.stop_btn.configure(state="disabled")
        self.status_var.set(
            f"Leveling '{in_path.name}' ({VOICE_MASTER_PRESETS[preset]['short']} — zero EQ, zero video re-encoding)..."
        )

        def worker() -> None:
            out_path, mres = master_existing_media_file(
                self.ffmpeg_bin, self.ffprobe_bin, in_path, preset,
            )

            def finish() -> None:
                self.mode = "idle"
                self._set_buttons_for_active(False)
                if mres.applied and out_path is not None:
                    sz_mb = out_path.stat().st_size / (1024 * 1024)
                    self.status_var.set(
                        f"Leveled: {out_path.name} ({sz_mb:.1f} MB) | "
                        f"{mres.output_lufs:.1f} LUFS · TP {mres.output_tp_dbtp:+.1f} dBTP · "
                        f"Pure Gain {mres.gain_db:+.1f} dB ({mres.elapsed_sec:.1f}s)"
                    )
                    messagebox.showinfo(
                        "Loudness Leveling Complete",
                        f"Saved non-destructive leveled file:\n{out_path}\n\n"
                        f"Preset: {preset}\n"
                        f"Loudness: {mres.output_lufs:.1f} LUFS (YouTube target: -14.0)\n"
                        f"True Peak: {mres.output_tp_dbtp:+.1f} dBTP (0 clips)\n"
                        f"Pure Linear Gain Applied: {mres.gain_db:+.1f} dB\n"
                        f"Elapsed: {mres.elapsed_sec:.1f}s",
                    )
                else:
                    self.status_var.set(f"Leveling failed: {mres.error_msg}")
                    messagebox.showerror("Leveling Failed", f"Could not level '{in_path.name}':\n\n{mres.error_msg}")

            self.root.after(0, finish)

        threading.Thread(target=worker, daemon=True).start()

    def _start_audio_monitor_async(self) -> None:
        if self.audio_engine is None:
            self.audio_info_var.set("WASAPI unavailable — DirectShow 48 kHz lossless mono fallback active")
            return
        if self.mode in ("recording", "countdown"):
            return
        mic = self.audio_var.get().strip()
        msrc = MONO_SOURCE_OPTIONS.get(self.mono_src_var.get(), "auto")
        if not mic or mic == "None (Video Only)":
            threading.Thread(target=self.audio_engine.stop_monitoring, daemon=True).start()
            self.audio_info_var.set("Audio disabled (Video Only)")
            return
        self.audio_info_var.set(f"Opening WASAPI RAW mono monitor for '{mic}'...")

        def worker() -> None:
            self.audio_engine.start_monitoring(mic, msrc)

        threading.Thread(target=worker, daemon=True).start()

    def _audio_meter_tick(self) -> None:
        """Repaint live studio dBFS Peak/RMS bar meter and hardware telemetry (~25 fps)."""
        try:
            self._render_audio_meter()
        except Exception:
            pass
        self.root.after(40, self._audio_meter_tick)

    def _render_audio_meter(self) -> None:
        mic = self.audio_var.get().strip()
        if not mic or mic == "None (Video Only)":
            self.audio_info_var.set("Audio disabled (Video Only)")
            self.clip_badge.configure(text=" OFF ", bg="#1f2937", fg="#9ca3af")
            self.meter_canvas.delete("all")
            return

        if self.audio_engine is None:
            self.audio_info_var.set("DirectShow Lossless Mono fallback (WASAPI unavailable)")
            self.clip_badge.configure(text=" DSHOW ", bg="#1e3a5f", fg="#93c5fd")
            return

        snap = self.audio_engine.get_meter_snapshot()
        if not snap.active:
            if snap.error_msg:
                self.audio_info_var.set(f"WASAPI fallback ({snap.error_msg}) — DirectShow lossless mono will be used")
                self.clip_badge.configure(text=" FALLBACK ", bg="#78350f", fg="#fde68a")
            return

        # Telemetry line (always updated even while minimized/offscreen)
        if snap.is_virtual_device:
            raw_tag = "WASAPI Anti-Click (500ms)"
        elif snap.is_raw_mode:
            raw_tag = "WASAPI RAW"
        else:
            raw_tag = "WASAPI"
        sr_khz = f"{snap.sample_rate / 1000.0:.1f}".rstrip("0").rstrip(".")
        ch_tag = "Native Mono" if snap.hw_channels == 1 else f"{snap.hw_channels}ch→Mono"
        bits_tag = f"{snap.hw_valid_bits}-bit" if snap.is_virtual_device else f"{snap.hw_valid_bits}-bit ADC"
        gain_pct = int(round(snap.gain_scalar * 100.0))
        pk_str = f"{snap.peak_dbfs:5.1f}" if snap.peak_dbfs > -99.0 else " -inf"
        rms_str = f"{snap.rms_dbfs:5.1f}" if snap.rms_dbfs > -99.0 else " -inf"
        rec_tag = "● REC  " if snap.recording else ""
        glitch_str = f"  |  ⚠ {snap.glitch_count} dropout(s)" if snap.glitch_count > 0 else ""

        self.audio_info_var.set(
            f"{rec_tag}{raw_tag} · {sr_khz} kHz · {bits_tag} · {ch_tag} · "
            f"Gain {gain_pct}% ({snap.gain_db:+.1f} dB)  |  Peak: {pk_str} dBFS  |  RMS: {rms_str} dBFS{glitch_str}"
        )

        # Status badge (Mute / Clip / Silence / OK)
        if snap.is_muted:
            self.clip_badge.configure(text=" MUTED! ", bg="#c2410c", fg="#fff7ed")
        elif snap.clip_latched:
            self.clip_badge.configure(text=f" CLIP ({snap.clipped_samples}) ", bg="#dc2626", fg="#ffffff")
        elif snap.silence_seconds >= 3.0:
            self.clip_badge.configure(text=" NO SIGNAL ", bg="#78350f", fg="#fde68a")
        else:
            self.clip_badge.configure(text=" OK · MONO ", bg="#14532d", fg="#86efac")

        c = self.meter_canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 20 or h < 6:
            return
        c.delete("all")

        min_db = -60.0
        max_db = 0.0

        def db_to_x(db_val: float) -> int:
            frac = (max(min_db, min(max_db, db_val)) - min_db) / (max_db - min_db)
            return int(round(frac * w))

        # Background zone bands (subtle dark reference zones)
        x_y = db_to_x(-12.0)
        x_r = db_to_x(-3.0)
        c.create_rectangle(0, 0, x_y, h, fill="#0b1510", outline="")
        c.create_rectangle(x_y, 0, x_r, h, fill="#19160a", outline="")
        c.create_rectangle(x_r, 0, w, h, fill="#1c0b0d", outline="")

        # Draw Peak bar (full height inner strip) + RMS core overlay in broadcast color zones
        def draw_zoned_bar(level_db: float, y0: int, y1: int, green: str, yellow: str, red: str) -> None:
            x_end = db_to_x(level_db)
            if x_end <= 0:
                return
            g_end = min(x_end, x_y)
            if g_end > 0:
                c.create_rectangle(0, y0, g_end, y1, fill=green, outline="")
            if x_end > x_y:
                y_end = min(x_end, x_r)
                c.create_rectangle(x_y, y0, y_end, y1, fill=yellow, outline="")
            if x_end > x_r:
                c.create_rectangle(x_r, y0, x_end, y1, fill=red, outline="")

        draw_zoned_bar(snap.peak_dbfs, 2, h - 2, "#22c55e", "#eab308", "#ef4444")
        draw_zoned_bar(snap.rms_dbfs, 5, h - 5, "#15803d", "#ca8a04", "#b91c1c")

        # Peak hold line
        if snap.peak_hold_dbfs > min_db + 0.5:
            xh = db_to_x(snap.peak_hold_dbfs)
            hold_col = "#fca5a5" if snap.peak_hold_dbfs >= -3.0 else "#f8fafc"
            c.create_rectangle(max(0, xh - 1), 1, min(w, xh + 1), h - 1, fill=hold_col, outline="")

        # Subtle dBFS scale tick marks
        for tick_db in (-48, -36, -24, -18, -12, -6, -3):
            xt = db_to_x(float(tick_db))
            c.create_line(xt, 0, xt, h, fill="#1f2430")
            if w >= 520:
                c.create_text(xt + 2, h - 2, text=str(tick_db), anchor="sw", fill="#64748b", font=("Consolas", 7))

    def _apply_scanned_modes(self, modes: list[CameraMode], raw_report: str) -> None:
        if raw_report:
            self.last_raw_modes_report = raw_report
        self.camera_modes = modes if modes else list(FALLBACK_KIYO_MODES)
        self.modes_by_label = {m.label: m for m in self.camera_modes}
        labels = [m.label for m in self.camera_modes]
        self.mode_cb["values"] = labels

        saved_mode = self.config_data.get("camera_mode", "")
        if saved_mode in self.modes_by_label:
            self.mode_var.set(saved_mode)
        else:
            self.mode_var.set(labels[0])

    def _probe_selected_camera_async(self) -> None:
        if not self.ffmpeg_bin or self.mode != "idle":
            return
        cam = self.video_var.get().strip()
        if not cam:
            return
        self.status_var.set(f"Scanning DirectShow USB hardware modes for '{cam}'...")

        def worker() -> None:
            modes, raw_report = self._query_camera_modes_sync(cam, self.alt_device_map)
            usb_info = (
                probe_usb_speed_from_alt_name(self.alt_device_map.get(cam, ""))
                if HAS_UVC
                else None
            )
            focus_state = get_camera_focus(cam) if HAS_UVC else None

            def done() -> None:
                self._apply_scanned_modes(modes, raw_report)
                self._apply_usb_speed_badge(usb_info)
                self._apply_focus_state(focus_state, restore_saved_manual=False)
                count_msg = f"Found {len(modes)} hardware modes" if modes else "Using standard 4K UVC presets"
                self.status_var.set(f"{count_msg} for '{cam}' — Top mode: {self.mode_var.get()}")

            self.root.after(0, done)

        threading.Thread(target=worker, daemon=True).start()

    def _open_camera_uvc_dialog(self) -> None:
        """Open Windows native DirectShow UVC Exposure / Camera Control property dialog."""
        if not self._validate_ready():
            return
        if self.mode not in ("idle", "preview"):
            messagebox.showinfo("Recorder Busy", "Stop recording before opening Camera Exposure settings.")
            return

        was_previewing = (self.mode == "preview")
        cam = self.video_var.get().strip()
        cam_mode = self._get_selected_mode()
        self.status_var.set(
            f"Opening Windows UVC dialog for '{cam}' — uncheck Low-Light/Auto Exposure & set Exposure <= -6 (1/64s) for 60fps..."
        )
        self.uvc_btn.configure(state="disabled")
        if was_previewing:
            self.mode = "transitioning"
            self.user_requested_stop = True
            self.gdi_renderer.stop_session()

        def worker() -> None:
            if was_previewing:
                self._terminate_ffmpeg_blocking()
                time.sleep(0.8)
            cmd = [
                self.ffmpeg_bin,
                "-hide_banner",
                "-loglevel", "error",
                "-f", "dshow",
                "-show_video_device_dialog", "true",
            ]
            if cam_mode.fmt_kind == "pixel_format":
                cmd += ["-pixel_format", cam_mode.fmt_val]
            elif cam_mode.fmt_kind == "vcodec":
                cmd += ["-vcodec", cam_mode.fmt_val]
            cmd += [
                "-video_size", cam_mode.resolution,
                "-framerate", str(cam_mode.nominal_fps),
                "-i", f"video={cam}",
                "-frames:v", "1",
                "-f", "null", "-",
            ]
            try:
                subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                pass
            new_focus = get_camera_focus(cam) if HAS_UVC else None

            def after_dialog() -> None:
                self.uvc_btn.configure(state="normal")
                if self.mode == "transitioning":
                    self.mode = "idle"
                self._apply_focus_state(new_focus, restore_saved_manual=False)
                self.status_var.set("Camera UVC Exposure settings applied.")
                if was_previewing and self.mode == "idle":
                    self._toggle_preview()

            self.root.after(0, after_dialog)

        threading.Thread(target=worker, daemon=True).start()

    def _populate_device_combos(self, videos: list[str], audios: list[str]) -> None:
        merged_audios = list(audios)
        if HAS_WASAPI:
            try:
                for wdev in list_wasapi_capture_devices():
                    if wdev.friendly_name and wdev.friendly_name not in merged_audios:
                        merged_audios.append(wdev.friendly_name)
            except Exception:
                pass

        self.video_cb["values"] = videos
        audio_opts = merged_audios + ["None (Video Only)"]
        self.audio_cb["values"] = audio_opts

        if self.video_var.get() not in videos:
            kiyo = next((v for v in videos if "kiyo" in v.lower() or "razer" in v.lower()), None)
            self.video_var.set(kiyo or (videos[0] if videos else ""))

        if self.audio_var.get() not in audio_opts:
            rode = next(
                (a for a in merged_audios if "rode" in a.lower() or "røde" in a.lower() or "nt1" in a.lower() or "nt-" in a.lower()),
                None,
            )
            self.audio_var.set(rode or (audio_opts[0] if audio_opts else "None (Video Only)"))

    def _refresh_devices(self) -> None:
        if not self.ffmpeg_bin:
            messagebox.showwarning("FFmpeg Missing", "Please install FFmpeg (winget install Gyan.FFmpeg) or locate ffmpeg.exe.")
            return
        videos, audios, alt_map = self._query_dshow_devices()
        self.alt_device_map = alt_map
        self._populate_device_combos(videos, audios)
        self._start_audio_monitor_async()
        self._probe_selected_camera_async()

    def _show_raw_modes_dialog(self) -> None:
        cam = self.video_var.get().strip() or "Camera"
        if not self.last_raw_modes_report and self.ffmpeg_bin and self.mode == "idle":
            _, raw_report = self._query_camera_modes_sync(cam, self.alt_device_map)
            self.last_raw_modes_report = raw_report

        lines = [
            ln.split("]", 1)[-1].strip()
            for ln in self.last_raw_modes_report.splitlines()
            if ("pixel_format=" in ln or "vcodec=" in ln or "Pin " in ln)
        ]
        report = "\n".join(lines) if lines else (self.last_raw_modes_report or "No raw mode data available yet.")

        win = tk.Toplevel(self.root)
        win.title(f"Raw DirectShow USB Modes — {cam}")
        win.geometry("720x500")
        txt = scrolledtext.ScrolledText(win, bg="#111318", fg="#e5e7eb", font=("Consolas", 10))
        txt.pack(fill="both", expand=True, padx=10, pady=10)
        txt.insert(
            "1.0",
            f"DirectShow modes reported by {cam}:\n"
            f"Note on Razer Kiyo Pro Ultra 60fps:\n"
            f" • Hardware supports 60fps ONLY at 1920x1080 and 1280x720 (4K & 1440p cap at 30fps).\n"
            f" • For true 60fps at 1080p, HDR must be OFF (in camera memory) and Shutter Speed must be <= 1/60s.\n"
            f"{'-' * 86}\n{report}\n",
        )
        txt.configure(state="disabled")

    def _browse_ffmpeg(self) -> None:
        path = filedialog.askopenfilename(
            title="Select ffmpeg.exe",
            filetypes=[("FFmpeg Executable", "ffmpeg.exe"), ("All Files", "*.*")],
        )
        if path:
            self.ffmpeg_bin = path
            self.ffprobe_bin = find_ffprobe(path)
            self._save_config()
            self._initialize_backends()

    def _browse_outdir(self) -> None:
        folder = filedialog.askdirectory(title="Select Recording Output Folder", initialdir=self.outdir_var.get())
        if folder:
            self.outdir_var.set(folder)
            self._save_config()

    def _open_outdir(self) -> None:
        out = Path(self.outdir_var.get())
        out.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(out))

    def _get_selected_mode(self) -> CameraMode:
        return self.modes_by_label.get(self.mode_var.get(), self.camera_modes[0])

    # ------------------------------------------------------------------
    # Zero-Lag Preview & Recording Pipeline
    # ------------------------------------------------------------------
    def _toggle_preview(self) -> None:
        if self.mode == "preview":
            self._stop_active_process()
            return
        if self.mode != "idle":
            return
        if not self._validate_ready():
            return
        self._start_preview_process()

    def _start_preview_process(self) -> None:
        self._save_config()
        cam_mode = self._get_selected_mode()
        cam = self.video_var.get().strip()
        raw_chain = build_dshow_attempt_chain(
            cam_mode,
            cam,
            "",
            include_audio=False,
            alt_map=self.alt_device_map,
            low_latency_preview_only=True,
        )
        vf_str = build_preview_video_filter(cam_mode, self.focus_zoom_active)

        cmds: list[tuple[str, list[str]]] = []
        for desc, in_args, _is_dual in raw_chain:
            # 1:1 native FPS passthrough (no vf_fps frame-holding, no VSYNC_CFR buffering!)
            cmd = [
                self.ffmpeg_bin,
                "-hide_banner",
                "-loglevel", "warning",
                "-stats",
                *in_args,
                "-vf", vf_str,
                "-fps_mode:v", "passthrough",
                "-flush_packets", "1",
                "-f", "rawvideo",
                "-pix_fmt", "bgr0",
                "pipe:1",
            ]
            cmds.append((desc, cmd))

        self._start_attempt_sequence(cmds, target_mode="preview", expect_preview_pipe=True)

    def _initiate_recording(self, test_duration_sec: int | None = None) -> None:
        if self.mode not in ("idle", "preview"):
            return
        if not self._validate_ready():
            return

        mic = self.audio_var.get().strip()
        has_audio = mic not in ("", "None (Video Only)")
        if has_audio and self.audio_engine is not None:
            snap = self.audio_engine.get_meter_snapshot()
            if snap.active and snap.is_muted:
                proceed = messagebox.askyesno(
                    "Microphone Muted in Windows",
                    f"Windows reports that '{mic}' is currently MUTED.\n\n"
                    f"Click No to cancel and unmute it (via 'Mic Gain...'),\n"
                    f"or Yes to record anyway.",
                )
                if not proceed:
                    return

        self._save_config()

        if self.focus_zoom_active:
            self.focus_zoom_active = False
            self._update_zoom_button_ui()

        countdown_str = self.countdown_var.get()
        m = re.match(r"(\d+)s", countdown_str)
        countdown_sec = int(m.group(1)) if (m and test_duration_sec is None) else 0

        def proceed_after_preview_closed() -> None:
            if countdown_sec > 0:
                self.mode = "countdown"
                self.countdown_cancel = False
                self._set_buttons_for_active(True)
                self._tick_countdown(countdown_sec, test_duration_sec)
            else:
                self._start_recording_process(test_duration_sec)

        if self.mode == "preview":
            # Non-blocking USB 3.0 UVC handoff: cleanly close preview & let the
            # xHCI SuperSpeed endpoint settle before reopening at 4K NV12 (300 MB/s).
            self.mode = "transitioning"
            self.user_requested_stop = True
            self.gdi_renderer.stop_session()
            self._set_buttons_for_active(True)
            self.stop_btn.configure(state="disabled")
            cam_mode = self._get_selected_mode()
            settle_sec = 1.2 if (cam_mode.fmt_kind == "pixel_format" and cam_mode.width >= 2560) else 0.7
            self._show_overlay_message("Handing off USB 3.0 camera to recorder...", fg="#93c5fd")
            self.status_var.set("Closing preview & letting USB 3.0 UVC endpoint settle...")

            def handoff_worker() -> None:
                self._terminate_ffmpeg_blocking()
                time.sleep(settle_sec)
                self.root.after(0, proceed_after_preview_closed)

            threading.Thread(target=handoff_worker, daemon=True).start()
        else:
            proceed_after_preview_closed()

    def _tick_countdown(self, remaining: int, test_duration_sec: int | None) -> None:
        if self.countdown_cancel or self.mode != "countdown":
            self.mode = "idle"
            self._set_buttons_for_active(False)
            self._show_overlay_message("Countdown cancelled.")
            self.status_var.set("Countdown cancelled.")
            return

        if remaining <= 0:
            self._start_recording_process(test_duration_sec)
            return

        self._show_overlay_message(f"Starting in {remaining}...", fg="#f87171", font=("Segoe UI Bold", 32))
        self.status_var.set(f"Recording starts in {remaining}s... (Click STOP to cancel)")
        self.root.after(1000, lambda: self._tick_countdown(remaining - 1, test_duration_sec))

    def _abort_wasapi_temp_recording(self) -> None:
        """Stop any in-progress WASAPI capture and remove its temp raw WAV file."""
        if self.active_using_wasapi and self.audio_engine is not None:
            try:
                take = self.audio_engine.stop_recording()
                if take and take.raw_wav_path.is_file():
                    take.raw_wav_path.unlink(missing_ok=True)
            except Exception:
                pass
        if self.active_raw_wav_path and self.active_raw_wav_path.is_file():
            try:
                self.active_raw_wav_path.unlink(missing_ok=True)
            except Exception:
                pass
        self.active_using_wasapi = False

    def _start_recording_process(self, test_duration_sec: int | None) -> None:
        out_dir = Path(self.outdir_var.get())
        out_dir.mkdir(parents=True, exist_ok=True)

        audio_fmt_cfg = AUDIO_FORMAT_PRESETS.get(
            self.audio_fmt_var.get(), AUDIO_FORMAT_PRESETS[DEFAULT_AUDIO_FORMAT]
        )
        mono_src_key = MONO_SOURCE_OPTIONS.get(self.mono_src_var.get(), "auto")
        save_master_wav = bool(self.save_wav_var.get()) and (test_duration_sec is None)

        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        prefix = "SyncTest" if test_duration_sec else "Rec4K"
        out_ext = audio_fmt_cfg["ext"]

        self.active_audio_preset = audio_fmt_cfg
        self.active_voice_master_preset = self.voice_master_var.get()
        self.active_save_master_wav = save_master_wav
        self.active_mkv_path = out_dir / f"{prefix}_{stamp}.video.mkv"
        self.active_raw_wav_path = out_dir / f"{prefix}_{stamp}.raw_audio.wav"
        self.active_synced_wav_path = out_dir / f"{prefix}_{stamp}.synced_audio.wav"
        self.active_mastered_wav_path = out_dir / f"{prefix}_{stamp}.mastered_audio.wav"
        self.active_master_wav_path = (out_dir / f"{prefix}_{stamp}.wav") if save_master_wav else None
        self.active_raw_backup_wav_path = (out_dir / f"{prefix}_{stamp}_raw.wav") if save_master_wav else None
        self.active_final_path = out_dir / f"{prefix}_{stamp}{out_ext}"
        self.active_video_start_utc = None
        self._parsing_input0 = False
        self.auto_stop_after_sec = test_duration_sec
        self.open_after_remux = bool(test_duration_sec)

        cam_mode = self._get_selected_mode()
        codec_key = self.encoders_map.get(self.enc_var.get(), "libx264")
        preset_cfg = QUALITY_PRESETS[self.qual_var.get()]
        in_pix = cam_mode.fmt_val if cam_mode.fmt_kind == "pixel_format" else ""
        enc_flags = build_video_encoder_flags(codec_key, preset_cfg, cam_mode.nominal_fps, input_pix_fmt=in_pix)

        try:
            delay_ms = int(self.delay_var.get())
        except Exception:
            delay_ms = 0
        self.active_audio_delay_ms = delay_ms

        cam = self.video_var.get().strip()
        mic = self.audio_var.get().strip()
        has_audio = mic not in ("", "None (Video Only)")
        self.active_has_audio = has_audio
        want_preview = bool(self.live_prev_var.get())
        pad_cfr = bool(self.cfr_pad_var.get())

        # Prefer native Win32 WASAPI RAW lossless mono capture (24-bit/32f, native rate, zero APOs)
        use_wasapi = False
        if has_audio and self.audio_engine is not None:
            self.audio_engine.set_mono_source(mono_src_key)
            if not self.audio_engine.is_monitoring_device(mic):
                self.audio_engine.start_monitoring(mic, mono_src_key)
            if self.audio_engine.is_monitoring_device(mic):
                use_wasapi = self.audio_engine.start_recording(
                    self.active_raw_wav_path,
                    is_float=bool(audio_fmt_cfg["is_float"]),
                )
        self.active_using_wasapi = use_wasapi

        raw_chain = build_dshow_attempt_chain(
            cam_mode,
            cam,
            mic,
            include_audio=(has_audio and not use_wasapi),
            alt_map=self.alt_device_map,
            low_latency_preview_only=False,
            wallclock_video_only=use_wasapi,
        )

        cmds: list[tuple[str, list[str]]] = []
        for desc, in_args, is_dual in raw_chain:
            cmd = [self.ffmpeg_bin, "-y", "-hide_banner", *in_args]
            if test_duration_sec:
                cmd += ["-t", str(test_duration_sec)]

            filters: list[str] = []
            rec_vf, video_map = build_recording_video_filter(cam_mode, want_preview)
            filters.append(rec_vf)

            dshow_audio = has_audio and not use_wasapi
            if dshow_audio:
                audio_in_ref = "1:a" if is_dual else "0:a"
                af_chain = build_audio_filter(delay_ms, mono_src_key)
                filters.append(f"[{audio_in_ref}]{af_chain}[a_out]")

            if filters:
                cmd += ["-filter_complex", ";".join(filters)]

            cmd += ["-map", video_map]
            if dshow_audio:
                cmd += ["-map", "[a_out]"]

            cmd += [*enc_flags]
            if pad_cfr:
                cmd += ["-fps_mode:v", "cfr", "-r", str(cam_mode.nominal_fps)]
            else:
                cmd += ["-fps_mode:v", "vfr"]

            if dshow_audio:
                # Lossless single-channel mono fallback (never lossy AAC, never stereo)
                ds_codec = audio_fmt_cfg["dshow_codec"]
                cmd += ["-c:a", ds_codec, "-ac", "1"]
                if ds_codec == "flac":
                    cmd += ["-compression_level", "5"]
            else:
                # Video-only MKV needs zero mux interleave holdback so preview pipe stays instant
                cmd += ["-max_interleave_delta", "0", "-muxdelay", "0", "-muxpreload", "0"]

            cmd.append(str(self.active_mkv_path))

            if want_preview:
                cmd += [
                    "-map", "[v_out]",
                    "-fps_mode:v", "passthrough",
                    "-flush_packets", "1",
                    "-f", "rawvideo",
                    "-pix_fmt", "bgr0",
                    "pipe:1",
                ]

            cmds.append((desc, cmd))

        if not want_preview:
            self._show_overlay_message("● Recording (Viewfinder hidden)", fg="#f87171", font=("Segoe UI Semibold", 14))

        self._start_attempt_sequence(cmds, target_mode="recording", expect_preview_pipe=want_preview)

    def _start_attempt_sequence(
        self,
        cmds: list[tuple[str, list[str]]],
        target_mode: str,
        expect_preview_pipe: bool,
    ) -> None:
        self.user_requested_stop = False
        self.pending_attempts = cmds
        self.pending_attempt_idx = 0
        self.pending_target_mode = target_mode
        self.pending_expect_pipe = expect_preview_pipe
        self._launch_current_attempt()

    def _launch_current_attempt(self) -> None:
        desc, cmd = self.pending_attempts[self.pending_attempt_idx]
        target_mode = self.pending_target_mode
        expect_pipe = self.pending_expect_pipe

        self.stderr_tail.clear()
        self.active_video_start_utc = None
        self._parsing_input0 = False
        self.mode = target_mode
        self._set_buttons_for_active(target_mode == "recording")
        if target_mode == "preview":
            self.preview_btn.configure(text="Stop Preview")

        if expect_pipe:
            pw, ph = (REC_PREVIEW_W, REC_PREVIEW_H) if target_mode == "recording" else (PREVIEW_W, PREVIEW_H)
            self._prepare_surface_for_live_video(width=pw, height=ph)

        if self.pending_attempt_idx == 0:
            self.status_var.set(f"Opening DirectShow (Zero-Lag GDI): {desc}...")
        else:
            self.status_var.set(
                f"Negotiating USB fallback ({self.pending_attempt_idx + 1}/{len(self.pending_attempts)}): {desc}..."
            )

        self.proc_launch_ts = time.time()
        self.record_start_ts = self.proc_launch_ts

        try:
            self.ff_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE if expect_pipe else subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:
            self._abort_wasapi_temp_recording()
            self.mode = "idle"
            self._set_buttons_for_active(False)
            self._show_overlay_message("Preview Idle — Click 'Toggle Preview' or 'Start Recording'")
            messagebox.showerror("Launch Failed", f"Could not start FFmpeg:\n{exc}")
            return

        if expect_pipe and self.ff_proc.stdout is not None:
            pw, ph = (REC_PREVIEW_W, REC_PREVIEW_H) if target_mode == "recording" else (PREVIEW_W, PREVIEW_H)
            threading.Thread(
                target=self._stdout_frame_reader,
                args=(self.ff_proc, pw * ph * BYTES_PER_PIXEL),
                daemon=True,
            ).start()

        threading.Thread(
            target=self._stderr_monitor,
            args=(self.ff_proc, target_mode),
            daemon=True,
        ).start()

    def _stdout_frame_reader(self, proc: subprocess.Popen, frame_len: int = FRAME_BYTES) -> None:
        """
        Zero-copy C `FileIO.readinto` loop directly into pre-allocated ctypes
        triple buffers (~1.0-1.6ms pipe latency, 0 Python heap allocations).
        """
        stream = proc.stdout
        if stream is None:
            return
        renderer = self.gdi_renderer
        try:
            while proc.poll() is None:
                mv = renderer.get_write_memoryview()
                got = 0
                while got < frame_len:
                    n = stream.readinto(mv[got:frame_len])
                    if not n:
                        return
                    got += n
                renderer.publish_written_frame()
        except Exception:
            pass

    def _fallback_ui_frame_tick(self) -> None:
        """Used only on non-Win32 platforms where Win32 GDI is unavailable."""
        t0 = time.perf_counter()
        if self.mode in ("preview", "recording"):
            frame_pkg = self.gdi_renderer.get_latest_bytes_fallback()
            if frame_pkg is not None and HAS_PIL:
                raw, fw, fh = frame_pkg
                try:
                    img = Image.frombuffer("RGBA", (fw, fh), raw, "raw", "BGRA", 0, 1)
                    photo = ImageTk.PhotoImage(image=img)
                    self.current_photo = photo
                    self.overlay_label.configure(image=photo, text="")
                    self.overlay_label.place(relx=0.5, rely=0.5, anchor="center")
                except Exception:
                    pass
        spent_ms = int((time.perf_counter() - t0) * 1000)
        self.root.after(max(1, 16 - spent_ms), self._fallback_ui_frame_tick)

    def _stderr_monitor(self, proc: subprocess.Popen, launched_mode: str) -> None:
        stream = proc.stderr
        if stream is None:
            return
        accum = ""
        try:
            while True:
                ch = stream.read(256)
                if not ch:
                    break
                text = ch.decode("utf-8", errors="replace")
                accum += text
                parts = re.split(r"[\r\n]+", accum)
                accum = parts[-1]
                for line in parts[:-1]:
                    clean = line.strip()
                    if not clean:
                        continue
                    # Capture exact UTC epoch start time of Input #0 (dshow video)
                    if launched_mode == "recording":
                        if clean.startswith("Input #0,"):
                            self._parsing_input0 = True
                        elif clean.startswith("Input #") or clean.startswith("Output #"):
                            self._parsing_input0 = False
                        elif self._parsing_input0 and self.active_video_start_utc is None and "start:" in clean:
                            m_st = re.search(r"start:\s*([\d.]+)", clean)
                            if m_st:
                                try:
                                    ts_val = float(m_st.group(1))
                                    if ts_val > 1_500_000_000.0:
                                        self.active_video_start_utc = ts_val
                                except Exception:
                                    pass

                    if "frame=" in clean and "fps=" in clean:
                        if self.mode in ("recording", "preview"):
                            self.root.after(0, lambda ln=clean: self._update_live_telemetry(ln))
                    else:
                        self.stderr_tail.append(clean)
                        if len(self.stderr_tail) > 25:
                            self.stderr_tail.pop(0)
        except Exception:
            pass

        rc = proc.wait()
        self.root.after(0, lambda: self._on_ffmpeg_exited(proc, launched_mode, rc))

    def _format_sensor_fps_hint(self, fps_val: float, target_fps: int, elapsed: float) -> str:
        if elapsed >= 2.5 and fps_val > 1.0 and fps_val < target_fps * 0.72 and not self.cfr_pad_var.get():
            return f" [⚠ Sensor at {fps_val:.0f}/{target_fps} fps: check Shutter/HDR for {target_fps}fps]"
        return ""

    def _update_live_telemetry(self, progress_line: str) -> None:
        if self.mode not in ("recording", "preview"):
            return
        elapsed = time.time() - self.record_start_ts
        fps_m = re.search(r"fps=\s*([\d.]+)", progress_line)
        br_m = re.search(r"bitrate=\s*([^\s]+)", progress_line)
        fps_s = fps_m.group(1) if fps_m else "--"
        fps_num = float(fps_s) if fps_m else 0.0
        vf_fps = self.gdi_renderer.measured_fps
        vf_str = f"{vf_fps:.1f} fps" if vf_fps > 0.5 else f"{fps_s} fps"
        cam_mode = self._get_selected_mode()
        hint = self._format_sensor_fps_hint(fps_num, cam_mode.nominal_fps, elapsed)

        if self.mode == "preview":
            zoom_part = ""
            if self.focus_zoom_active:
                mag = cam_mode.width / float(min(PREVIEW_W, cam_mode.width))
                zoom_part = f" | [1:1 PIXEL FOCUS ZOOM {mag:.1f}× — EYES]"
            self.status_var.set(
                f"Live Preview — {cam_mode.resolution} ({cam_mode.fmt_val.upper()}) | "
                f"Sensor: {fps_s}/{cam_mode.nominal_fps} fps | Viewfinder: {vf_str}{zoom_part}{hint}"
            )
            return

        el_i = int(elapsed)
        mm, ss = divmod(el_i, 60)
        hh, mm = divmod(mm, 60)
        br_s = br_m.group(1) if br_m else "--"
        delay_s = f"{self.delay_var.get():+d}ms"
        vf_part = f" | Viewfinder: {vf_str}" if self.live_prev_var.get() else ""
        if self.active_using_wasapi:
            aud_part = f" | WASAPI RAW {self.active_audio_preset['short']}"
        elif self.active_has_audio:
            aud_part = f" | DShow {self.active_audio_preset['short']}"
        else:
            aud_part = " | Video Only"
        self.status_var.set(
            f"● REC {hh:02d}:{mm:02d}:{ss:02d} | {cam_mode.resolution} @ {fps_s} fps{vf_part} | {br_s}{aud_part} | Sync: {delay_s}{hint}"
        )

    def _stop_active_process(self) -> None:
        self.user_requested_stop = True
        if self.mode == "countdown":
            self.countdown_cancel = True
            return
        if self.ff_proc is None:
            return
        self.status_var.set("Finalizing stream...")
        threading.Thread(target=self._terminate_ffmpeg_blocking, daemon=True).start()

    def _terminate_ffmpeg_blocking(self) -> None:
        proc = self.ff_proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
            proc.wait(timeout=5.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                pass

    def _on_ffmpeg_exited(self, proc: subprocess.Popen, launched_mode: str, returncode: int) -> None:
        if (self.ff_proc is not None and self.ff_proc is not proc) or self.mode in ("countdown", "transitioning"):
            return
        if self.ff_proc is proc:
            self.ff_proc = None

        err_blob = "\n".join(self.stderr_tail[-12:])
        ran_duration = time.time() - self.proc_launch_ts
        dshow_open_failed = (
            not self.user_requested_stop
            and returncode != 0
            and ran_duration < 4.0
            and (
                "Could not set video options" in err_blob
                or "Could not set audio" in err_blob
                or "Could not find audio" in err_blob
                or "Error opening input" in err_blob
                or "Option use_video_device_timestamps not found" in err_blob
                or "Unrecognized option" in err_blob
            )
        )

        if dshow_open_failed and (self.pending_attempt_idx + 1) < len(self.pending_attempts):
            self.pending_attempt_idx += 1
            self.root.after(120, self._launch_current_attempt)
            return

        self.preview_btn.configure(text="Toggle Preview")
        self._show_overlay_message("Preview Idle — Click 'Toggle Preview' or 'Start Recording'")

        if dshow_open_failed:
            self._abort_wasapi_temp_recording()
            self.mode = "idle"
            self._set_buttons_for_active(False)
            self.status_var.set("Camera open failed across fallbacks — checking device lock...")
            self._diagnose_and_report_failure(err_blob)
            return

        if launched_mode == "recording" and self.active_mkv_path and self.active_mkv_path.is_file() and self.active_mkv_path.stat().st_size > 1024:
            self.mode = "remuxing"
            ext_upper = self.active_audio_preset["ext"].lstrip(".").upper()
            self.status_var.set(
                f"Aligning lossless mono audio & saving {ext_upper} (zero video re-encoding)..."
            )
            job = {
                "mkv_path": self.active_mkv_path,
                "final_path": self.active_final_path,
                "synced_wav_path": self.active_synced_wav_path,
                "mastered_wav_path": self.active_mastered_wav_path,
                "master_wav_path": self.active_master_wav_path,
                "raw_backup_wav_path": self.active_raw_backup_wav_path,
                "using_wasapi": self.active_using_wasapi,
                "has_audio": self.active_has_audio,
                "audio_preset": dict(self.active_audio_preset),
                "voice_master_preset": self.active_voice_master_preset,
                "delay_ms": self.active_audio_delay_ms,
                "save_master_wav": self.active_save_master_wav,
                "video_start_utc": self.active_video_start_utc,
                "proc_launch_ts": self.proc_launch_ts,
                "auto_open": self.open_after_remux,
            }
            self.active_using_wasapi = False
            threading.Thread(
                target=self._remux_and_finalize,
                args=(job,),
                daemon=True,
            ).start()
        else:
            self._abort_wasapi_temp_recording()
            # Clean up empty/header-only stub if capture died before writing any video frames
            if launched_mode == "recording" and self.active_mkv_path and self.active_mkv_path.is_file():
                try:
                    if self.active_mkv_path.stat().st_size <= 1024:
                        self.active_mkv_path.unlink(missing_ok=True)
                except Exception:
                    pass
            self.mode = "idle"
            self._set_buttons_for_active(False)
            if launched_mode == "recording" and not self.user_requested_stop:
                self.status_var.set("Recording stopped unexpectedly (0 frames written — check USB 3.0 controller / Razer Synapse).")
            else:
                self.status_var.set("Idle.")

    def _diagnose_and_report_failure(self, err_blob: str) -> None:
        cam = self.video_var.get().strip()

        def worker() -> None:
            bare_ok = False
            if self.ffmpeg_bin and cam:
                try:
                    res = subprocess.run(
                        [
                            self.ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                            "-f", "dshow", "-i", f"video={cam}",
                            "-frames:v", "1", "-f", "null", "-",
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=4,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    bare_ok = (res.returncode == 0)
                except Exception:
                    bare_ok = False

            def show_msg() -> None:
                if not bare_ok:
                    self.status_var.set("Camera appears locked or blocked by Windows Privacy / Razer Synapse.")
                    messagebox.showwarning(
                        "Camera Locked or Blocked",
                        f"Windows DirectShow could not open '{cam}' even with default driver settings.\n\n"
                        f"Check these 3 quick items:\n"
                        f"1. Close Razer Synapse completely (check the Windows system tray icon) — Synapse's camera preview locks the UVC stream.\n"
                        f"2. Check Windows Settings → Privacy & security → Camera → ensure 'Camera access' and 'Let desktop apps access your camera' are ON.\n"
                        f"3. Unplug and replug the Kiyo into a rear motherboard USB 3.0+ port.\n\n"
                        f"FFmpeg output:\n{err_blob}",
                    )
                else:
                    self.status_var.set("Selected mode rejected — click 'Raw USB Table' or try another Verified Mode.")
                    messagebox.showwarning(
                        "USB Mode Rejected by Camera",
                        f"The camera is unlocked, but rejected the requested format/FPS.\n\n"
                        f"Try picking another entry in 'Verified Mode' or click 'Re-Scan Modes'.\n\n"
                        f"FFmpeg output:\n{err_blob}",
                    )

            self.root.after(0, show_msg)

        threading.Thread(target=worker, daemon=True).start()

    def _remux_and_finalize(self, job: dict) -> None:
        mkv_path: Path = job["mkv_path"]
        final_path: Path = job["final_path"]
        synced_wav_path: Path = job["synced_wav_path"]
        mastered_wav_path: Path = job["mastered_wav_path"]
        master_wav_path: Path | None = job["master_wav_path"]
        raw_backup_wav_path: Path | None = job["raw_backup_wav_path"]
        using_wasapi: bool = job["using_wasapi"]
        has_audio: bool = job["has_audio"]
        audio_preset: dict = job["audio_preset"]
        voice_master_preset: str = job["voice_master_preset"]
        delay_ms: int = job["delay_ms"]
        save_master_wav: bool = job["save_master_wav"]
        video_start_utc: float | None = job["video_start_utc"]
        proc_launch_ts: float = job["proc_launch_ts"]
        auto_open: bool = job["auto_open"]

        success = False
        err_detail = ""
        saved_wav_notes: list[str] = []
        take: WasapiTakeResult | None = None
        mres: MasteringResult | None = None
        drift_applied_ppm: float | None = None
        want_mastering = HAS_MASTERING and bool(VOICE_MASTER_PRESETS.get(voice_master_preset, {}).get("enabled"))

        try:
            if using_wasapi and self.audio_engine is not None:
                # Let WASAPI finish capturing the tail past the final flushed video frame
                time.sleep(0.15)
                take = self.audio_engine.stop_recording()

            if using_wasapi and take is not None and take.raw_wav_path.is_file() and take.total_frames > 0:
                vid_dur, vid_start = probe_video_timing(self.ffprobe_bin, mkv_path)
                ref_video_utc = video_start_utc if video_start_utc is not None else (proc_launch_ts + 0.25)
                audio_lead_sec = ref_video_utc - take.first_utc_sec
                trim_sec = audio_lead_sec - vid_start - (delay_ms / 1000.0)
                trim_samples = int(round(trim_sec * take.sample_rate))

                # Keep full video duration (+50ms safety tail so final syllable is never clipped)
                max_samples: int | None = None
                if vid_dur > 0.0:
                    max_samples = int(round((vid_dur + max(0.0, vid_start) + 0.05) * take.sample_rate))

                align_mono_wav_bit_exact(
                    take.raw_wav_path,
                    synced_wav_path,
                    trim_start_samples=trim_samples,
                    max_output_samples=max_samples,
                )

                # Optional offline 2-pass broadcast voice mastering (raw synced WAV stays untouched!)
                audio_for_mux = synced_wav_path
                if want_mastering:
                    vm_short = VOICE_MASTER_PRESETS[voice_master_preset]["short"]
                    self.root.after(
                        0,
                        lambda lbl=vm_short: self.status_var.set(
                            f"Leveling loudness ({lbl} · pure linear gain + True-Peak limiter)..."
                        ),
                    )
                    mres = master_mono_wav(
                        self.ffmpeg_bin,
                        synced_wav_path,
                        mastered_wav_path,
                        voice_master_preset,
                        sample_rate=take.sample_rate,
                        is_float=bool(audio_preset.get("is_float")),
                    )
                    if mres.applied and mastered_wav_path.is_file():
                        audio_for_mux = mastered_wav_path

                # Crystal clock-drift protection: adjust video timescale ONLY (audio stays unresampled!)
                # Skipped for virtual audio drivers (NVIDIA Broadcast) whose QPC jitters on GPU blocks.
                mux_cmd = [self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
                if (
                    not take.is_virtual_device
                    and vid_dur >= 10.0
                    and abs(take.drift_ms) >= 10.0
                    and 0.995 <= take.clock_ratio <= 1.005
                ):
                    mux_cmd += ["-itsscale", f"{take.clock_ratio:.8f}"]
                    drift_applied_ppm = (take.clock_ratio - 1.0) * 1e6

                mux_cmd += [
                    "-i", str(mkv_path),
                    "-i", str(audio_for_mux),
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c:v", "copy",
                ]

                target_codec = audio_preset["codec"]
                if target_codec in ("pcm_s24le", "pcm_f32le"):
                    # Exact bit-for-bit PCM copy straight from aligned/mastered mono WAV
                    mux_cmd += ["-c:a", "copy"]
                elif target_codec == "flac":
                    mux_cmd += ["-c:a", "flac", "-compression_level", "5", "-ac", "1"]
                elif target_codec == "alac":
                    mux_cmd += ["-c:a", "alac", "-ac", "1"]
                else:
                    mux_cmd += ["-c:a", target_codec, "-ac", "1"]

                if audio_preset.get("faststart"):
                    mux_cmd += ["-video_track_timescale", "90000", "-movflags", "+faststart"]

                mux_cmd.append(str(final_path))

                res = subprocess.run(
                    mux_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=1800,
                    creationflags=CREATE_NO_WINDOW,
                )
                if res.returncode == 0 and final_path.is_file() and final_path.stat().st_size > 1024:
                    success = True
                    # Clean up raw temporary files ONLY after verified final mux
                    mkv_path.unlink(missing_ok=True)
                    take.raw_wav_path.unlink(missing_ok=True)
                    if save_master_wav and master_wav_path is not None:
                        if mres is not None and mres.applied and mastered_wav_path.is_file():
                            # Save mastered WAV as primary .wav AND preserve untouched raw as _raw.wav!
                            try:
                                mastered_wav_path.replace(master_wav_path)
                                saved_wav_notes.append(master_wav_path.name)
                            except Exception:
                                saved_wav_notes.append(mastered_wav_path.name)
                            if raw_backup_wav_path is not None and synced_wav_path.is_file():
                                try:
                                    synced_wav_path.replace(raw_backup_wav_path)
                                    saved_wav_notes.append(raw_backup_wav_path.name)
                                except Exception:
                                    pass
                        else:
                            try:
                                synced_wav_path.replace(master_wav_path)
                                saved_wav_notes.append(master_wav_path.name)
                            except Exception:
                                saved_wav_notes.append(synced_wav_path.name)
                            mastered_wav_path.unlink(missing_ok=True)
                    else:
                        synced_wav_path.unlink(missing_ok=True)
                        mastered_wav_path.unlink(missing_ok=True)
                else:
                    err_detail = (res.stderr or "").strip()
            else:
                # DirectShow lossless mono fallback OR Video-Only recording
                if has_audio and want_mastering:
                    # Extract raw WAV, run 2-pass broadcast mastering, and remux with -c:v copy
                    wav_codec = "pcm_f32le" if audio_preset.get("is_float") else "pcm_s24le"
                    ex = subprocess.run(
                        [
                            self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(mkv_path), "-vn", "-c:a", wav_codec, "-ac", "1",
                            str(synced_wav_path),
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=600,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    if ex.returncode == 0 and synced_wav_path.is_file():
                        mres = master_mono_wav(
                            self.ffmpeg_bin, synced_wav_path, mastered_wav_path,
                            voice_master_preset, sample_rate=48000, is_float=bool(audio_preset.get("is_float")),
                        )

                if has_audio and mres is not None and mres.applied and mastered_wav_path.is_file():
                    mux_cmd = [
                        self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(mkv_path), "-i", str(mastered_wav_path),
                        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                    ]
                    target_codec = audio_preset["codec"]
                    if target_codec in ("pcm_s24le", "pcm_f32le"):
                        mux_cmd += ["-c:a", "copy"]
                    elif target_codec == "flac":
                        mux_cmd += ["-c:a", "flac", "-compression_level", "5", "-ac", "1"]
                    elif target_codec == "alac":
                        mux_cmd += ["-c:a", "alac", "-ac", "1"]
                    else:
                        mux_cmd += ["-c:a", target_codec, "-ac", "1"]
                    if audio_preset.get("faststart"):
                        mux_cmd += ["-video_track_timescale", "90000", "-movflags", "+faststart"]
                    mux_cmd.append(str(final_path))
                    res = subprocess.run(
                        mux_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, encoding="utf-8", errors="replace", timeout=1800,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    if res.returncode == 0 and final_path.is_file() and final_path.stat().st_size > 1024:
                        success = True
                        mkv_path.unlink(missing_ok=True)
                        if save_master_wav and master_wav_path is not None:
                            mastered_wav_path.replace(master_wav_path)
                            saved_wav_notes.append(master_wav_path.name)
                            if raw_backup_wav_path is not None and synced_wav_path.is_file():
                                synced_wav_path.replace(raw_backup_wav_path)
                                saved_wav_notes.append(raw_backup_wav_path.name)
                        else:
                            synced_wav_path.unlink(missing_ok=True)
                            mastered_wav_path.unlink(missing_ok=True)
                    else:
                        err_detail = (res.stderr or "").strip()
                elif final_path.suffix.lower() == ".mkv":
                    mkv_path.replace(final_path)
                    success = final_path.is_file() and final_path.stat().st_size > 1024
                    synced_wav_path.unlink(missing_ok=True)
                    mastered_wav_path.unlink(missing_ok=True)
                else:
                    mux_cmd = [
                        self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(mkv_path),
                        "-c", "copy",
                    ]
                    if audio_preset.get("faststart"):
                        mux_cmd += ["-video_track_timescale", "90000", "-movflags", "+faststart"]
                    mux_cmd.append(str(final_path))
                    res = subprocess.run(
                        mux_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=1800,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    if res.returncode == 0 and final_path.is_file() and final_path.stat().st_size > 1024:
                        success = True
                        mkv_path.unlink(missing_ok=True)
                    else:
                        err_detail = (res.stderr or "").strip()
                    synced_wav_path.unlink(missing_ok=True)
                    mastered_wav_path.unlink(missing_ok=True)

                # Optional Master .WAV extraction on unmastered DirectShow fallback
                if success and has_audio and (mres is None or not mres.applied) and save_master_wav and master_wav_path is not None:
                    wav_codec = "pcm_f32le" if audio_preset.get("is_float") else "pcm_s24le"
                    wres = subprocess.run(
                        [
                            self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(final_path),
                            "-vn", "-c:a", wav_codec, "-ac", "1",
                            str(master_wav_path),
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=600,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    if wres.returncode == 0 and master_wav_path.is_file():
                        saved_wav_notes.append(master_wav_path.name)
        except Exception as exc:
            success = False
            err_detail = str(exc)

        final_file = final_path if (success and final_path.is_file()) else mkv_path
        size_mb = final_file.stat().st_size / (1024 * 1024) if final_file.is_file() else 0.0

        # Build verified audio telemetry status line
        warnings: list[str] = []
        audio_summary = ""
        if take is not None:
            sr_khz = f"{take.sample_rate / 1000.0:.1f}".rstrip("0").rstrip(".")
            if take.is_virtual_device:
                raw_lbl = "WASAPI Anti-Click"
            elif take.is_raw_mode:
                raw_lbl = "WASAPI RAW"
            else:
                raw_lbl = "WASAPI"
            bits_lbl = "32-bit Float" if take.is_float else f"{take.bit_depth}-bit"
            if mres is not None and mres.applied:
                audio_summary = (
                    f" | Leveled {mres.output_lufs:.1f} LUFS (TP {mres.output_tp_dbtp:+.1f} dBTP, "
                    f"Gain {mres.gain_db:+.1f} dB) | {raw_lbl} {sr_khz}kHz {bits_lbl} Mono"
                )
            else:
                pk_lbl = f"{take.peak_dbfs:.1f} dBFS" if take.peak_dbfs > -99.0 else "-inf dBFS"
                audio_summary = f" | {raw_lbl} {sr_khz}kHz {bits_lbl} Mono | Peak {pk_lbl}"
            if drift_applied_ppm is not None:
                audio_summary += f" | Drift locked ({drift_applied_ppm:+.0f} ppm)"
            if take.clipped_samples > 0:
                warnings.append(f"⚠ RAW INPUT CLIPPED ({take.clipped_samples} samples)")
            if take.glitch_count > 0:
                warnings.append(f"⚠ {take.glitch_count} audio dropout(s)")
            if not warnings:
                audio_summary += " | 0 clips · 0 dropouts"
            else:
                audio_summary += " | " + " · ".join(warnings)
        elif has_audio:
            if mres is not None and mres.applied:
                audio_summary = f" | Mastered {mres.output_lufs:.1f} LUFS (TP {mres.output_tp_dbtp:+.1f} dBTP) | {audio_preset['short']}"
            else:
                audio_summary = f" | {audio_preset['short']}"

        wav_note = (" + " + " + ".join(saved_wav_notes)) if saved_wav_notes else ""

        def finish_ui() -> None:
            self.mode = "idle"
            self._set_buttons_for_active(False)
            if success:
                self.status_var.set(
                    f"Saved: {final_file.name} ({size_mb:.1f} MB){wav_note}{audio_summary}"
                )
                if warnings:
                    messagebox.showwarning(
                        "Audio Quality Alert",
                        f"Recording saved to:\n{final_file}\n\n"
                        f"Audio telemetry flagged:\n • " + "\n • ".join(warnings) + "\n\n"
                        f"Check microphone gain ('Mic Gain...') or USB port stability before your next take.",
                    )
                if auto_open and final_file.is_file() and sys.platform == "win32":
                    os.startfile(str(final_file))
            else:
                self.status_var.set(
                    f"Remux failed — raw files preserved safely in {final_file.parent}"
                )
                messagebox.showerror(
                    "Remux Failed (Raw Files Preserved)",
                    f"Could not finalize {final_path.name}, so your raw video/audio files were NOT deleted.\n\n"
                    f"Details:\n{err_detail or 'Unknown FFmpeg error'}",
                )

        self.root.after(0, finish_ui)

    def _set_buttons_for_active(self, active: bool) -> None:
        if active:
            self.rec_btn.configure(state="disabled")
            self.synctest_btn.configure(state="disabled")
            self.preview_btn.configure(state="disabled")
            self.refresh_btn.configure(state="disabled")
            self.uvc_btn.configure(state="disabled")
            self.zoom_btn.configure(state="disabled")
            self.audio_cb.configure(state="disabled")
            self.audio_fmt_cb.configure(state="disabled")
            self.mono_src_cb.configure(state="disabled")
            self.voice_master_cb.configure(state="disabled")
            self.master_file_btn.configure(state="disabled")
            self.stop_btn.configure(state="normal")
        else:
            self.rec_btn.configure(state="normal")
            self.synctest_btn.configure(state="normal")
            self.preview_btn.configure(state="normal")
            self.refresh_btn.configure(state="normal")
            self.uvc_btn.configure(state="normal")
            self.zoom_btn.configure(state="normal")
            self.audio_cb.configure(state="readonly")
            self.audio_fmt_cb.configure(state="readonly")
            self.mono_src_cb.configure(state="readonly")
            self.voice_master_cb.configure(state="readonly")
            self.master_file_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")

    def _validate_ready(self) -> bool:
        if not self.ffmpeg_bin:
            messagebox.showerror(
                "FFmpeg Required",
                "FFmpeg was not found.\n\nRun this in PowerShell/Terminal:\n  winget install Gyan.FFmpeg\n\nThen click 'Locate ffmpeg.exe...' or restart this app.",
            )
            return False
        if not self.video_var.get().strip():
            messagebox.showwarning("No Camera Selected", "Please select your 4K camera and click Refresh Devices if needed.")
            return False
        return True

    def _on_close(self) -> None:
        self._save_config()
        self.user_requested_stop = True
        self.gdi_renderer.shutdown()
        if self.ff_proc is not None and self.ff_proc.poll() is None:
            self._terminate_ffmpeg_blocking()
        if self.audio_engine is not None:
            try:
                self.audio_engine.stop_monitoring()
            except Exception:
                pass
        if self._winmm_timer_active and sys.platform == "win32":
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass
        self.root.destroy()


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    app = Simple4KRecorderApp(root)
    root.update_idletasks()
    req_w = max(980, root.winfo_reqwidth() + 20)
    req_h = max(850, root.winfo_reqheight() + 20)
    root.geometry(f"{req_w}x{req_h}")
    root.mainloop()
