# Engineering & Studio Notes — What Worked & What Didn't

Reference log of verified audio, video, USB, and room-acoustics findings for `SimpleWebCamApp` on David's recording rig (**Razer Kiyo Pro Ultra**, **RØDE NT1 5th Gen** with **RØDE Central**, Windows 10, NVIDIA NVENC).

---

## 1. Audio Capture & Sync (`wasapi_audio.py`)

### What Worked
- **Native Win32 WASAPI RAW mono capture (`AUDCLNT_STREAMOPTIONS_RAW`):** Bypasses Windows APOs and resamplers, capturing bit-exact **single-channel mono 24-bit PCM / 48 kHz** (or 32-bit float) directly from the RØDE NT1 ADC (verified 100.00% bit-exact).
- **Hardware QPC / UTC sync + crystal clock-drift lock:** Aligns raw WAV audio to FFmpeg video start timestamps and compensates long-take clock skew via video timescale (`-itsscale`) so audio is never resampled.
- **Lossless containers + untouched backups:** Muxes lossless mono into `.mov` (`pcm_s24le`), `.mp4` (`alac`), or `.mkv` (`pcm_s24le` / `flac`), saves a synced `.wav` sidecar, and preserves an untouched `*_raw.wav` backup whenever Auto-Level is enabled.
- **NVIDIA Broadcast (`NVRTXVAD`) Anti-Click Mode:** Auto-detects virtual GPU audio drivers, switches to a **500 ms timer-driven capture buffer**, and skips QPC drift skew on virtual devices — eliminating the pops/clicks that OBS and Audacity suffer with NVIDIA Broadcast.
- **Live studio dBFS meter & clip telemetry:** Real-time Peak, RMS, Peak Hold, Mute Alert, and raw ADC clip counter. *(Note: loud hand claps near the mic legitimately hit `0.0 dBFS` and trigger `RAW INPUT CLIPPED` even when normal speech peaks cleanly around `-5 dBFS`.)*

### What Didn't Work
- **DirectShow (`dshow`) audio capture:** Falls back to Windows-processed 16-bit audio and drifts/glitches on virtual devices. Kept only as an automatic fallback if WASAPI fails.
- **Low-latency event-driven WASAPI buffers with NVIDIA Broadcast:** Causes audible pops/clicks because GPU denoising outputs frames in irregular bursts.

---

## 2. Audio Loudness, EQ & Compression (`audio_mastering.py`)

### What Worked
- **Pure Transparent Two-Pass EBU R128 Loudness Leveling (`YouTube Loudness -14 LUFS · Pure Gain + Limiter`):**
  - **Pass 1:** Native-rate 48 kHz `ebur128` loudness measurement.
  - **Pass 2:** **Constant linear gain** (`volume=+X.XX dB`) across the whole take + **2× oversampled (`96 kHz` `soxr`) fast lookahead True-Peak safety ceiling** (`alimiter=limit=-1.2dB:attack=2:release=20:level=false:asc=false`).
  - **Zero EQ, zero extra compressor, zero de-esser, zero extra gate.**
  - Verified on a clean raw morning take (`-19.9 LUFS` → **`-14.1 LUFS`, `TP = -1.0 dBTP`, 0 clips**, crest factor preserved `11.6 → 11.1 dB`, ~5–7 s for 20 minutes).
- **Non-destructive `Level Existing File...`:** Levels any existing `.mp4` / `.mov` / `.mkv` / `.wav` to `*_leveled.<ext>` with `-c:v copy` (zero video re-encoding).

### What Didn't Work (Do Not Re-Add)
- **Software EQ + extra compressor + de-esser + gate on top of RØDE Central:**
  - RØDE Central's hardware APHEX compressor + Aural Exciter already keeps speech tightly controlled (`LRA ≈ 2.8 LU`) with clean top-end clarity.
  - Stacking a 7-band EQ (`+1.5 dB` at 115 Hz + mid scoop) plus FFmpeg `acompressor`, `deesser`, and `agate` caused double-compression and V-shaped tonal coloration (**`+10 to +12 dB` boomier at `80–100 Hz`** and **`+4 dB` sharper at `5–10 kHz`**), sounding noticeably muddier than the raw RØDE take.
- **FFmpeg `loudnorm` filter:** Fell back to dynamic mode (audible volume pumping) and took ~47 seconds for a 20-minute recording due to internal 192 kHz resampling.
- **Non-oversampled `alimiter`:** Allowed inter-sample True Peak overs (`+1.3 dBTP` even with `limit=-1.3 dB`). Fixed permanently by 2× `soxr` oversampling before limiting.
- **Slow limiter release (`attack=5ms / release=50ms`):** Ducked vocal syllable bodies more than needed; tightening to `attack=2ms / release=20ms` keeps transient crispness intact while preventing clipping.

---

## 3. Video Sharpness, Focus, USB 3.0 & Viewfinder (`uvc_camera.py`, `simple_4k_recorder-v4.py`)

### What Worked
- **Dedicated USB-C to USB-C 5 Gbps cable + SuperSpeed port:** Moved the Razer Kiyo Pro Ultra onto `USB 3.0 SuperSpeed · Port 1`. Header badge checks `IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2` flags (legacy `EX` caps reported speed at `2` on Intel xHCI).
- **Live UVC Manual Focus slider + 1:1 Center Focus-Check Zoom (Eyes):** Eliminates softness caused by camera autofocus locking onto the RØDE pop filter in front of the speaker.
- **Rec.709 color-range signaling** on the NVENC H.264 encoder.
- **Hardened Preview → Record handoff:** Async transition with 1.2 s USB 3.0 settle delay, `32M` probesize (for 12.4 MB/frame 4K NV12), and native `nv12` input into NVENC — resolved Intel Z490 xHCI reset crashes (`LKD_0x144_COMMAND_ABORT_FAILED_USBXHCI`).
- **Downsampled `640×360` low-lag recording viewfinder:** Uses `-fflags nobuffer` and zero-B-frame/zero-delay encoder flags (`-bf 0 -delay 0`) to keep live preview responsive during 4K recording.
- **Isolated `ctypes.WinDLL(...)` instances per module:** Prevents `ole32` `argtypes` (`LP_GUID`) collisions between `wasapi_audio.py` and `uvc_camera.py`.

### What Didn't Work
- **Auto Focus with a boom mic / pop filter in frame:** Front-focuses on the pop filter, leaving the face soft even at 4K.
- **Instant Preview → Record camera reopen on USB 3.0 without settle delay:** Triggered Intel xHCI command-abort timeouts and temporarily dropped the camera device.
- **Shared global `ctypes.windll.ole32` across COM modules:** Caused intermittent `TypeError` pointer signature clashes.

---

## 4. Room Acoustics & Mic Placement

### Measured Room Fingerprint (11 Claps + 44 Min Speech)
- **Calculated structural dimensions:** ~**13.0 × 8.5 × 8.0 ft** (~900 ft³, Schroeder frequency ~235 Hz).
- **Existing treatment (7 industrial sound blankets + gobos + overhead desk sound cloud):** Crushes high-frequency reflections (`2–8 kHz`) to **`23–37 ms` EDT** (`RT60 ≈ 0.08–0.10 s`) at the calibrated desk spot.
- **Remaining physical low-end modes:** `43.9 Hz`, `65.9 Hz`, `72.5 Hz`, `131.5 Hz` (strongest — 3:2 length-to-width collision), `170 Hz`, `199 Hz`, `351 Hz`, `396 Hz`. Thin porous blankets cannot damp `< 250 Hz` because $\lambda/4$ at `131.5 Hz` is `25.7 in`.

### What Worked
- **Keeping the mic in the original triangulated desk position directly beneath the overhead sound cloud:** Produced the cleanest midrange balance, lowest `80–100 Hz` boom, and driest early reflections.
- **Future physical upgrades (if ever wanted):** Deep floor-to-ceiling corner broadband bass traps (`16–24 in` Rockwool superchunks or angled gobos straddling 90° vertical corners with folded blankets stuffed behind them) or flush-mounted tuned limp-mass/membrane traps for `66–72 Hz` and `131.5 Hz`.

### What Didn't Work
- **Moving the mic temporarily out from under the ceiling sound cloud / blanket triangulation:** Although `200–400 Hz` clap ringing dropped `-3` to `-11.7 dB`, moving out of the calibrated acoustic pocket caused `66–131.5 Hz` bass modes to jump `+9 to +13 dB`, `80–100 Hz` speech boom to jump `+7.5 to +12.5 dB`, `1.6–2 kHz` to dip `-3.2 dB`, and `800–1000 Hz` early reflections to jump from `50–56 ms` to `174–198 ms` EDT.
