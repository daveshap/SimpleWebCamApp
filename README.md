# SimpleWebCamApp

I got tired of OBS constantly updating and being clunky and overkill. I just wanted a clean way to record webcam videos that was not as basic and useless as native apps.

- 4K support (easy control over verified hardware modes, resolution, bitrate, and Rec.709 color signaling)
- GPU acceleration (NVIDIA NVENC H.264/HEVC) + low-lag zero-copy GDI viewfinder
- Live UVC Manual Focus slider, 1:1 Eye-Line Focus-Check Zoom, and USB 3.0 SuperSpeed status indicator
- Native Win32 WASAPI RAW lossless single-channel mono audio (24-bit PCM / 32-bit float) with QPC crystal-drift sync, live studio dBFS meter, clip/mute telemetry, and NVIDIA Broadcast anti-click mode
- Transparent two-pass EBU R128 Auto-Leveling (`-14 LUFS` / `-13 LUFS` pure linear gain + 2× oversampled True-Peak safety limiter — zero EQ, zero extra compression) plus one-click `Level Existing File...`
- Fine-tune mic sync delay and export lossless `.mov`, `.mp4` (ALAC), or `.mkv` + synced Master `.WAV`

See [ENGINEERING_NOTES.md](ENGINEERING_NOTES.md) for the full log of what worked and what didn't across audio capture, loudness leveling, camera sharpness/USB 3.0 stability, and room acoustics.
