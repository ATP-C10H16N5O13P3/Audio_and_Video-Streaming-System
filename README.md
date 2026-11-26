# Audio and Video Streaming System
**V4L2 Raw MJPEG Capture, PulseAudio/PipeWire Multi-Input Audio Bridge & Hardware-Synced Encoder**

### Purpose

A high-precision, low-overhead Linux media capture, audio routing, and synchronization suite.
Made for RLdragon / the Research and Theorize Mythology Club to stream/share screen to Vesktop (Discord).

---

### Key Features

* **Minimalistic GUI Control Panel (`app.py`):** Unified PyQt5 dark-mode dashboard controlling the Audio Bridge, Delayed Video Monitor, MP4 Encoder, and a filterable live log viewer.
* **One-Click Microphone Reconnect:** Soft-restart any input slot (e.g. Slot 1 Microphone) without dropping the bridge or other inputs, plus a **Hard Reset Audio** button that re-initializes PortAudio & PulseAudio/PipeWire sinks after USB mic replugs or daemon restarts.
* **Hardware Timestamps:** Physical V4L2 driver timestamps directly from `v4l2_buffer` eliminate user-space jitter.
* **Drift-Free CFR/VFR Encoding:** Generates standards-compliant MP4s with microsecond-accurate Matroska V2 timecodes.
* **Zero-Loss Processing:** Direct in-memory MJPEG extraction (`0xFFD8`/`0xFFD9`) piped into FFmpeg without disk spam.
* **Threaded Non-Blocking Architecture:** Dedicated threads for V4L2 capture, audio recording (`.mp3` / `.wav`), and background MP4 encoding keep the UI and real-time audio callbacks glitch-free.
* **Wayland Delayed Monitor:** Borderless, adjustable real-time delayed playback window via PyQt5 with automatic USB port-locked reconnection.

---

### Directory Structure

```text
.
├── app.py                    # Minimalistic PyQt5 GUI control panel (Audio, Video, Encode, Logs)
├── audio_stream.py           # PulseAudio/PipeWire multi-input bridge & recorder (CLI + library)
├── video_stream.py           # Threaded V4L2 MJPEG capture & delayed monitor (CLI + library)
├── encode.py                 # Precision V4L2 MJPEG CFR/VFR encoder (CLI + library)
├── core/
│   ├── config_manager.py     # Atomic INI config loader/saver
│   └── logging_setup.py      # Centralized structured logging + thread-safe GUI log bus
├── gui/
│   ├── main_window.py        # Main PyQt5 control panel window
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

> **Note (Wayland + OpenCV):** `app.py` and `video_stream.py` automatically configure `QT_QPA_PLATFORM=wayland` on Wayland sessions and initialize PyQt5's own Qt plugins before importing `cv2`, preventing `opencv-python` from hijacking `QT_QPA_PLATFORM_PLUGIN_PATH`.

* **Audio Bridge Tab:** Start/stop the virtual null-sink, pick input devices for Slot 1 (Mic) & Slot 2 (Desktop/Loopback), adjust live volume & sync delay, toggle MP3/WAV recording, and click **Restart Mic** (soft reconnect) or **Hard Reset Audio** (full PortAudio + sink re-init after USB replug).
* **Video Monitor Tab:** Pick a V4L2 camera, toggle raw MJPEG recording, adjust live playback delay, toggle borders/fullscreen, or click **Reconnect Camera**.
* **Encode MP4 Tab:** Select any raw capture folder from `recordings/`, configure CFR/VFR mode, FPS, CRF, and preset, and encode in the background with live progress & cancel support.
* **Logs Panel:** Always-visible, filterable (`ALL` / `INFO+` / `WARN+` / `ERROR` and by subsystem) live logs with clear and export buttons.

#### Option B: Standalone CLI Tools

##### 1. Audio Routing (`audio_stream.py`)

```bash
python3 audio_stream.py
```

Interactive commands:
* `rec [wav|mp3]` — Start/stop audio recording
* `set` — Reconfigure input slots
* `restart [1|2|all|hard]` — Restart microphone/input connection (`1` = Slot 1 Mic, `hard` = full PortAudio reset)
* `vol <1|2> <value>` — Adjust slot volume live (e.g. `vol 1 1.2`)
* `ls` — List available PulseAudio/PipeWire sources
* `status` — Show live bridge & slot metrics
* `q` / `qk` — Exit (`q` unloads virtual sink, `qk` preserves sink)

##### 2. Video Capture & Delayed Monitor (`video_stream.py`)

```bash
python3 video_stream.py
```

| Key | Action |
| --- | --- |
| `+` / `=` | Increase playback delay (+0.5s) |
| `-` / `_` | Decrease playback delay (-0.5s) |
| `B` | Toggle window borders |
| `F` | Toggle fullscreen |
| `R` | Force camera reconnect |
| `Q` / `Esc` | Stop capture and exit cleanly |

##### 3. Video Encoding (`encode.py`)

```bash
python3 encode.py recordings/capture_YYYYMMDD_HHMMSS [--mode cfr|vfr] [--fps 60] [--crf 18] [--preset fast]
```

---

### Running Tests

```bash
python3 -m unittest discover -s tests -v
```
