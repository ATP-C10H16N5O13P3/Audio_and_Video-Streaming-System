# Audio and Video Streaming System
**V4L2 Raw MJPEG Capture, PulseAudio/PipeWire Multi-Input Audio Bridge & Hardware-Synced Encoder**

### Purpose

A high-precision, low-overhead Linux media capture, audio routing, and synchronization suite.
Made for RLdragon / the Research and Theorize Mythology Club to stream/share screen to Vesktop (Discord).

---

### Key Features

* **Minimalistic GUI Control Panel (`app.py`):** Unified PyQt5 dark-mode dashboard with a **Summary** page to manage everything at a glance, plus dedicated tabs for Audio Bridge, Video Monitor, MP4 Encoder, and a filterable live log viewer.
* **Synchronized Master Record (`Record Audio + Video`):** Clicking Record automatically starts both the Audio Bridge and Video Monitor (if idle) and records both audio and raw MJPEG video simultaneously. Stopping recording keeps your live stream/preview running.
* **Preview-First Video Monitor:** Viewing the delayed video monitor does **not** automatically record to disk until you explicitly start recording.
* **One-Click Microphone Reconnect:** Soft-restart any input slot (e.g. Slot 1 Microphone) without dropping the bridge or other inputs, plus a **Hard Reset Audio** button that re-initializes PortAudio & PulseAudio/PipeWire sinks after USB mic replugs or daemon restarts.
* **Combined Audio + Video CLI (`stream_cli.py`):** Manage both Audio Bridge and Video Monitor from one interactive terminal, while keeping video encoding separate (`encode.py`).
* **Hardware Timestamps & Drift-Free CFR/VFR Encoding:** Physical V4L2 driver timestamps (`v4l2_buffer`) combined with Matroska V2 timecodes (`mkvmerge`) and zero-overhead MJPEG piping into FFmpeg.

---

### Directory Structure

```text
.
├── app.py                    # Minimalistic PyQt5 GUI (Summary, Audio, Video, Encode, Logs)
├── stream_cli.py             # Combined Audio + Video interactive CLI
├── encode.py                 # Standalone precision V4L2 MJPEG CFR/VFR encoder
├── audio_stream.py           # PulseAudio/PipeWire multi-input audio bridge engine
├── video_stream.py           # Threaded V4L2 MJPEG capture & delayed monitor engine
├── av-stream-control.desktop # Desktop launcher for app.py
├── core/
│   ├── config_manager.py     # Atomic INI config loader/saver
│   └── logging_setup.py      # Centralized structured logging + thread-safe GUI log bus
├── gui/
│   ├── main_window.py        # Main PyQt5 control panel window (Summary + tabs + Logs)
│   └── styles.py             # Minimalistic dark theme stylesheet
├── config/
│   ├── audio.config          # Audio routing, mix volumes/delays & recording settings
│   ├── video.config          # Camera, monitor & encoder settings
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

#### Option A: Minimalistic GUI Control Panel (Recommended)

```bash
python3 app.py   # or `pyv app.py` if using the pyv environment
```

> **Note (Wayland + OpenCV):** `app.py`, `stream_cli.py`, and `video_stream.py` automatically configure `QT_QPA_PLATFORM=wayland` on Wayland sessions and initialize PyQt5's own Qt plugins before importing `cv2`, preventing `opencv-python` from hijacking `QT_QPA_PLATFORM_PLUGIN_PATH`.

* **Summary Tab (Default):** Manage everything in one place — **Record Audio + Video** (auto-starts both audio & video and records both), **Start/Stop Audio + Video** (preview/live mode without auto-recording), **Restart Mic**, **Hard Reset Audio**, **Reconnect Cam**, live VU meters, delay `+/-0.5s` buttons, and **Encode Latest Capture**.
* **Audio Bridge Tab:** Full control over Slot 1 (Mic) & Slot 2 (Desktop/Loopback), live volume sliders, sync delays (ms), per-slot restart, recording format (`mp3`/`wav`), and config persistence.
* **Video Monitor Tab:** Pick a V4L2 camera, open the delayed preview window (does **not** auto-record), toggle video recording live, adjust delay, toggle borders/fullscreen, or reconnect the camera.
* **Encode MP4 Tab:** Select any raw capture folder from `recordings/`, configure CFR/VFR mode, FPS, CRF, and preset, and encode in the background with progress & cancel support.
* **Logs Panel:** Always-visible, filterable (`ALL` / `INFO+` / `WARN+` / `ERROR` and by subsystem) live logs with Clear and Export buttons.

---

#### Option B: Combined Audio + Video CLI (`stream_cli.py`)

Control both the Audio Bridge and Delayed Video Monitor from a single terminal (preview does not auto-record):

```bash
python3 stream_cli.py   # or `pyv stream_cli.py`
```

Optional flags:
* `--no-audio` — Do not auto-start Audio Bridge on launch
* `--no-video` — Do not auto-start Video Monitor on launch
* `--audio-only` — Run headless audio-only mode without Qt
* `--record` — Immediately start recording both audio and video on launch

Interactive commands:
* `start` / `stop` — Start or stop both Audio Bridge & Video Monitor (preview only)
* `audio start | stop` — Control Audio Bridge individually
* `video start | stop` — Control Video Monitor individually (preview only)
* `rec [all|audio|video] [mp3|wav]` — Toggle recording (`rec` starts/stops **both** audio & video, auto-starting streams if idle)
* `restart [1|2|all|hard]` — Restart microphone/input connection (`1` = Slot 1 Mic, `hard` = full PortAudio reset)
* `cam [select|reconnect]` — Select camera or force reconnect
* `delay <sec>` — Adjust live video monitor delay (e.g. `delay 1.5`)
* `vol <1|2> <value>` — Adjust live audio slot volume (e.g. `vol 1 1.2`)
* `set` — Configure audio input slots
* `ls` — List available PulseAudio/PipeWire sources & V4L2 cameras
* `status` — Show combined live status
* `q` / `qk` — Exit (`q` unloads virtual sink, `qk` preserves sink)

Video Monitor Window Hotkeys:

| Key | Action |
| --- | --- |
| `+` / `=` | Increase playback delay (+0.5s) |
| `-` / `_` | Decrease playback delay (-0.5s) |
| `B` | Toggle window borders |
| `F` | Toggle fullscreen |
| `C` | Toggle raw video recording |
| `R` | Force camera reconnect |
| `Q` / `Esc` | Close video monitor window |

---

#### Separate Video Encoding (`encode.py`)

Video encoding remains a dedicated standalone CLI tool (also accessible from the GUI **Encode MP4** tab):

```bash
python3 encode.py recordings/capture_YYYYMMDD_HHMMSS [--mode cfr|vfr] [--fps 60] [--crf 18] [--preset fast]
```

---

### Running Tests

```bash
python3 -m unittest discover -s tests -v   # or `pyv -m unittest discover -s tests -v`
```
