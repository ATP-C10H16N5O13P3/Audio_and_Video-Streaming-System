# Audio and Video Streaming System
**V4L2 Raw MJPEG Capture, PulseAudio/PipeWire Multi-Input Audio Bridge & Hardware-Synced Encoder**

### Purpose

A high-precision, low-overhead Linux media capture, audio routing, and synchronization suite.
Made for RLdragon / the Research and Theorize Mythology Club to stream/share screen to Vesktop (Discord).

---

### Key Features

* **Minimalistic GUI Control Panel (`app.py`):** Unified PyQt5 dark-mode dashboard with a **Summary** page, a **hideable dual preview** (Real-Time vs. Streamed Output), dedicated tabs for Audio Bridge, Video Monitor, MP4 Encoder, and a filterable live log viewer.
* **Master Stream Delay:** Add global stream delay (`0–30s`) on top of both individual audio slot delays and video monitor delay from the Summary page.
* **Scene Pictures (Disconnect & Standby):**
  * **Disconnect Picture:** Automatically displays a custom picture (e.g., *Technical Difficulties*) whenever the camera disconnects or reconnects.
  * **Standby Picture:** Toggle a custom picture (e.g., *Starting Soon* / *BRB*) on demand — works even before starting the camera stream, while letting you check your live camera privately in the Real-Time preview.
* **Synchronized Master Record (`Record Audio + Video`):** Automatically starts both the Audio Bridge and Video Monitor (if idle) and records both audio and raw MJPEG video simultaneously.
* **Preview-First Video Monitor:** Viewing the delayed video monitor does **not** automatically record to disk until you explicitly start recording.
* **One-Click Microphone Reconnect:** Soft-restart any input slot (e.g. Slot 1 Microphone) without dropping the bridge or other inputs, plus a **Hard Reset Audio** button that re-initializes PortAudio & PulseAudio/PipeWire sinks after USB mic replugs or daemon restarts.
* **Hardware Timestamps & Drift-Free CFR/VFR Encoding:** Physical V4L2 driver timestamps (`v4l2_buffer`) combined with Matroska V2 timecodes (`mkvmerge`) and zero-overhead MJPEG piping into FFmpeg.

---

### Directory Structure

```text
.
├── app.py                    # Minimalistic PyQt5 GUI (Summary, Dual Preview, Audio, Video, Encode, Logs)
├── encode.py                 # Standalone precision V4L2 MJPEG CFR/VFR encoder
├── audio_stream.py           # PulseAudio/PipeWire multi-input audio bridge engine
├── video_stream.py           # Threaded V4L2 MJPEG capture & delayed monitor engine
├── av-stream-control.desktop # Desktop launcher for app.py
├── deprecated/
│   └── stream_cli.py         # [Deprecated] Legacy combined Audio + Video CLI (supports disconnect picture)
├── core/
│   ├── config_manager.py     # Atomic INI config loader/saver
│   └── logging_setup.py      # Centralized structured logging + thread-safe GUI log bus
├── gui/
│   ├── main_window.py        # Main PyQt5 control panel window
│   └── styles.py             # Minimalistic dark theme stylesheet
├── config/
│   ├── audio.config          # Audio routing, mix volumes/delays & recording settings
│   ├── video.config          # Camera, monitor, stream delay, scene pictures & encoder settings
│   └── config.md             # Full parameter reference
├── tests/
│   └── test_core.py          # Unit tests (stdlib unittest)
├── requirements.txt          # Python package dependencies
└── recordings/               # Output directory for audio & video sessions
    └── capture_YYYYMMDD_HHMMSS/
        ├── video.mjpeg       # Raw bitstream
        ├── timestamps.txt    # Kernel hardware timestamps
        └── output_synced.mp4 # Synchronized output video
```

---

### Prerequisites & Dependencies

#### 1. System Packages

```bash
# Debian / Ubuntu / Pop!_OS
sudo apt update && sudo apt install -y python3 python3-pip ffmpeg mkvtoolnix libv4l-dev pulseaudio-utils libportaudio2

# Arch Linux
sudo pacman -S python python-pip ffmpeg mkvtoolnix-cli libpulse portaudio

# Fedora
sudo dnf install -y python3 python3-pip ffmpeg mkvtoolnix pulseaudio-utils portaudio
```

#### 2. Python Packages & Permissions

```bash
pip install -r requirements.txt
sudo usermod -a -G video $USER  # Log out and back in to apply
```

---

### Usage Guide

#### Minimalistic GUI Control Panel (Recommended)

```bash
python3 app.py   # or `pyv app.py` if using the pyv environment
```

> **Note (Wayland + OpenCV):** `app.py` and `video_stream.py` automatically configure `QT_QPA_PLATFORM=wayland` on Wayland sessions and initialize PyQt5's own Qt plugins before importing `cv2`, preventing `opencv-python` from hijacking `QT_QPA_PLATFORM_PLUGIN_PATH`.

* **Hideable Dual Preview (Header Bar):** Click **Hide Preview / Show Preview** to toggle compact side-by-side **Real-Time (Live Camera)** and **Streamed Output (Delayed / Scene)** previews inside the app.
* **Summary Tab (Default):** Manage everything in one place — **Record Audio + Video**, **Start/Stop Audio + Video**, **Show Picture / Back to Live**, **Stream Delay** (added on top of both audio and video delays), **Restart Mic**, **Hard Reset Audio**, **Reconnect Cam**, live VU meters, delay `+/-0.5s` buttons, and **Encode Latest Capture**.
* **Audio Bridge Tab:** Full control over Slot 1 (Mic) & Slot 2 (Desktop/Loopback), live volume sliders, sync delays (ms), per-slot restart, recording format (`mp3`/`wav`), and config persistence.
* **Video Monitor Tab:** Pick a V4L2 camera, open the delayed preview window (does **not** auto-record), toggle video recording live, adjust video delay, configure **On Disconnect** and **Standby** pictures, toggle borders/fullscreen, or reconnect the camera.
* **Encode MP4 Tab:** Select any raw capture folder from `recordings/`, configure CFR/VFR mode, FPS, CRF, and preset, and encode in the background with progress & cancel support.
* **Logs Panel:** Always-visible, filterable (`ALL` / `INFO+` / `WARN+` / `ERROR` and by subsystem) live logs with Clear and Export buttons.

---

#### Separate Video Encoding (`encode.py`)

```bash
python3 encode.py recordings/capture_YYYYMMDD_HHMMSS [--mode cfr|vfr] [--fps 60] [--crf 18] [--preset fast]
```

---

#### Deprecated Combined CLI (`deprecated/stream_cli.py`)

Kept in `deprecated/` for legacy terminal use (prefer `app.py` for full features):

```bash
python3 deprecated/stream_cli.py [--disconnect-image /path/to/tech_difficulties.png] [--no-audio] [--no-video] [--audio-only] [--record]
```

Supports `disconnect-img <path|clear>` interactively alongside `start`, `stop`, `rec`, `restart`, `cam`, `delay`, `vol`, `ls`, `status`, and `q`/`qk`.

---

### Running Tests

```bash
python3 -m unittest discover -s tests -v   # or `pyv -m unittest discover -s tests -v`
```
