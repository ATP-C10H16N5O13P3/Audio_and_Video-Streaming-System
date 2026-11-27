# Configuration Guide (`config/`)

This guide details all runtime configuration parameters for the video capture engine (`video_stream.py`), the real-time audio bridge (`audio_stream.py`), the combined CLI (`stream_cli.py`), the PyQt5 GUI (`app.py`), and the standalone hardware-synced encoder (`encode.py`). Missing configuration files are automatically scaffolded with default templates upon first execution.

> **Note:** Opening the delayed video monitor starts in **preview-only** mode and does not write to disk until recording is explicitly started (via the GUI **Record Audio + Video** / **Start Video Recording** buttons, the `rec` CLI command, or the `C` hotkey).

---

## 1. Video Configuration (`config/video.config`)

Manages physical V4L2 camera capture parameters, session directories, Wayland delayed playback behavior, and output encoding settings.

### File Template

```ini
[camera]
# Camera identifier: Name substring (e.g. 'USB Camera', 'C920') or empty
name = 
# 0 = auto-detect prompt, or enter specific USB bus/device integer
bus = 0
device = 0
# Desired capture dimensions requested via V4L2
width = 1920
height = 1080
# Circular MMAP driver buffers in kernel memory
num_buffers = 4
# Buffer read timeout in seconds
timeout = 2.0
# Polling interval in seconds during USB disconnection
reconnect_poll_interval = 0.7

[recording]
# Root directory for session captures
output_base_dir = recordings
# Prefix for timestamped session folders
dir_prefix = capture_
# Raw MJPEG bitstream output filename
video_filename = video.mjpeg
# Hardware V4L2 timestamp filename
timestamps_filename = timestamps.txt

[display]
# Default monitor delay in seconds (0.0 = live feed)
initial_delay_sec = 0.0
# Minimum allowable delay
min_delay_sec = 0.0
# Maximum allowable delay buffer
max_delay_sec = 10.0
# Delay adjustment step for +/- hotkeys
delay_step_sec = 0.5
# Max decoded BGR frames kept in RAM
max_buffer_frames = 1000
# Launch without window borders (toggle with 'B')
start_borderless = true
# Launch in fullscreen (toggle with 'F')
start_fullscreen = false
# Suppress Qt/Wayland debug warnings
qt_logging_rules = qt.qpa.wayland*=false;*.debug=false

[encoding]
# 'cfr' (fixed fps for NLE timelines) or 'vfr' (native timestamps for media players)
mode = cfr
# Target CFR frame rate (when mode = cfr)
target_fps = 60
# H.264 quality scale (17-18 visually lossless, 23 standard)
crf = 18
# CPU speed/compression balance (ultrafast to veryslow)
preset = fast
# Pixel format for broad editor support
pixel_format = yuv420p
# Rendered output video filename
output_filename = output_synced.mp4

```

### Parameter Reference

| Section | Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `[camera]` | `name` | string | `""` | Substring match for camera name to automatically bind upon connection. |
| `[camera]` | `bus`, `device` | integer | `0, 0` | Physical USB bus and device numbers. Set both to `0` for interactive selection. |
| `[camera]` | `width`, `height` | integer | `1920, 1080` | Requested capture resolution (e.g., 1080p, 720p). |
| `[camera]` | `num_buffers` | integer | `4` | Memory-mapped (`mmap`) frame buffers allocated in kernel memory. |
| `[camera]` | `timeout` | float | `2.0` | Read timeout in seconds before triggering a frame failure. |
| `[camera]` | `reconnect_poll_interval` | float | `0.7` | Seconds between `/sys/class/video4linux` checks during USB disconnection. |
| `[recording]` | `output_base_dir` | string | `recordings` | Directory where session subfolders are stored. |
| `[recording]` | `dir_prefix` | string | `capture_` | Prefix string for timestamped capture directories. |
| `[recording]` | `video_filename` | string | `video.mjpeg` | File destination for the uncompressed/raw MJPEG bitstream. |
| `[recording]` | `timestamps_filename` | string | `timestamps.txt` | File storing monotonic kernel microsecond timestamps. |
| `[display]` | `initial_delay_sec` | float | `0.0` | Initial monitor buffer delay upon startup (`0.0` = real-time feed). |
| `[display]` | `stream_delay_sec` | float | `0.0` | Global stream delay (0–30s) added on top of both individual audio slot delays and video delay. |
| `[display]` | `disconnect_image` | string | `""` | Path to image displayed automatically when the camera disconnects (e.g. Technical Difficulties). |
| `[display]` | `standby_image` | string | `""` | Path to image displayed on demand via Show Picture (e.g. Starting Soon / BRB). |
| `[display]` | `min_delay_sec`, `max_delay_sec` | float | `0.0, 10.0` | Lower and upper boundaries for playback delay. |
| `[display]` | `delay_step_sec` | float | `0.5` | Offset added or subtracted via `+`/`=` or `-`/`_` hotkeys. |
| `[display]` | `max_buffer_frames` | integer | `1000` | Maximum decoded BGR frames retained in RAM for delayed display. |
| `[display]` | `start_borderless` | boolean | `true` | When `true`, launches window without borders (toggle with `B`). |
| `[display]` | `start_fullscreen` | boolean | `false` | When `true`, launches in fullscreen mode (toggle with `F`). |
| `[display]` | `qt_logging_rules` | string | `qt.qpa.wayland*=false;*.debug=false` | Rules to silence Wayland and Qt terminal warnings. |
| `[encoding]` | `mode` | string | `cfr` | Conforming mode: `cfr` (fixed fps for NLE timelines) or `vfr` (exact timestamps for media players). |
| `[encoding]` | `target_fps` | integer | `60` | Target CFR output frame rate. |
| `[encoding]` | `crf` | integer | `18` | Constant Rate Factor for `libx264` (17–18 is visually lossless). |
| `[encoding]` | `preset` | string | `fast` | Encoding speed preset (`ultrafast` to `veryslow`). |
| `[encoding]` | `pixel_format` | string | `yuv420p` | Output chroma subsampling format for universal editor compatibility. |
| `[encoding]` | `output_filename` | string | `output_synced.mp4` | Filename of the final conformed MP4 video. |

---

## 2. Audio Configuration (`config/audio.config`)

Manages DSP block sizes, virtual PulseAudio/PipeWire sinks, multi-input stream bindings, per-slot mixing (volume/sync delays), and automated recording.

### File Template

```ini
[audio]
# Audio sample rate in Hz
sample_rate = 48000
# Audio frame chunk size (lower = less latency, higher = fewer xruns)
block_size = 1024
# Channel count (1 = mono, 2 = stereo)
channels = 2
# Ring buffer capacity multiplier (capacity = queue_maxsize * block_size)
queue_maxsize = 20
# Silence watchdog timer before auto-reset (seconds, 0.0 to disable)
silence_timeout_sec = 0.0
# RMS amplitude threshold for silence classification
silence_threshold = 0.0001

[pulse_sinks]
# Master mixed output null-sink name
output_sink_name = Audio_Bridge_Output
# Display label in pavucontrol volume mixers
output_sink_description = Audio_Bridge_Output

[pulse_properties]
# Application identifier shown in pavucontrol
app_name = Audio_Bridge_Multi
# Stream descriptor for active audio nodes
media_name = Audio_Bridge_Multi

[monitor]
# Hardware device index for local headphones, or 'none' to disable
default_monitor_device = none

[input_devices]
# Input sources for Slot 1 and Slot 2 (name, 'default', or 'skip')
devices = default, default

[input_mix]
# Volume multipliers per input slot (1.0 = 100%, 0.8 = 80%)
volumes = 1.0, 0.8
# Sync delays in milliseconds per input slot
delays_ms = 0, 0

[recording]
# Auto-start recording on launch
enabled = false
# Output format ('mp3' for 320k via ffmpeg, 'wav' for 16-bit PCM)
format = mp3
# Folder to store audio captures
output_dir = recordings

```

### Parameter Reference

| Section | Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `[audio]` | `sample_rate` | integer | `48000` | Stream sampling rate in Hz (standard for OBS, Discord, and PipeWire). |
| `[audio]` | `block_size` | integer | `1024` | Buffer frame chunk size per callback. Lower values reduce latency. |
| `[audio]` | `channels` | integer | `2` | Number of audio channels (`1` = mono, `2` = stereo). |
| `[audio]` | `queue_maxsize` | integer | `20` | Multiplier for ring-buffer capacity (`capacity = queue_maxsize * block_size`). |
| `[audio]` | `silence_timeout_sec` | float | `0.0` | Watchdog timer in seconds before auto-resetting stream (`0.0` disables). |
| `[audio]` | `silence_threshold` | float | `0.0001` | RMS amplitude threshold below which an input is classified as silent. |
| `[pulse_sinks]` | `output_sink_name` | string | `Audio_Bridge_Output` | Technical virtual null-sink name loaded via `pactl module-null-sink`. |
| `[pulse_sinks]` | `output_sink_description` | string | `Audio_Bridge_Output` | Display label shown in GUI volume mixers (e.g., `pavucontrol`). |
| `[pulse_properties]` | `app_name`, `media_name` | string | `Audio_Bridge_Multi` | Stream identification metadata registered to the PulseAudio server. |
| `[monitor]` | `default_monitor_device` | string | `none` | Hardware device index or name substring for headphone monitoring (`none` to disable). |
| `[input_devices]` | `devices` | string | `default, default` | Target source selectors for input slots (`default`, source name, or `skip`). |
| `[input_mix]` | `volumes` | string | `1.0, 0.8` | Linear gain multipliers mapped to each slot in `devices`. |
| `[input_mix]` | `delays_ms` | string | `0, 0` | Sync delays in milliseconds applied to each stream before mixing. |
| `[recording]` | `enabled` | boolean | `false` | When `true`, automatically begins recording the mixed stream on launch. |
| `[recording]` | `format` | string | `mp3` | Audio container format: `mp3` (320 kbps via FFmpeg) or `wav` (16-bit PCM). |
| `[recording]` | `output_dir` | string | `recordings` | Directory where session audio captures are stored. |