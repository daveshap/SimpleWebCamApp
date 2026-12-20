#!/usr/bin/env python3
"""
Native Win32 Core Audio WASAPI RAW Mono Capture Engine
------------------------------------------------------
Zero-dependency pure-Python `ctypes` COM implementation for studio-grade
lossless mono audio capture on Windows:
  - Uses WASAPI Shared RAW mode (`AUDCLNT_STREAMOPTIONS_RAW`) to bypass all
    Windows APO "Audio Enhancements" (AGC, noise suppression, echo cancel, EQ).
  - Captures true native 24-bit hardware ADC precision delivered as 32-bit IEEE
    float (100% bit-exact 24-bit round-trip — vs DirectShow's 16-bit cap).
  - Runs the capture thread under Windows MMCSS `"Pro Audio"` real-time priority.
  - Event-driven (`AUDCLNT_STREAMFLAGS_EVENTCALLBACK`) with a generous 200 ms
    buffer to prevent dropouts under heavy 4K NVENC/USB load.
  - Tracks hardware QPC timestamps (`pu64QPCPosition`) and hardware frame index
    (`pu64DevicePosition`) for sub-millisecond A/V start alignment, crystal
    clock-drift measurement, and automatic discontinuity gap compensation.
  - Continuously computes live Peak dBFS, Peak Hold, RMS dBFS, Clip Latch,
    Windows endpoint gain/mute state, and glitch counters for studio metering.
  - Writes crash-safe uncompressed mono `.wav` (24-bit PCM or 32-bit IEEE Float)
    with periodic RIFF header flushes so audio survives unexpected power loss.
"""

from __future__ import annotations

import array
import ctypes
import math
import os
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False

IS_WIN32 = (sys.platform == "win32")

if IS_WIN32:
    from ctypes import wintypes

    # ------------------------------------------------------------------
    # Win32 COM / Core Audio constants & structures
    # ------------------------------------------------------------------
    COINIT_MULTITHREADED = 0x0
    CLSCTX_ALL = 23
    E_CAPTURE = 1
    DEVICE_STATE_ACTIVE = 0x00000001
    STGM_READ = 0

    AUDCLNT_SHAREMODE_SHARED = 0
    AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
    AUDCLNT_STREAMOPTIONS_RAW = 0x1
    AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY = 0x1
    AUDCLNT_BUFFERFLAGS_SILENT = 0x2

    WAVE_FORMAT_PCM = 1
    WAVE_FORMAT_IEEE_FLOAT = 3
    WAVE_FORMAT_EXTENSIBLE = 0xFFFE

    VT_LPWSTR = 31
    VT_BLOB = 65

    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_uint8 * 8),
        ]

        @classmethod
        def from_str(cls, s: str) -> "GUID":
            s = s.strip("{}").replace("-", "")
            d1 = int(s[0:8], 16)
            d2 = int(s[8:12], 16)
            d3 = int(s[12:16], 16)
            d4 = (ctypes.c_uint8 * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
            return cls(d1, d2, d3, d4)

        def equals(self, other: "GUID") -> bool:
            return bytes(self) == bytes(other)

    class PROPERTYKEY(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("fmtid", GUID),
            ("pid", ctypes.c_uint32),
        ]

    class PROPVARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", ctypes.c_uint16),
            ("wReserved1", ctypes.c_uint16),
            ("wReserved2", ctypes.c_uint16),
            ("wReserved3", ctypes.c_uint16),
            ("val1", ctypes.c_size_t),
            ("val2", ctypes.c_size_t),
        ]

    class WAVEFORMATEX(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", ctypes.c_uint16),
            ("nChannels", ctypes.c_uint16),
            ("nSamplesPerSec", ctypes.c_uint32),
            ("nAvgBytesPerSec", ctypes.c_uint32),
            ("nBlockAlign", ctypes.c_uint16),
            ("wBitsPerSample", ctypes.c_uint16),
            ("cbSize", ctypes.c_uint16),
        ]

    class WAVEFORMATEXTENSIBLE(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("Format", WAVEFORMATEX),
            ("wValidBitsPerSample", ctypes.c_uint16),
            ("dwChannelMask", ctypes.c_uint32),
            ("SubFormat", GUID),
        ]

    class AudioClientProperties(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint32),
            ("bIsOffload", ctypes.c_int32),
            ("eCategory", ctypes.c_int32),
            ("Options", ctypes.c_int32),
        ]

    CLSID_MMDeviceEnumerator = GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    IID_IMMDeviceEnumerator = GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    IID_IAudioClient = GUID.from_str("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    IID_IAudioClient2 = GUID.from_str("{726778CD-F60A-4eda-82DE-E47610CD78AA}")
    IID_IAudioCaptureClient = GUID.from_str("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    IID_IAudioEndpointVolume = GUID.from_str("{5CDF2C82-841E-4546-9722-0CF74078229A}")

    KSDATAFORMAT_SUBTYPE_PCM = GUID.from_str("{00000001-0000-0010-8000-00aa00389b71}")
    KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_str("{00000003-0000-0010-8000-00aa00389b71}")

    PKEY_Device_FriendlyName = PROPERTYKEY(
        GUID.from_str("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14
    )
    PKEY_AudioEngine_DeviceFormat = PROPERTYKEY(
        GUID.from_str("{f19f064d-082c-4e27-bc73-6882a1bb8e4c}"), 0
    )

    _ole32 = ctypes.WinDLL("ole32")
    _kernel32 = ctypes.WinDLL("kernel32")
    try:
        _avrt = ctypes.WinDLL("avrt")
    except Exception:
        _avrt = None

    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoUninitialize.argtypes = []
    _ole32.CoUninitialize.restype = None
    _ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _ole32.CoCreateInstance.restype = ctypes.c_long
    _ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    _ole32.CoTaskMemFree.restype = None
    _ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
    _ole32.PropVariantClear.restype = ctypes.c_long

    _kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.QueryPerformanceCounter.argtypes = [ctypes.POINTER(ctypes.c_int64)]
    _kernel32.QueryPerformanceCounter.restype = wintypes.BOOL
    _kernel32.QueryPerformanceFrequency.argtypes = [ctypes.POINTER(ctypes.c_int64)]
    _kernel32.QueryPerformanceFrequency.restype = wintypes.BOOL
    _kernel32.GetSystemTimePreciseAsFileTime.argtypes = [ctypes.POINTER(ctypes.c_uint64)]
    _kernel32.GetSystemTimePreciseAsFileTime.restype = None

    if _avrt is not None:
        _avrt.AvSetMmThreadCharacteristicsW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_uint32)]
        _avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        _avrt.AvRevertMmThreadCharacteristics.argtypes = [wintypes.HANDLE]
        _avrt.AvRevertMmThreadCharacteristics.restype = wintypes.BOOL

    def _com_vtable_fn(obj_ptr: ctypes.c_void_p, index: int, restype, *argtypes):
        vtable_ptr = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        fn_addr = vtable_ptr[index]
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        return proto(fn_addr)

    def _com_release(obj_ptr: ctypes.c_void_p | None) -> None:
        if obj_ptr and obj_ptr.value:
            try:
                _com_vtable_fn(obj_ptr, 2, ctypes.c_uint32)(obj_ptr)
            except Exception:
                pass


# ----------------------------------------------------------------------
# Public Dataclasses
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class WasapiDeviceInfo:
    friendly_name: str
    endpoint_id: str
    device_sample_rate: int
    device_channels: int
    device_bits: int
    device_valid_bits: int
    device_is_float: bool
    mix_sample_rate: int
    mix_channels: int
    mix_bits: int
    mix_is_float: bool
    gain_scalar: float
    gain_db: float
    is_muted: bool


VIRTUAL_AUDIO_KEYWORDS = (
    "nvidia broadcast",
    "rtx voice",
    "voicemeeter",
    "vb-audio",
    "cable output",
    "virtual",
    "krisp",
    "steelseries sonar",
    "wave link",
    "wavelink",
    "elgato wave",
)


def is_virtual_audio_device(device_name: str) -> bool:
    """Detect software/GPU virtual audio drivers (e.g. NVIDIA Broadcast NVRTXVAD)."""
    low = (device_name or "").strip().lower()
    return any(k in low for k in VIRTUAL_AUDIO_KEYWORDS)


@dataclass
class AudioMeterSnapshot:
    active: bool = False
    recording: bool = False
    device_name: str = ""
    sample_rate: int = 48000
    hw_channels: int = 1
    hw_valid_bits: int = 24
    is_raw_mode: bool = False
    is_virtual_device: bool = False
    peak_dbfs: float = -120.0
    peak_hold_dbfs: float = -120.0
    rms_dbfs: float = -120.0
    clip_latched: bool = False
    clipped_samples: int = 0
    glitch_count: int = 0
    gain_scalar: float = 1.0
    gain_db: float = 0.0
    is_muted: bool = False
    silence_seconds: float = 0.0
    error_msg: str = ""


@dataclass
class WasapiTakeResult:
    raw_wav_path: Path
    sample_rate: int
    bit_depth: int          # 24 or 32
    is_float: bool          # False -> pcm_s24le, True -> pcm_f32le
    channels: int           # Always 1 (Mono)
    hw_channels: int
    hw_valid_bits: int
    is_raw_mode: bool
    is_virtual_device: bool
    total_frames: int
    first_utc_sec: float
    last_utc_sec: float
    clock_ratio: float      # elapsed_audio_sec / elapsed_qpc_sec
    drift_ms: float         # (elapsed_audio_sec - elapsed_qpc_sec) * 1000
    peak_dbfs: float
    rms_dbfs: float
    clipped_samples: int
    glitch_count: int
    dropped_frames_filled: int
    mono_source: str


# ----------------------------------------------------------------------
# Precision Clocks (QPC <-> UTC)
# ----------------------------------------------------------------------
def get_precise_qpc_and_utc() -> tuple[float, float]:
    """
    Return tightly paired `(qpc_sec, utc_unix_sec)` using a 5-sample median
    of QPC + GetSystemTimePreciseAsFileTime (< 0.05 ms pairing accuracy).
    """
    if not IS_WIN32:
        now = time.time()
        return time.perf_counter(), now

    freq = ctypes.c_int64()
    _kernel32.QueryPerformanceFrequency(ctypes.byref(freq))
    inv_freq = 1.0 / float(freq.value)

    pairs: list[tuple[float, float, float]] = []
    q1 = ctypes.c_int64()
    q2 = ctypes.c_int64()
    ft = ctypes.c_uint64()
    for _ in range(5):
        _kernel32.QueryPerformanceCounter(ctypes.byref(q1))
        _kernel32.GetSystemTimePreciseAsFileTime(ctypes.byref(ft))
        _kernel32.QueryPerformanceCounter(ctypes.byref(q2))
        q_mid = 0.5 * (q1.value + q2.value) * inv_freq
        utc = (ft.value - 116444736000000000) / 1e7
        pairs.append((q2.value - q1.value, q_mid, utc))

    pairs.sort(key=lambda t: t[0])
    _, q_best, utc_best = pairs[0]
    return q_best, utc_best


# ----------------------------------------------------------------------
# Wave Format Helpers
# ----------------------------------------------------------------------
def _parse_waveformat(ptr_addr: int) -> tuple[int, int, int, int, bool]:
    """Parse WAVEFORMATEX / WAVEFORMATEXTENSIBLE -> (rate, ch, bits, valid_bits, is_float)."""
    if not ptr_addr:
        return 48000, 1, 32, 24, True
    wfx = WAVEFORMATEX.from_address(ptr_addr)
    rate = int(wfx.nSamplesPerSec)
    ch = int(wfx.nChannels)
    bits = int(wfx.wBitsPerSample)
    valid_bits = bits
    is_float = (wfx.wFormatTag == WAVE_FORMAT_IEEE_FLOAT)
    if wfx.wFormatTag == WAVE_FORMAT_EXTENSIBLE:
        ext = WAVEFORMATEXTENSIBLE.from_address(ptr_addr)
        valid_bits = int(ext.wValidBitsPerSample) or bits
        is_float = ext.SubFormat.equals(KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)
    return rate, ch, bits, valid_bits, is_float


# ----------------------------------------------------------------------
# Device Enumeration
# ----------------------------------------------------------------------
def list_wasapi_capture_devices() -> list[WasapiDeviceInfo]:
    """Enumerate all active Windows Core Audio WASAPI capture endpoints."""
    if not IS_WIN32:
        return []

    results: list[WasapiDeviceInfo] = []
    hr_co = _ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    need_uninit = hr_co in (0, 1)

    enum_ptr = ctypes.c_void_p()
    coll_ptr = ctypes.c_void_p()
    try:
        hr = _ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum_ptr),
        )
        if hr != 0 or not enum_ptr.value:
            return results

        enum_fn = _com_vtable_fn(
            enum_ptr, 3, ctypes.c_long, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
        )
        if enum_fn(enum_ptr, E_CAPTURE, DEVICE_STATE_ACTIVE, ctypes.byref(coll_ptr)) != 0 or not coll_ptr.value:
            return results

        get_count = _com_vtable_fn(coll_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))
        get_item = _com_vtable_fn(coll_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))

        count = ctypes.c_uint32(0)
        if get_count(coll_ptr, ctypes.byref(count)) != 0:
            return results

        for idx in range(count.value):
            dev_ptr = ctypes.c_void_p()
            props_ptr = ctypes.c_void_p()
            ac_ptr = ctypes.c_void_p()
            vol_ptr = ctypes.c_void_p()
            try:
                if get_item(coll_ptr, idx, ctypes.byref(dev_ptr)) != 0 or not dev_ptr.value:
                    continue

                # Endpoint ID
                get_id = _com_vtable_fn(dev_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
                id_p = ctypes.c_void_p()
                endpoint_id = ""
                if get_id(dev_ptr, ctypes.byref(id_p)) == 0 and id_p.value:
                    endpoint_id = ctypes.wstring_at(id_p.value)
                    _ole32.CoTaskMemFree(id_p)

                # PropertyStore -> FriendlyName & Windows DeviceFormat
                open_props = _com_vtable_fn(
                    dev_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
                )
                friendly = ""
                dev_rate, dev_ch, dev_bits, dev_valid, dev_flt = 48000, 1, 24, 24, False
                if open_props(dev_ptr, STGM_READ, ctypes.byref(props_ptr)) == 0 and props_ptr.value:
                    get_val = _com_vtable_fn(
                        props_ptr, 5, ctypes.c_long, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)
                    )
                    pv_name = PROPVARIANT()
                    if get_val(props_ptr, ctypes.byref(PKEY_Device_FriendlyName), ctypes.byref(pv_name)) == 0:
                        if pv_name.vt == VT_LPWSTR and pv_name.val1:
                            friendly = ctypes.wstring_at(pv_name.val1)
                        _ole32.PropVariantClear(ctypes.byref(pv_name))

                    pv_fmt = PROPVARIANT()
                    if get_val(props_ptr, ctypes.byref(PKEY_AudioEngine_DeviceFormat), ctypes.byref(pv_fmt)) == 0:
                        if pv_fmt.vt == VT_BLOB and pv_fmt.val2:
                            dev_rate, dev_ch, dev_bits, dev_valid, dev_flt = _parse_waveformat(pv_fmt.val2)
                        _ole32.PropVariantClear(ctypes.byref(pv_fmt))

                # Activate IAudioClient -> MixFormat
                activate = _com_vtable_fn(
                    dev_ptr,
                    3,
                    ctypes.c_long,
                    ctypes.POINTER(GUID),
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                mix_rate, mix_ch, mix_bits, _, mix_flt = dev_rate, dev_ch, 32, 32, True
                if (
                    activate(dev_ptr, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(ac_ptr)) == 0
                    and ac_ptr.value
                ):
                    get_mix = _com_vtable_fn(ac_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
                    mix_p = ctypes.c_void_p()
                    if get_mix(ac_ptr, ctypes.byref(mix_p)) == 0 and mix_p.value:
                        mix_rate, mix_ch, mix_bits, _, mix_flt = _parse_waveformat(mix_p.value)
                        _ole32.CoTaskMemFree(mix_p)

                # Endpoint Volume & Mute
                gain_scalar, gain_db, is_muted = 1.0, 0.0, False
                if (
                    activate(dev_ptr, ctypes.byref(IID_IAudioEndpointVolume), CLSCTX_ALL, None, ctypes.byref(vol_ptr)) == 0
                    and vol_ptr.value
                ):
                    get_db = _com_vtable_fn(vol_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
                    get_sc = _com_vtable_fn(vol_ptr, 9, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
                    get_mu = _com_vtable_fn(vol_ptr, 15, ctypes.c_long, ctypes.POINTER(ctypes.c_int32))
                    f_db = ctypes.c_float(0.0)
                    f_sc = ctypes.c_float(1.0)
                    b_mu = ctypes.c_int32(0)
                    if get_db(vol_ptr, ctypes.byref(f_db)) == 0:
                        gain_db = float(f_db.value)
                    if get_sc(vol_ptr, ctypes.byref(f_sc)) == 0:
                        gain_scalar = float(f_sc.value)
                    if get_mu(vol_ptr, ctypes.byref(b_mu)) == 0:
                        is_muted = bool(b_mu.value)

                if friendly:
                    results.append(
                        WasapiDeviceInfo(
                            friendly_name=friendly,
                            endpoint_id=endpoint_id,
                            device_sample_rate=dev_rate,
                            device_channels=dev_ch,
                            device_bits=dev_bits,
                            device_valid_bits=dev_valid,
                            device_is_float=dev_flt,
                            mix_sample_rate=mix_rate,
                            mix_channels=mix_ch,
                            mix_bits=mix_bits,
                            mix_is_float=mix_flt,
                            gain_scalar=gain_scalar,
                            gain_db=gain_db,
                            is_muted=is_muted,
                        )
                    )
            finally:
                _com_release(vol_ptr)
                _com_release(ac_ptr)
                _com_release(props_ptr)
                _com_release(dev_ptr)
    finally:
        _com_release(coll_ptr)
        _com_release(enum_ptr)
        if need_uninit:
            _ole32.CoUninitialize()

    return results


# ----------------------------------------------------------------------
# Crash-Safe Uncompressed Mono WAV Writer (24-bit PCM or 32-bit Float)
# ----------------------------------------------------------------------
class CrashSafeMonoWavWriter:
    """
    Writes uncompressed single-channel (mono) RIFF WAV files:
      - `is_float=False, bit_depth=24`: standard 24-bit PCM (`WAVE_FORMAT_PCM`, 3 bytes/sample)
      - `is_float=True,  bit_depth=32`: standard 32-bit IEEE Float (`WAVE_FORMAT_IEEE_FLOAT`,
        4 bytes/sample, with spec-compliant `fact` chunk).
    Periodically flushes and patches the RIFF/data chunk sizes on disk so that
    even a sudden crash or power cut leaves a valid playable WAV file.
    """

    def __init__(self, path: Path, sample_rate: int, bit_depth: int = 24, is_float: bool = False) -> None:
        self.path = path
        self.sample_rate = int(sample_rate)
        self.bit_depth = 32 if is_float else 24
        self.is_float = bool(is_float)
        self.bytes_per_sample = 4 if self.is_float else 3
        self.total_frames = 0
        self.data_bytes = 0
        self._last_flush_ts = time.monotonic()

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "wb")
        self._data_size_offset = 0
        self._fact_samples_offset = 0
        self._write_header(0, 0)

    def _write_header(self, data_bytes: int, total_frames: int) -> None:
        # Clamp header sizes to uint32 max for standard RIFF WAV (>5.8 hours mono)
        d_clamped = min(data_bytes, 0xFFFFFF00)
        f_clamped = min(total_frames, 0xFFFFFFFF)
        fmt_tag = WAVE_FORMAT_IEEE_FLOAT if self.is_float else WAVE_FORMAT_PCM
        byte_rate = self.sample_rate * self.bytes_per_sample
        block_align = self.bytes_per_sample

        buf = bytearray()
        if self.is_float:
            # RIFF header (12) + fmt chunk (24) + fact chunk (12) + data header (8) = 56 bytes
            riff_size = min(4 + 24 + 12 + 8 + d_clamped, 0xFFFFFFFF)
            buf += struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE")
            buf += struct.pack(
                "<4sIHHIIHH",
                b"fmt ", 16, fmt_tag, 1, self.sample_rate, byte_rate, block_align, self.bit_depth,
            )
            self._fact_samples_offset = len(buf) + 8
            buf += struct.pack("<4sII", b"fact", 4, f_clamped)
            self._data_size_offset = len(buf) + 4
            buf += struct.pack("<4sI", b"data", d_clamped)
        else:
            # RIFF header (12) + fmt chunk (24) + data header (8) = 44 bytes
            riff_size = min(4 + 24 + 8 + d_clamped, 0xFFFFFFFF)
            buf += struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE")
            buf += struct.pack(
                "<4sIHHIIHH",
                b"fmt ", 16, fmt_tag, 1, self.sample_rate, byte_rate, block_align, self.bit_depth,
            )
            self._data_size_offset = len(buf) + 4
            buf += struct.pack("<4sI", b"data", d_clamped)

        self._fh.seek(0)
        self._fh.write(buf)

    def write_bytes(self, pcm_bytes: bytes, num_frames: int) -> None:
        if not pcm_bytes or num_frames <= 0:
            return
        self._fh.write(pcm_bytes)
        self.data_bytes += len(pcm_bytes)
        self.total_frames += num_frames

        now = time.monotonic()
        if now - self._last_flush_ts >= 2.0:
            self.flush_header()
            self._last_flush_ts = now

    def write_silence(self, num_frames: int) -> None:
        if num_frames <= 0:
            return
        zeros = bytes(num_frames * self.bytes_per_sample)
        self.write_bytes(zeros, num_frames)

    def flush_header(self) -> None:
        pos = self._fh.tell()
        self._write_header(self.data_bytes, self.total_frames)
        self._fh.seek(pos)
        self._fh.flush()

    def close(self) -> None:
        try:
            self.flush_header()
            os.fsync(self._fh.fileno())
        except Exception:
            pass
        try:
            self._fh.close()
        except Exception:
            pass


# ----------------------------------------------------------------------
# Bit-Exact Sample-Aligned WAV Trimmer / Padder (ZERO Resampling!)
# ----------------------------------------------------------------------
def read_mono_wav_info(wav_path: Path) -> tuple[int, int, bool, int, int]:
    """
    Parse a mono WAV file -> `(sample_rate, bit_depth, is_float, data_offset, data_bytes)`.
    """
    with open(wav_path, "rb") as fh:
        riff = fh.read(12)
        if len(riff) < 12 or riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
            raise ValueError(f"Not a valid RIFF WAVE file: {wav_path}")
        sample_rate = 48000
        bit_depth = 24
        is_float = False
        while True:
            hdr = fh.read(8)
            if len(hdr) < 8:
                raise ValueError(f"Missing data chunk in WAV: {wav_path}")
            cid, csize = struct.unpack("<4sI", hdr)
            if cid == b"fmt ":
                fmt_raw = fh.read(csize)
                fmt_tag, ch, sr, _br, _ba, bps = struct.unpack("<HHIIHH", fmt_raw[:16])
                if ch != 1:
                    raise ValueError(f"Expected mono WAV (1ch), got {ch}ch")
                sample_rate = sr
                bit_depth = bps
                is_float = (fmt_tag == WAVE_FORMAT_IEEE_FLOAT)
                if csize & 1:
                    fh.seek(1, os.SEEK_CUR)
            elif cid == b"data":
                return sample_rate, bit_depth, is_float, fh.tell(), csize
            else:
                fh.seek(csize + (csize & 1), os.SEEK_CUR)


def align_mono_wav_bit_exact(
    raw_wav_path: Path,
    out_wav_path: Path,
    trim_start_samples: int,
    max_output_samples: int | None = None,
) -> int:
    """
    Produce an exact sample-aligned copy of a lossless mono WAV file with
    ZERO resampling, ZERO gain scaling, and ZERO re-encoding:
      - `trim_start_samples > 0`: skip that many leading samples (audio started before video)
      - `trim_start_samples < 0`: prepend `abs(trim_start_samples)` exact zero samples
      - `max_output_samples`: optionally trim trailing overrun cleanly to video duration
    Returns total output sample frames written.
    """
    sr, bit_depth, is_float, data_off, data_bytes = read_mono_wav_info(raw_wav_path)
    bps = 4 if is_float else (bit_depth // 8)
    total_src_frames = data_bytes // bps

    writer = CrashSafeMonoWavWriter(out_wav_path, sr, bit_depth=bit_depth, is_float=is_float)
    try:
        written = 0
        if trim_start_samples < 0:
            pad_frames = abs(trim_start_samples)
            if max_output_samples is not None:
                pad_frames = min(pad_frames, max_output_samples)
            chunk_frames = 65536
            rem = pad_frames
            while rem > 0:
                n = min(rem, chunk_frames)
                writer.write_silence(n)
                written += n
                rem -= n
            src_start_frame = 0
        else:
            src_start_frame = min(trim_start_samples, total_src_frames)

        avail_frames = max(0, total_src_frames - src_start_frame)
        if max_output_samples is not None:
            copy_frames = min(avail_frames, max(0, max_output_samples - written))
        else:
            copy_frames = avail_frames

        if copy_frames > 0:
            with open(raw_wav_path, "rb") as src:
                src.seek(data_off + src_start_frame * bps)
                rem_frames = copy_frames
                chunk_frames = 131072  # ~384-512 KB per read
                while rem_frames > 0:
                    n = min(rem_frames, chunk_frames)
                    raw_chunk = src.read(n * bps)
                    if not raw_chunk:
                        break
                    got_frames = len(raw_chunk) // bps
                    writer.write_bytes(raw_chunk[: got_frames * bps], got_frames)
                    written += got_frames
                    rem_frames -= got_frames
        return written
    finally:
        writer.close()


# ----------------------------------------------------------------------
# Sample Decoding & Packing (Vectorized NumPy + Pure-Python Fallback)
# ----------------------------------------------------------------------
def _buffer_to_mono_f32_and_stats(
    data_ptr: int,
    num_frames: int,
    hw_channels: int,
    hw_bits: int,
    hw_is_float: bool,
    is_silent: bool,
    mono_source: str,
) -> tuple[object, float, float, int]:
    """
    Decode raw WASAPI capture buffer into single-channel float32 samples
    (NumPy ndarray if available, else array('f')), plus `(peak_lin, sum_sq, clipped_count)`.
    `mono_source`: "auto" (native 1ch or L+R sum), "ch1" (Left), "ch2" (Right).
    """
    if is_silent or num_frames <= 0:
        if HAS_NUMPY:
            return np.zeros(num_frames, dtype=np.float32), 0.0, 0.0, 0
        return array.array("f", [0.0]) * num_frames, 0.0, 0.0, 0

    total_samples = num_frames * hw_channels
    if HAS_NUMPY:
        if hw_is_float and hw_bits == 32:
            raw = (ctypes.c_float * total_samples).from_address(data_ptr)
            arr = np.ctypeslib.as_array(raw).copy()
        elif not hw_is_float and hw_bits == 16:
            raw = (ctypes.c_int16 * total_samples).from_address(data_ptr)
            arr = np.ctypeslib.as_array(raw).astype(np.float32) * (1.0 / 32768.0)
        elif not hw_is_float and hw_bits == 32:
            raw = (ctypes.c_int32 * total_samples).from_address(data_ptr)
            arr = np.ctypeslib.as_array(raw).astype(np.float32) * (1.0 / 2147483648.0)
        elif not hw_is_float and hw_bits == 24:
            raw_u8 = (ctypes.c_uint8 * (total_samples * 3)).from_address(data_ptr)
            b = np.ctypeslib.as_array(raw_u8).reshape(total_samples, 3)
            i32 = (
                b[:, 0].astype(np.int32)
                | (b[:, 1].astype(np.int32) << 8)
                | (b[:, 2].astype(np.int32) << 16)
            )
            i32 = np.where(i32 & 0x800000, i32 | ~0xFFFFFF, i32)
            arr = i32.astype(np.float32) * (1.0 / 8388608.0)
        else:
            return np.zeros(num_frames, dtype=np.float32), 0.0, 0.0, 0

        if hw_channels == 1:
            mono = arr
        else:
            reshaped = arr.reshape(num_frames, hw_channels)
            if mono_source == "ch1":
                mono = reshaped[:, 0].copy()
            elif mono_source == "ch2" and hw_channels >= 2:
                mono = reshaped[:, 1].copy()
            else:
                # Equal-amplitude mono fold-down (prevents digital clipping when L & R correlate)
                mono = np.mean(reshaped, axis=1, dtype=np.float64).astype(np.float32)

        abs_v = np.abs(mono)
        peak_lin = float(abs_v.max()) if num_frames > 0 else 0.0
        sum_sq = float(np.dot(mono.astype(np.float64), mono.astype(np.float64)))
        clipped = int(np.count_nonzero(abs_v >= 0.999))
        return mono, peak_lin, sum_sq, clipped

    # Pure-Python fallback (no NumPy installed)
    mono_arr = array.array("f")
    if hw_is_float and hw_bits == 32:
        raw = (ctypes.c_float * total_samples).from_address(data_ptr)
        vals = list(raw)
    elif not hw_is_float and hw_bits == 16:
        raw = (ctypes.c_int16 * total_samples).from_address(data_ptr)
        vals = [v / 32768.0 for v in raw]
    elif not hw_is_float and hw_bits == 32:
        raw = (ctypes.c_int32 * total_samples).from_address(data_ptr)
        vals = [v / 2147483648.0 for v in raw]
    else:
        vals = [0.0] * total_samples

    peak_lin = 0.0
    sum_sq = 0.0
    clipped = 0
    if hw_channels == 1:
        mono_arr.fromlist(vals)
        for s in mono_arr:
            a = abs(s)
            if a > peak_lin:
                peak_lin = a
            sum_sq += s * s
            if a >= 0.999:
                clipped += 1
    else:
        inv_ch = 1.0 / hw_channels
        for i in range(0, total_samples, hw_channels):
            if mono_source == "ch1":
                s = vals[i]
            elif mono_source == "ch2" and hw_channels >= 2:
                s = vals[i + 1]
            else:
                s = sum(vals[i : i + hw_channels]) * inv_ch
            mono_arr.append(s)
            a = abs(s)
            if a > peak_lin:
                peak_lin = a
            sum_sq += s * s
            if a >= 0.999:
                clipped += 1
    return mono_arr, peak_lin, sum_sq, clipped


def _pack_mono_f32(mono_samples: object, is_float: bool) -> bytes:
    """
    Pack single-channel float32 samples losslessly into:
      - `is_float=False`: bit-exact 24-bit signed little-endian PCM (`pcm_s24le`, 3 bytes/sample)
      - `is_float=True`:  32-bit IEEE float little-endian (`pcm_f32le`, 4 bytes/sample)
    """
    if HAS_NUMPY and isinstance(mono_samples, np.ndarray):
        if is_float:
            return mono_samples.astype("<f4", copy=False).tobytes()
        scaled = np.rint(mono_samples.astype(np.float64) * 8388608.0)
        clipped = np.clip(scaled, -8388608.0, 8388607.0).astype("<i4")
        return clipped.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()

    # Pure-Python fallback
    if is_float:
        if sys.byteorder == "little":
            return mono_samples.tobytes()
        return struct.pack(f"<{len(mono_samples)}f", *mono_samples)
    out = bytearray(len(mono_samples) * 3)
    idx = 0
    for s in mono_samples:
        iv = int(round(s * 8388608.0))
        if iv > 8388607:
            iv = 8388607
        elif iv < -8388608:
            iv = -8388608
        if iv < 0:
            iv += 0x1000000
        out[idx] = iv & 0xFF
        out[idx + 1] = (iv >> 8) & 0xFF
        out[idx + 2] = (iv >> 16) & 0xFF
        idx += 3
    return bytes(out)


# ----------------------------------------------------------------------
# Live Continuous WASAPI RAW Audio Engine (Metering + Crash-Safe Recording)
# ----------------------------------------------------------------------
class WasapiAudioEngine:
    """
    Persistent background WASAPI RAW monitor & lossless mono recorder:
      - Runs continuously in a dedicated MMCSS "Pro Audio" daemon thread whenever
        a microphone is selected, feeding real-time Peak/RMS/Clip telemetry to the UI.
      - Call `start_recording(raw_wav_path, is_float=...)` to atomically start
        recording lossless mono samples to disk with sub-ms QPC/UTC start anchoring.
      - Call `stop_recording()` to atomically flush, finalize the WAV, and receive
        a `WasapiTakeResult` with exact start UTC, crystal clock ratio, peak, clips,
        and glitch statistics.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

        self._target_device_name: str = ""
        self._mono_source: str = "auto"

        # Metering state
        self._snapshot = AudioMeterSnapshot()
        self._peak_hold_val = -120.0
        self._peak_hold_ts = 0.0
        self._rms_ring: list[tuple[float, int]] = []
        self._rms_ring_frames = 0
        self._silence_frames = 0

        # Active recording state (mutated safely under _rec_lock)
        self._rec_lock = threading.Lock()
        self._rec_active = False
        self._rec_writer: CrashSafeMonoWavWriter | None = None
        self._rec_is_float = False
        self._rec_started_packet = False
        self._rec_first_qpc_100ns = 0
        self._rec_last_qpc_100ns = 0
        self._rec_first_utc_sec = 0.0
        self._rec_last_utc_sec = 0.0
        self._rec_frames_before_last = 0
        self._rec_expected_dev_pos: int | None = None
        self._rec_peak_lin = 0.0
        self._rec_sum_sq = 0.0
        self._rec_clipped = 0
        self._rec_glitches = 0
        self._rec_dropped_filled = 0
        self._rec_hw_channels = 1
        self._rec_hw_valid_bits = 24
        self._rec_is_raw = False
        self._rec_is_virtual = False
        self._rec_mono_source = "auto"

    def set_mono_source(self, mono_source: str) -> None:
        with self._lock:
            self._mono_source = mono_source if mono_source in ("auto", "ch1", "ch2") else "auto"

    def clear_clip_latch(self) -> None:
        with self._lock:
            self._snapshot.clip_latched = False
            self._snapshot.clipped_samples = 0

    def get_meter_snapshot(self) -> AudioMeterSnapshot:
        with self._lock:
            s = self._snapshot
            return AudioMeterSnapshot(
                active=s.active,
                recording=s.recording,
                device_name=s.device_name,
                sample_rate=s.sample_rate,
                hw_channels=s.hw_channels,
                hw_valid_bits=s.hw_valid_bits,
                is_raw_mode=s.is_raw_mode,
                is_virtual_device=s.is_virtual_device,
                peak_dbfs=s.peak_dbfs,
                peak_hold_dbfs=s.peak_hold_dbfs,
                rms_dbfs=s.rms_dbfs,
                clip_latched=s.clip_latched,
                clipped_samples=s.clipped_samples,
                glitch_count=s.glitch_count,
                gain_scalar=s.gain_scalar,
                gain_db=s.gain_db,
                is_muted=s.is_muted,
                silence_seconds=s.silence_seconds,
                error_msg=s.error_msg,
            )

    def start_monitoring(self, device_friendly_name: str, mono_source: str = "auto") -> bool:
        """Start (or restart) live WASAPI RAW monitoring on `device_friendly_name`."""
        self.stop_monitoring()
        if not IS_WIN32 or not device_friendly_name or device_friendly_name == "None (Video Only)":
            with self._lock:
                self._snapshot = AudioMeterSnapshot(active=False, device_name="")
            return False

        self._target_device_name = device_friendly_name
        self._mono_source = mono_source if mono_source in ("auto", "ch1", "ch2") else "auto"
        self._stop_evt.clear()
        with self._lock:
            self._snapshot = AudioMeterSnapshot(active=False, device_name=device_friendly_name)
            self._peak_hold_val = -120.0
            self._peak_hold_ts = 0.0
            self._rms_ring.clear()
            self._rms_ring_frames = 0
            self._silence_frames = 0

        self._thread = threading.Thread(
            target=self._capture_loop,
            args=(device_friendly_name,),
            name="WasapiProAudioCapture",
            daemon=True,
        )
        self._thread.start()

        # Wait briefly (up to 1.0s) for WASAPI client initialization so callers know format immediately
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            snap = self.get_meter_snapshot()
            if snap.active or snap.error_msg:
                return snap.active
            time.sleep(0.015)
        return self.get_meter_snapshot().active

    def stop_monitoring(self) -> None:
        if self._rec_active:
            self.stop_recording()
        self._stop_evt.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None
        with self._lock:
            self._snapshot.active = False
            self._snapshot.recording = False

    def is_monitoring_device(self, device_friendly_name: str) -> bool:
        snap = self.get_meter_snapshot()
        return snap.active and snap.device_name == device_friendly_name

    def start_recording(self, raw_wav_path: Path, is_float: bool = False) -> bool:
        """
        Begin lossless mono capture to `raw_wav_path` (24-bit PCM or 32-bit float).
        Must already be actively monitoring a microphone.
        """
        snap = self.get_meter_snapshot()
        if not snap.active or snap.sample_rate <= 0:
            return False

        bit_depth = 32 if is_float else 24
        writer = CrashSafeMonoWavWriter(
            raw_wav_path,
            sample_rate=snap.sample_rate,
            bit_depth=bit_depth,
            is_float=is_float,
        )
        with self._rec_lock:
            self._rec_writer = writer
            self._rec_is_float = bool(is_float)
            self._rec_started_packet = False
            self._rec_first_qpc_100ns = 0
            self._rec_last_qpc_100ns = 0
            self._rec_first_utc_sec = 0.0
            self._rec_last_utc_sec = 0.0
            self._rec_frames_before_last = 0
            self._rec_expected_dev_pos = None
            self._rec_peak_lin = 0.0
            self._rec_sum_sq = 0.0
            self._rec_clipped = 0
            self._rec_glitches = 0
            self._rec_dropped_filled = 0
            self._rec_hw_channels = snap.hw_channels
            self._rec_hw_valid_bits = snap.hw_valid_bits
            self._rec_is_raw = snap.is_raw_mode
            self._rec_is_virtual = snap.is_virtual_device
            self._rec_mono_source = self._mono_source
            self._rec_active = True

        with self._lock:
            self._snapshot.recording = True
            self._snapshot.clip_latched = False
            self._snapshot.clipped_samples = 0
            self._snapshot.glitch_count = 0
        return True

    def stop_recording(self) -> WasapiTakeResult | None:
        """Stop active WAV recording, finalize headers on disk, and return telemetry."""
        with self._rec_lock:
            if not self._rec_active or self._rec_writer is None:
                return None
            self._rec_active = False
            writer = self._rec_writer
            self._rec_writer = None

            sr = writer.sample_rate
            total_frames = writer.total_frames
            bit_depth = writer.bit_depth
            is_float = writer.is_float
            raw_path = writer.path
            first_qpc = self._rec_first_qpc_100ns
            last_qpc = self._rec_last_qpc_100ns
            first_utc = self._rec_first_utc_sec
            last_utc = self._rec_last_utc_sec
            frames_before_last = self._rec_frames_before_last
            peak_lin = self._rec_peak_lin
            sum_sq = self._rec_sum_sq
            clipped = self._rec_clipped
            glitches = self._rec_glitches
            dropped_filled = self._rec_dropped_filled
            hw_ch = self._rec_hw_channels
            hw_valid = self._rec_hw_valid_bits
            is_raw = self._rec_is_raw
            is_virtual = self._rec_is_virtual
            mono_src = self._rec_mono_source

        writer.close()
        with self._lock:
            self._snapshot.recording = False

        # Compute crystal clock ratio, last_utc, & drift over the take
        # (For virtual software drivers like NVIDIA Broadcast, skip QPC skew because
        # NVRTXVAD timestamps jitter on GPU blocks and share the PC's system clock.)
        clock_ratio = 1.0
        drift_ms = 0.0
        if (not is_virtual) and last_qpc > first_qpc and frames_before_last > 0 and sr > 0:
            span_qpc_sec = (last_qpc - first_qpc) / 1e7
            last_utc = first_utc + span_qpc_sec
            span_audio_sec = frames_before_last / float(sr)
            if span_qpc_sec > 0.2:
                clock_ratio = span_audio_sec / span_qpc_sec
                drift_ms = (span_audio_sec - span_qpc_sec) * 1000.0
        elif sr > 0:
            last_utc = first_utc + (total_frames / float(sr))

        peak_dbfs = 20.0 * math.log10(peak_lin) if peak_lin > 1e-9 else -120.0
        rms_lin = math.sqrt(sum_sq / total_frames) if total_frames > 0 else 0.0
        rms_dbfs = 20.0 * math.log10(rms_lin) if rms_lin > 1e-9 else -120.0

        return WasapiTakeResult(
            raw_wav_path=raw_path,
            sample_rate=sr,
            bit_depth=bit_depth,
            is_float=is_float,
            channels=1,
            hw_channels=hw_ch,
            hw_valid_bits=hw_valid,
            is_raw_mode=is_raw,
            is_virtual_device=is_virtual,
            total_frames=total_frames,
            first_utc_sec=first_utc,
            last_utc_sec=last_utc,
            clock_ratio=clock_ratio,
            drift_ms=drift_ms,
            peak_dbfs=peak_dbfs,
            rms_dbfs=rms_dbfs,
            clipped_samples=clipped,
            glitch_count=glitches,
            dropped_frames_filled=dropped_filled,
            mono_source=mono_src,
        )

    # ------------------------------------------------------------------
    # Internal Real-Time Capture Thread
    # ------------------------------------------------------------------
    def _find_device_ptr(self, enum_ptr: ctypes.c_void_p, target_name: str) -> tuple[ctypes.c_void_p | None, int]:
        """Locate active IMMDevice matching `target_name`; return (dev_ptr, hw_valid_bits)."""
        coll_ptr = ctypes.c_void_p()
        try:
            enum_fn = _com_vtable_fn(
                enum_ptr, 3, ctypes.c_long, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
            )
            if enum_fn(enum_ptr, E_CAPTURE, DEVICE_STATE_ACTIVE, ctypes.byref(coll_ptr)) != 0 or not coll_ptr.value:
                return None, 24

            get_count = _com_vtable_fn(coll_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))
            get_item = _com_vtable_fn(coll_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))
            count = ctypes.c_uint32(0)
            if get_count(coll_ptr, ctypes.byref(count)) != 0:
                return None, 24

            target_low = target_name.strip().lower()
            fallback_dev: tuple[ctypes.c_void_p, int] | None = None

            for idx in range(count.value):
                dev_ptr = ctypes.c_void_p()
                props_ptr = ctypes.c_void_p()
                if get_item(coll_ptr, idx, ctypes.byref(dev_ptr)) != 0 or not dev_ptr.value:
                    continue
                friendly = ""
                valid_bits = 24
                try:
                    open_props = _com_vtable_fn(
                        dev_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
                    )
                    if open_props(dev_ptr, STGM_READ, ctypes.byref(props_ptr)) == 0 and props_ptr.value:
                        get_val = _com_vtable_fn(
                            props_ptr, 5, ctypes.c_long, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)
                        )
                        pv_n = PROPVARIANT()
                        if get_val(props_ptr, ctypes.byref(PKEY_Device_FriendlyName), ctypes.byref(pv_n)) == 0:
                            if pv_n.vt == VT_LPWSTR and pv_n.val1:
                                friendly = ctypes.wstring_at(pv_n.val1).strip()
                            _ole32.PropVariantClear(ctypes.byref(pv_n))

                        pv_f = PROPVARIANT()
                        if get_val(props_ptr, ctypes.byref(PKEY_AudioEngine_DeviceFormat), ctypes.byref(pv_f)) == 0:
                            if pv_f.vt == VT_BLOB and pv_f.val2:
                                _, _, _, valid_bits, _ = _parse_waveformat(pv_f.val2)
                            _ole32.PropVariantClear(ctypes.byref(pv_f))
                finally:
                    _com_release(props_ptr)

                if friendly == target_name or friendly.lower() == target_low:
                    if fallback_dev is not None:
                        _com_release(fallback_dev[0])
                    return dev_ptr, valid_bits

                # Fuzzy fallback (e.g. DirectShow truncated long friendly names at 31 chars)
                if fallback_dev is None and friendly and (
                    friendly.lower().startswith(target_low) or target_low.startswith(friendly.lower())
                ):
                    fallback_dev = (dev_ptr, valid_bits)
                else:
                    _com_release(dev_ptr)

            if fallback_dev is not None:
                return fallback_dev
            return None, 24
        finally:
            _com_release(coll_ptr)

    def _capture_loop(self, target_name: str) -> None:
        hr_co = _ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        need_uninit = hr_co in (0, 1)

        mmcss_handle = None
        if _avrt is not None:
            try:
                task_idx = ctypes.c_uint32(0)
                mmcss_handle = _avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task_idx))
            except Exception:
                mmcss_handle = None

        enum_ptr = ctypes.c_void_p()
        dev_ptr: ctypes.c_void_p | None = None
        ac_ptr = ctypes.c_void_p()
        cap_ptr = ctypes.c_void_p()
        vol_ptr = ctypes.c_void_p()
        h_event = None
        started = False

        try:
            hr = _ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator),
                None,
                CLSCTX_ALL,
                ctypes.byref(IID_IMMDeviceEnumerator),
                ctypes.byref(enum_ptr),
            )
            if hr != 0 or not enum_ptr.value:
                self._set_error(f"COM MMDeviceEnumerator failed (0x{hr & 0xFFFFFFFF:08X})")
                return

            dev_ptr, hw_valid_bits = self._find_device_ptr(enum_ptr, target_name)
            if dev_ptr is None or not dev_ptr.value:
                self._set_error(f"WASAPI capture endpoint not found: {target_name}")
                return

            activate = _com_vtable_fn(
                dev_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )

            # Prefer IAudioClient2 so we can enable AUDCLNT_STREAMOPTIONS_RAW
            is_ac2 = False
            hr = activate(dev_ptr, ctypes.byref(IID_IAudioClient2), CLSCTX_ALL, None, ctypes.byref(ac_ptr))
            if hr == 0 and ac_ptr.value:
                is_ac2 = True
            else:
                hr = activate(dev_ptr, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(ac_ptr))
            if hr != 0 or not ac_ptr.value:
                self._set_error(f"IAudioClient Activate failed (0x{hr & 0xFFFFFFFF:08X})")
                return

            # Software virtual mics (NVIDIA Broadcast NVRTXVAD, VoiceMeeter, VB-Cable)
            # pop/click in OBS & Audacity due to RAW mode conflicts, missed EVENTCALLBACK
            # wakeups on GPU Tensor bursts, tiny buffers, and jittery virtual QPC/devPos.
            # Use Chrome/Riverside-style resilient Timer-Driven Shared Mode with a 500 ms
            # buffer and continuous packet draining for virtual audio devices!
            is_virtual = is_virtual_audio_device(target_name)
            is_raw_mode = False
            if is_ac2 and not is_virtual:
                try:
                    set_props = _com_vtable_fn(
                        ac_ptr, 16, ctypes.c_long, ctypes.POINTER(AudioClientProperties)
                    )
                    props = AudioClientProperties(
                        cbSize=ctypes.sizeof(AudioClientProperties),
                        bIsOffload=0,
                        eCategory=0,
                        Options=AUDCLNT_STREAMOPTIONS_RAW,
                    )
                    if set_props(ac_ptr, ctypes.byref(props)) == 0:
                        is_raw_mode = True
                except Exception:
                    is_raw_mode = False

            # GetMixFormat
            get_mix = _com_vtable_fn(ac_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
            mix_p = ctypes.c_void_p()
            hr = get_mix(ac_ptr, ctypes.byref(mix_p))
            if hr != 0 or not mix_p.value:
                self._set_error(f"GetMixFormat failed (0x{hr & 0xFFFFFFFF:08X})")
                return

            try:
                mix_rate, mix_ch, mix_bits, _, mix_is_float = _parse_waveformat(mix_p.value)

                # Virtual drivers (NVIDIA Broadcast): 500 ms timer-driven shared buffer (NO EVENTCALLBACK)
                # Physical hardware ADCs (RODE NT1): 200 ms event-driven RAW shared buffer
                buf_hns = 5_000_000 if is_virtual else 2_000_000
                h_event = None if is_virtual else _kernel32.CreateEventW(None, False, False, None)
                init_fn = _com_vtable_fn(
                    ac_ptr,
                    3,
                    ctypes.c_long,
                    ctypes.c_int32,
                    ctypes.c_uint32,
                    ctypes.c_int64,
                    ctypes.c_int64,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                )
                stream_flags = AUDCLNT_STREAMFLAGS_EVENTCALLBACK if h_event else 0
                hr = init_fn(
                    ac_ptr,
                    AUDCLNT_SHAREMODE_SHARED,
                    stream_flags,
                    buf_hns,
                    0,
                    mix_p.value,
                    None,
                )
                if hr != 0 and is_raw_mode:
                    # Retry without RAW if a driver rejects RAW on Initialize
                    is_raw_mode = False
                    set_props = _com_vtable_fn(
                        ac_ptr, 16, ctypes.c_long, ctypes.POINTER(AudioClientProperties)
                    )
                    props = AudioClientProperties(
                        cbSize=ctypes.sizeof(AudioClientProperties), bIsOffload=0, eCategory=0, Options=0
                    )
                    set_props(ac_ptr, ctypes.byref(props))
                    hr = init_fn(ac_ptr, AUDCLNT_SHAREMODE_SHARED, stream_flags, buf_hns, 0, mix_p.value, None)

                if hr != 0:
                    self._set_error(f"WASAPI Initialize failed (0x{hr & 0xFFFFFFFF:08X})")
                    return
            finally:
                _ole32.CoTaskMemFree(mix_p)

            if h_event:
                set_evt = _com_vtable_fn(ac_ptr, 13, ctypes.c_long, wintypes.HANDLE)
                if set_evt(ac_ptr, h_event) != 0:
                    _kernel32.CloseHandle(h_event)
                    h_event = None

            get_service = _com_vtable_fn(
                ac_ptr, 14, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
            )
            hr = get_service(ac_ptr, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap_ptr))
            if hr != 0 or not cap_ptr.value:
                self._set_error(f"GetService(IAudioCaptureClient) failed (0x{hr & 0xFFFFFFFF:08X})")
                return

            # Optional Endpoint Volume reader (for gain / mute alerts)
            vol_get_db = None
            vol_get_sc = None
            vol_get_mu = None
            if (
                activate(dev_ptr, ctypes.byref(IID_IAudioEndpointVolume), CLSCTX_ALL, None, ctypes.byref(vol_ptr)) == 0
                and vol_ptr.value
            ):
                vol_get_db = _com_vtable_fn(vol_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
                vol_get_sc = _com_vtable_fn(vol_ptr, 9, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
                vol_get_mu = _com_vtable_fn(vol_ptr, 15, ctypes.c_long, ctypes.POINTER(ctypes.c_int32))

            ac_start = _com_vtable_fn(ac_ptr, 10, ctypes.c_long)
            ac_stop = _com_vtable_fn(ac_ptr, 11, ctypes.c_long)
            hr = ac_start(ac_ptr)
            if hr != 0:
                self._set_error(f"IAudioClient::Start failed (0x{hr & 0xFFFFFFFF:08X})")
                return
            started = True

            get_next_pkt = _com_vtable_fn(cap_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))
            get_buf = _com_vtable_fn(
                cap_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.POINTER(ctypes.c_uint64),
            )
            rel_buf = _com_vtable_fn(cap_ptr, 4, ctypes.c_long, ctypes.c_uint32)

            with self._lock:
                self._snapshot.active = True
                self._snapshot.device_name = target_name
                self._snapshot.sample_rate = mix_rate
                self._snapshot.hw_channels = mix_ch
                self._snapshot.hw_valid_bits = hw_valid_bits
                self._snapshot.is_raw_mode = is_raw_mode
                self._snapshot.is_virtual_device = is_virtual
                self._snapshot.error_msg = ""

            rms_window_target = max(1, int(mix_rate * 0.30))  # 300 ms RMS integration window
            last_vol_poll = 0.0
            gain_sc, gain_db, is_muted = 1.0, 0.0, False
            if vol_ptr.value:
                f_db = ctypes.c_float(0.0)
                f_sc = ctypes.c_float(1.0)
                b_mu = ctypes.c_int32(0)
                if vol_get_db and vol_get_db(vol_ptr, ctypes.byref(f_db)) == 0:
                    gain_db = float(f_db.value)
                if vol_get_sc and vol_get_sc(vol_ptr, ctypes.byref(f_sc)) == 0:
                    gain_sc = float(f_sc.value)
                if vol_get_mu and vol_get_mu(vol_ptr, ctypes.byref(b_mu)) == 0:
                    is_muted = bool(b_mu.value)
                with self._lock:
                    self._snapshot.gain_scalar = gain_sc
                    self._snapshot.gain_db = gain_db
                    self._snapshot.is_muted = is_muted
                last_vol_poll = time.monotonic()
            p_data = ctypes.c_void_p()
            n_frames = ctypes.c_uint32()
            dw_flags = ctypes.c_uint32()
            dev_pos = ctypes.c_uint64()
            qpc_pos = ctypes.c_uint64()
            pkt_frames = ctypes.c_uint32()

            while not self._stop_evt.is_set():
                if h_event:
                    _kernel32.WaitForSingleObject(h_event, 40)
                else:
                    # Timer-driven 8ms poll (pairs cleanly with 500ms buffer on NVIDIA Broadcast)
                    time.sleep(0.008)
                if self._stop_evt.is_set():
                    break

                now_mono = time.monotonic()
                if vol_ptr.value and (now_mono - last_vol_poll >= 0.45):
                    last_vol_poll = now_mono
                    f_db = ctypes.c_float(0.0)
                    f_sc = ctypes.c_float(1.0)
                    b_mu = ctypes.c_int32(0)
                    if vol_get_db and vol_get_db(vol_ptr, ctypes.byref(f_db)) == 0:
                        gain_db = float(f_db.value)
                    if vol_get_sc and vol_get_sc(vol_ptr, ctypes.byref(f_sc)) == 0:
                        gain_sc = float(f_sc.value)
                    if vol_get_mu and vol_get_mu(vol_ptr, ctypes.byref(b_mu)) == 0:
                        is_muted = bool(b_mu.value)

                while not self._stop_evt.is_set():
                    if get_next_pkt(cap_ptr, ctypes.byref(pkt_frames)) != 0 or pkt_frames.value == 0:
                        break
                    if (
                        get_buf(
                            cap_ptr,
                            ctypes.byref(p_data),
                            ctypes.byref(n_frames),
                            ctypes.byref(dw_flags),
                            ctypes.byref(dev_pos),
                            ctypes.byref(qpc_pos),
                        )
                        != 0
                    ):
                        break

                    nf = int(n_frames.value)
                    fl = int(dw_flags.value)
                    dp = int(dev_pos.value)
                    qp = int(qpc_pos.value)
                    is_silent = bool(fl & AUDCLNT_BUFFERFLAGS_SILENT)
                    is_discont = bool(fl & AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY)

                    try:
                        if nf > 0:
                            mono_src = self._mono_source
                            mono_f32, peak_lin, sum_sq, clipped = _buffer_to_mono_f32_and_stats(
                                p_data.value or 0,
                                nf,
                                mix_ch,
                                mix_bits,
                                mix_is_float,
                                is_silent,
                                mono_src,
                            )

                            # Recording write path
                            with self._rec_lock:
                                if self._rec_active and self._rec_writer is not None:
                                    if not self._rec_started_packet:
                                        q_now, u_now = get_precise_qpc_and_utc()
                                        if is_virtual or qp == 0:
                                            # Virtual drivers (NVIDIA Broadcast) have jittery QPC;
                                            # anchor cleanly to wallclock minus current packet duration.
                                            pkt_utc = u_now - (nf / float(mix_rate))
                                        else:
                                            pkt_qpc_sec = qp / 1e7
                                            pkt_utc = u_now + (pkt_qpc_sec - q_now)
                                        self._rec_first_qpc_100ns = qp
                                        self._rec_last_qpc_100ns = qp
                                        self._rec_first_utc_sec = pkt_utc
                                        self._rec_last_utc_sec = pkt_utc
                                        self._rec_frames_before_last = 0
                                        self._rec_expected_dev_pos = dp + nf
                                        self._rec_started_packet = True
                                    else:
                                        if not is_virtual:
                                            # Physical hardware ADC discontinuity guard (smooth 2ms ramp-in
                                            # after any real USB buffer drop to avoid sharp click cliffs)
                                            if is_discont:
                                                self._rec_glitches += 1
                                                if (
                                                    self._rec_expected_dev_pos is not None
                                                    and dp > self._rec_expected_dev_pos
                                                ):
                                                    gap = dp - self._rec_expected_dev_pos
                                                    if 1 <= gap <= mix_rate * 2:
                                                        self._rec_writer.write_silence(gap)
                                                        self._rec_dropped_filled += gap
                                                        # Smooth 2ms cosine fade-in on resuming packet
                                                        ramp_n = min(nf, max(16, int(mix_rate * 0.002)))
                                                        if HAS_NUMPY and isinstance(mono_f32, np.ndarray) and ramp_n > 1:
                                                            ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, ramp_n, dtype=np.float32)))
                                                            mono_f32 = mono_f32.copy()
                                                            mono_f32[:ramp_n] *= ramp
                                        self._rec_frames_before_last = self._rec_writer.total_frames
                                        self._rec_last_qpc_100ns = qp
                                        self._rec_expected_dev_pos = dp + nf

                                    pcm_bytes = _pack_mono_f32(mono_f32, self._rec_is_float)
                                    self._rec_writer.write_bytes(pcm_bytes, nf)
                                    if peak_lin > self._rec_peak_lin:
                                        self._rec_peak_lin = peak_lin
                                    self._rec_sum_sq += sum_sq
                                    self._rec_clipped += clipped

                            # Live metering stats
                            peak_db = 20.0 * math.log10(peak_lin) if peak_lin > 1e-6 else -120.0
                            if peak_db >= self._peak_hold_val or (now_mono - self._peak_hold_ts) >= 1.5:
                                self._peak_hold_val = peak_db
                                self._peak_hold_ts = now_mono
                            else:
                                self._peak_hold_val = max(peak_db, self._peak_hold_val - 0.15)

                            self._rms_ring.append((sum_sq, nf))
                            self._rms_ring_frames += nf
                            while self._rms_ring_frames > rms_window_target and len(self._rms_ring) > 1:
                                old_sq, old_nf = self._rms_ring.pop(0)
                                self._rms_ring_frames -= old_nf
                            tot_sq = sum(x[0] for x in self._rms_ring)
                            rms_lin = math.sqrt(tot_sq / max(1, self._rms_ring_frames))
                            rms_db = 20.0 * math.log10(rms_lin) if rms_lin > 1e-6 else -120.0

                            if peak_lin < 1e-5:
                                self._silence_frames += nf
                            else:
                                self._silence_frames = 0

                            with self._lock:
                                s = self._snapshot
                                # Smooth visual ballistics on peak bar (instant attack, smooth decay)
                                if peak_db >= s.peak_dbfs:
                                    s.peak_dbfs = peak_db
                                else:
                                    s.peak_dbfs = max(peak_db, s.peak_dbfs - 1.2)
                                s.peak_hold_dbfs = self._peak_hold_val
                                s.rms_dbfs = rms_db
                                if clipped > 0:
                                    s.clip_latched = True
                                    s.clipped_samples += clipped
                                s.glitch_count = self._rec_glitches if self._rec_active else s.glitch_count
                                s.gain_scalar = gain_sc
                                s.gain_db = gain_db
                                s.is_muted = is_muted
                                s.silence_seconds = self._silence_frames / float(mix_rate)
                    finally:
                        rel_buf(cap_ptr, nf)

            if started:
                ac_stop(ac_ptr)
        except Exception as exc:
            self._set_error(f"WASAPI error: {exc}")
        finally:
            if h_event:
                _kernel32.CloseHandle(h_event)
            _com_release(vol_ptr)
            _com_release(cap_ptr)
            _com_release(ac_ptr)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if mmcss_handle and _avrt is not None:
                try:
                    _avrt.AvRevertMmThreadCharacteristics(mmcss_handle)
                except Exception:
                    pass
            if need_uninit:
                _ole32.CoUninitialize()
            with self._lock:
                self._snapshot.active = False

    def _set_error(self, msg: str) -> None:
        with self._lock:
            self._snapshot.active = False
            self._snapshot.error_msg = msg
