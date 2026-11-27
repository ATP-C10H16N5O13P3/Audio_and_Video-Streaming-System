#!/usr/bin/env python3
"""
Production-Ready V4L2 Raw MJPEG Recorder & Delayed Playback Monitor.
- Direct MMAP buffer streaming with microsecond hardware timestamping.
- 64-bit V4L2 struct alignment fix (enforces native 1080p/720p 16:9 negotiation).
- Background threaded capture engine (never blocks Qt UI event loop).
- Automatic USB port-locked reconnection without blocking terminal input().
- Dynamic Window Resolution: Downscales 4K to 1080p, keeps 720p at 720p without bars.
- Centralized configuration via config/video.config.
"""

from __future__ import annotations

import collections
import configparser
import ctypes
import datetime
import fcntl
import glob
import mmap
import os
import select
import signal
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

try:
    import cv2
    # Prevent opencv-python's bundled Qt plugins from hijacking PyQt5's platform plugins
    _qt_plugin_path = os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH", "")
    if "cv2" in _qt_plugin_path:
        os.environ.pop("QT_QPA_PLATFORM_PLUGIN_PATH", None)
    _qt_font_dir = os.environ.get("QT_QPA_FONTDIR", "")
    if "cv2" in _qt_font_dir:
        os.environ.pop("QT_QPA_FONTDIR", None)
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore

from core.config_manager import atomic_save_ini, load_or_create_ini
from core.logging_setup import configure_logging, get_logger

logger = get_logger("video")

CONFIG_FILE = Path("config/video.config")

DEFAULT_VIDEO_CONFIG: Dict[str, Dict[str, str]] = {
    "camera": {
        "name": "",
        "bus": "0",
        "device": "0",
        "width": "1920",
        "height": "1080",
        "num_buffers": "4",
        "timeout": "2.0",
        "reconnect_poll_interval": "0.7",
    },
    "recording": {
        "output_base_dir": "recordings",
        "dir_prefix": "capture_",
        "video_filename": "video.mjpeg",
        "timestamps_filename": "timestamps.txt",
    },
    "display": {
        "initial_delay_sec": "0.0",
        "stream_delay_sec": "0.0",
        "min_delay_sec": "0.0",
        "max_delay_sec": "10.0",
        "delay_step_sec": "0.5",
        "max_buffer_frames": "1000",
        "start_borderless": "true",
        "start_fullscreen": "false",
        "qt_logging_rules": "qt.qpa.wayland*=false;*.debug=false",
        "disconnect_image": "",
        "standby_image": "",
    },
    "encoding": {
        "mode": "cfr",
        "target_fps": "60",
        "crf": "18",
        "preset": "fast",
        "pixel_format": "yuv420p",
        "output_filename": "output_synced.mp4",
    },
}


def load_or_create_config(config_path: Path | str = CONFIG_FILE) -> configparser.ConfigParser:
    return load_or_create_ini(config_path, DEFAULT_VIDEO_CONFIG)


def save_video_config(cfg: configparser.ConfigParser, config_path: Path | str = CONFIG_FILE) -> None:
    atomic_save_ini(config_path, cfg)
    logger.info("Saved video configuration to '%s'", config_path)


# ==============================================================================
# Linux V4L2 Kernel Definitions (ctypes 64-bit alignment fix)
# ==============================================================================
VIDIOC_QUERYCAP = 0x80685600
VIDIOC_S_FMT = 0xC0D05605
VIDIOC_REQBUFS = 0xC0145608
VIDIOC_QUERYBUF = 0xC0585609
VIDIOC_QBUF = 0xC058560F
VIDIOC_DQBUF = 0xC0585611
VIDIOC_STREAMON = 0x40045612
VIDIOC_STREAMOFF = 0x40045613

V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_MEMORY_MMAP = 1
V4L2_FIELD_ANY = 0
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_DEVICE_CAPS = 0x80000000


def v4l2_fourcc(a: str, b: str, c: str, d: str) -> int:
    return ord(a) | (ord(b) << 8) | (ord(c) << 16) | (ord(d) << 24)


V4L2_PIX_FMT_MJPEG = v4l2_fourcc("M", "J", "P", "G")


class v4l2_capability(ctypes.Structure):
    _fields_ = [
        ("driver", ctypes.c_uint8 * 16),
        ("card", ctypes.c_uint8 * 32),
        ("bus_info", ctypes.c_uint8 * 32),
        ("version", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("device_caps", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


class v4l2_pix_format(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("pixelformat", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("bytesperline", ctypes.c_uint32),
        ("sizeimage", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("priv", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("ycbcr_enc", ctypes.c_uint32),
        ("quantization", ctypes.c_uint32),
        ("xfer_func", ctypes.c_uint32),
    ]


class v4l2_format(ctypes.Structure):
    class _u(ctypes.Union):
        _fields_ = [
            ("pix", v4l2_pix_format),
            ("raw_data", ctypes.c_uint8 * 200),
            ("dummy_ptr", ctypes.c_void_p),  # Enforces 8-byte 64-bit alignment
        ]

    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_uint32), ("u", _u)]


class v4l2_requestbuffers(ctypes.Structure):
    _fields_ = [
        ("count", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class v4l2_timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class v4l2_buffer(ctypes.Structure):
    class _u(ctypes.Union):
        _fields_ = [("offset", ctypes.c_uint32), ("userptr", ctypes.c_ulong)]

    _anonymous_ = ("m",)
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("bytesused", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("timestamp", v4l2_timeval),
        ("timecode", ctypes.c_uint32 * 4),
        ("sequence", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("m", _u),
        ("length", ctypes.c_uint32),
        ("reserved2", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
    ]


# ==============================================================================
# Hardware Discovery
# ==============================================================================
def _is_video_capture_node(dev_node: str) -> bool:
    """Return True if dev_node supports V4L2 video capture (filters out metadata nodes)."""
    fd = None
    try:
        fd = os.open(dev_node, os.O_RDWR | os.O_NONBLOCK, 0)
        cap = v4l2_capability()
        fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap)
        caps = cap.device_caps if (cap.capabilities & V4L2_CAP_DEVICE_CAPS) else cap.capabilities
        return bool(caps & V4L2_CAP_VIDEO_CAPTURE)
    except PermissionError:
        # Still show device if user lacks permission so error is surfaced clearly
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def get_usb_info(video_name_file: str) -> Optional[Dict[str, Any]]:
    video_dir = os.path.dirname(video_name_file)
    device_link = os.path.join(video_dir, "device")
    if not os.path.exists(device_link):
        return None
    usb_device_dir = os.path.dirname(os.path.realpath(device_link))
    try:
        with open(os.path.join(usb_device_dir, "busnum"), encoding="utf-8") as f:
            bus = int(f.read().strip())
        with open(os.path.join(usb_device_dir, "devnum"), encoding="utf-8") as f:
            dev = int(f.read().strip())
        with open(os.path.join(usb_device_dir, "devpath"), encoding="utf-8") as f:
            devpath = f.read().strip()
        return {"bus": bus, "dev": dev, "devpath": devpath}
    except Exception:
        return None


def get_available_cameras() -> List[Dict[str, Any]]:
    cameras: List[Dict[str, Any]] = []
    for name_file in sorted(glob.glob("/sys/class/video4linux/video*/name")):
        try:
            usb_info = get_usb_info(name_file)
            if not usb_info:
                continue
            dev = f"/dev/{os.path.basename(os.path.dirname(name_file))}"
            if not _is_video_capture_node(dev):
                continue
            with open(name_file, "r", encoding="utf-8") as f:
                name = f.read().strip()
            cameras.append(
                {
                    "node": dev,
                    "name": name,
                    "bus": usb_info["bus"],
                    "dev": usb_info["dev"],
                    "devpath": usb_info["devpath"],
                }
            )
        except Exception:
            pass
    return cameras


def find_device_node_by_usb(
    target_bus: int,
    target_dev: Optional[int] = None,
    target_devpath: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]:
    for cam in get_available_cameras():
        if target_devpath is not None:
            if cam["bus"] == target_bus and cam["devpath"] == target_devpath:
                return cam["node"], cam["name"], cam
        elif target_dev is not None:
            if cam["bus"] == target_bus and cam["dev"] == target_dev:
                return cam["node"], cam["name"], cam
    return None, None, None


# ==============================================================================
# V4L2 MJPEG Capture Engine
# ==============================================================================
class V4L2MJPEGCapture:
    def __init__(self, dev_node: str, width: int = 1920, height: int = 1080, num_buffers: int = 4) -> None:
        self.dev_node = dev_node
        self.width = width
        self.height = height
        self.num_buffers = max(2, num_buffers)
        self.fd: Optional[int] = None
        self.buffers: List[Tuple[mmap.mmap, int]] = []
        self.actual_w = width
        self.actual_h = height

    def start(self) -> None:
        try:
            self.fd = os.open(self.dev_node, os.O_RDWR | os.O_NONBLOCK, 0)
            fmt = v4l2_format()
            fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
            fmt.pix.width = self.width
            fmt.pix.height = self.height
            fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG
            fmt.pix.field = V4L2_FIELD_ANY
            fcntl.ioctl(self.fd, VIDIOC_S_FMT, fmt)

            self.actual_w = fmt.pix.width
            self.actual_h = fmt.pix.height

            req = v4l2_requestbuffers()
            req.count = self.num_buffers
            req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
            req.memory = V4L2_MEMORY_MMAP
            fcntl.ioctl(self.fd, VIDIOC_REQBUFS, req)

            for i in range(req.count):
                buf = v4l2_buffer()
                buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
                buf.memory = V4L2_MEMORY_MMAP
                buf.index = i
                fcntl.ioctl(self.fd, VIDIOC_QUERYBUF, buf)
                mm = mmap.mmap(
                    self.fd,
                    buf.length,
                    mmap.MAP_SHARED,
                    mmap.PROT_READ | mmap.PROT_WRITE,
                    offset=buf.offset,
                )
                self.buffers.append((mm, buf.length))
                fcntl.ioctl(self.fd, VIDIOC_QBUF, buf)

            buf_type = struct.pack("I", V4L2_BUF_TYPE_VIDEO_CAPTURE)
            fcntl.ioctl(self.fd, VIDIOC_STREAMON, buf_type)
        except Exception:
            self.stop()
            raise

    def read_frame(
        self,
        timeout: float = 2.0,
        stop_event: Optional[threading.Event] = None,
    ) -> Tuple[Optional[bytes], float]:
        if self.fd is None:
            raise OSError("Capture device is not open.")

        deadline = time.monotonic() + timeout
        while True:
            if stop_event is not None and stop_event.is_set():
                return None, 0.0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Camera frame timeout.")
            r, _, _ = select.select([self.fd], [], [], min(0.1, remaining))
            if r:
                break

        buf = v4l2_buffer()
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
        buf.memory = V4L2_MEMORY_MMAP
        fcntl.ioctl(self.fd, VIDIOC_DQBUF, buf)

        raw_bytes = self.buffers[buf.index][0][: buf.bytesused]
        v4l2_timestamp = buf.timestamp.tv_sec + (buf.timestamp.tv_usec / 1_000_000.0)

        fcntl.ioctl(self.fd, VIDIOC_QBUF, buf)
        return raw_bytes, v4l2_timestamp

    def stop(self) -> None:
        if self.fd is not None:
            try:
                fcntl.ioctl(
                    self.fd,
                    VIDIOC_STREAMOFF,
                    struct.pack("I", V4L2_BUF_TYPE_VIDEO_CAPTURE),
                )
            except Exception:
                pass
            for mm, _ in self.buffers:
                try:
                    mm.close()
                except Exception:
                    pass
            self.buffers.clear()
            try:
                os.close(self.fd)
            except Exception:
                pass
            self.fd = None


# ==============================================================================
# Static Scene / Fallback Image Helpers
# ==============================================================================
def load_image_bgr(path: str) -> Optional[Any]:
    """Load an image file as a BGR numpy array, returning None if empty or unreadable."""
    p = str(path or "").strip()
    if not p or cv2 is None:
        return None
    if not os.path.isfile(p):
        logger.warning("Configured image not found: '%s'", p)
        return None
    img = cv2.imread(p, cv2.IMREAD_COLOR)
    if img is None:
        logger.warning("Failed to decode image file: '%s'", p)
    return img


def make_placeholder_frame(
    title: str,
    subtitle: str = "",
    width: int = 1280,
    height: int = 720,
) -> Any:
    """Generate a clean dark fallback BGR frame when no custom picture is configured."""
    if np is None or cv2 is None:
        return None
    frame = np.full((height, width, 3), (24, 22, 20), dtype=np.uint8)
    font = cv2.FONT_HERSHEY_SIMPLEX
    t_size, _ = cv2.getTextSize(title, font, 1.3, 2)
    tx = max(20, (width - t_size[0]) // 2)
    ty = height // 2 - (10 if subtitle else 0)
    cv2.putText(frame, title, (tx, ty), font, 1.3, (235, 235, 240), 2, cv2.LINE_AA)
    if subtitle:
        s_size, _ = cv2.getTextSize(subtitle, font, 0.7, 1)
        sx = max(20, (width - s_size[0]) // 2)
        cv2.putText(frame, subtitle, (sx, ty + 45), font, 0.7, (160, 165, 175), 1, cv2.LINE_AA)
    return frame


# ==============================================================================
# Background Video Capture Session (CLI + GUI)
# ==============================================================================
@dataclass
class VideoStats:
    connected: bool = False
    camera_name: str = ""
    node: str = ""
    width: int = 0
    height: int = 0
    target_delay_sec: float = 0.0
    stream_delay_sec: float = 0.0
    effective_delay_sec: float = 0.0
    actual_delay_sec: float = 0.0
    file_size_mb: float = 0.0
    frames_captured: int = 0
    recorded_frames: int = 0
    recording: bool = False
    showing_standby: bool = False
    showing_disconnect: bool = False
    save_dir: str = ""


class VideoCaptureSession:
    """Runs V4L2 capture, optional live-toggleable recording, stream delay, dual previews, and fallback pictures."""

    def __init__(
        self,
        target_bus: int,
        target_dev: int,
        config: configparser.ConfigParser,
        record: bool = False,
        on_frame: Optional[Callable[[Any, int, int], None]] = None,
        on_live_frame: Optional[Callable[[Any, int, int], None]] = None,
        on_stats: Optional[Callable[[VideoStats], None]] = None,
        on_stopped: Optional[Callable[[], None]] = None,
        disconnect_image_path: Optional[str] = None,
        standby_image_path: Optional[str] = None,
    ) -> None:
        self.target_bus = target_bus
        self.target_dev = target_dev
        self.config = config
        self._initial_record = record
        self.on_frame = on_frame
        self.on_live_frame = on_live_frame
        self.on_stats = on_stats
        self.on_stopped = on_stopped

        self.requested_w = config.getint("camera", "width", fallback=1920)
        self.requested_h = config.getint("camera", "height", fallback=1080)
        self.num_buffers = config.getint("camera", "num_buffers", fallback=4)
        self.cam_timeout = config.getfloat("camera", "timeout", fallback=2.0)
        self.poll_interval = config.getfloat("camera", "reconnect_poll_interval", fallback=0.7)
        self.max_buffer_frames = config.getint("display", "max_buffer_frames", fallback=1000)

        self.min_delay = config.getfloat("display", "min_delay_sec", fallback=0.0)
        self.max_delay = config.getfloat("display", "max_delay_sec", fallback=10.0)
        self.step_delay = config.getfloat("display", "delay_step_sec", fallback=0.5)
        self._delay_sec = config.getfloat("display", "initial_delay_sec", fallback=0.0)
        self._stream_delay_sec = max(0.0, config.getfloat("display", "stream_delay_sec", fallback=0.0))

        self._lock = threading.Lock()
        self._rec_lock = threading.Lock()
        self._recording = False
        self._out_file: Any = None
        self._ts_file: Any = None
        self._stop_event = threading.Event()
        self._reconnect_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._live_preview_enabled = on_live_frame is not None
        self._show_standby = False
        self._disconnect_path = (
            disconnect_image_path
            if disconnect_image_path is not None
            else config.get("display", "disconnect_image", fallback="").strip()
        )
        self._standby_path = (
            standby_image_path
            if standby_image_path is not None
            else config.get("display", "standby_image", fallback="").strip()
        )
        self._disconnect_frame = load_image_bgr(self._disconnect_path)
        self._standby_frame = load_image_bgr(self._standby_path)
        self.save_dir: str = ""
        self.stats = VideoStats(
            target_delay_sec=self._delay_sec,
            stream_delay_sec=self._stream_delay_sec,
            effective_delay_sec=self._delay_sec + self._stream_delay_sec,
            recording=False,
        )

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_recording(self) -> bool:
        with self._rec_lock:
            return self._recording

    @property
    def delay_sec(self) -> float:
        with self._lock:
            return self._delay_sec

    @property
    def stream_delay_sec(self) -> float:
        with self._lock:
            return self._stream_delay_sec

    @property
    def effective_delay_sec(self) -> float:
        with self._lock:
            return self._delay_sec + self._stream_delay_sec

    def set_delay(self, value: float) -> float:
        with self._lock:
            self._delay_sec = max(self.min_delay, min(self.max_delay, float(value)))
            self.stats.target_delay_sec = self._delay_sec
            self.stats.effective_delay_sec = self._delay_sec + self._stream_delay_sec
            return self._delay_sec

    def set_stream_delay(self, value: float) -> float:
        """Set global stream delay (seconds) applied on top of video monitor delay."""
        with self._lock:
            self._stream_delay_sec = max(0.0, min(30.0, float(value)))
            self.stats.stream_delay_sec = self._stream_delay_sec
            self.stats.effective_delay_sec = self._delay_sec + self._stream_delay_sec
            return self._stream_delay_sec

    def adjust_delay(self, delta: float) -> float:
        return self.set_delay(self.delay_sec + delta)

    def set_live_preview_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._live_preview_enabled = bool(enabled)

    def set_disconnect_image(self, path: str) -> bool:
        img = load_image_bgr(path)
        with self._lock:
            self._disconnect_path = str(path or "").strip()
            self._disconnect_frame = img
        if self._disconnect_path and img is not None:
            logger.info("Disconnect picture set: '%s'", self._disconnect_path)
            return True
        if not self._disconnect_path:
            logger.info("Disconnect picture cleared (using default fallback).")
        return False

    def set_standby_image(self, path: str) -> bool:
        img = load_image_bgr(path)
        with self._lock:
            self._standby_path = str(path or "").strip()
            self._standby_frame = img
        if self._standby_path and img is not None:
            logger.info("Standby picture set: '%s'", self._standby_path)
            return True
        if not self._standby_path:
            logger.info("Standby picture cleared (using default fallback).")
        return False

    def set_show_standby(self, enabled: bool) -> bool:
        with self._lock:
            self._show_standby = bool(enabled)
            self.stats.showing_standby = self._show_standby
            return self._show_standby

    def _get_disconnect_frame(self) -> Any:
        with self._lock:
            if self._disconnect_frame is not None:
                return self._disconnect_frame
        return make_placeholder_frame("Technical Difficulties", "Camera disconnected — reconnecting...")

    def _get_standby_frame(self) -> Any:
        with self._lock:
            if self._standby_frame is not None:
                return self._standby_frame
        return make_placeholder_frame("Stream Standby", "Starting soon...")

    def start_recording(self) -> str:
        """Start writing raw MJPEG + V4L2 timestamps to a new capture folder without interrupting preview."""
        with self._rec_lock:
            if self._recording:
                return self.save_dir
            base_dir = self.config.get("recording", "output_base_dir", fallback="recordings")
            dir_prefix = self.config.get("recording", "dir_prefix", fallback="capture_")
            timestamp_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            self.save_dir = os.path.join(base_dir, f"{dir_prefix}{timestamp_str}")
            os.makedirs(self.save_dir, exist_ok=True)
            out_filename = os.path.join(
                self.save_dir,
                self.config.get("recording", "video_filename", fallback="video.mjpeg"),
            )
            ts_filename = os.path.join(
                self.save_dir,
                self.config.get("recording", "timestamps_filename", fallback="timestamps.txt"),
            )
            self._out_file = open(out_filename, "wb")
            self._ts_file = open(ts_filename, "w", encoding="utf-8")
            self._recording = True
            self.stats.recording = True
            self.stats.save_dir = self.save_dir
            self.stats.file_size_mb = 0.0
            self.stats.recorded_frames = 0
            logger.info("Started video recording to '%s/'", self.save_dir)
            return self.save_dir

    def stop_recording(self) -> str:
        """Flush and close active raw video recording files while keeping preview alive."""
        with self._rec_lock:
            if not self._recording:
                return ""
            self._recording = False
            self.stats.recording = False
            saved_dir = self.save_dir
            recorded_frames = self.stats.recorded_frames
            if self._out_file is not None:
                try:
                    self._out_file.flush()
                    self._out_file.close()
                except OSError:
                    pass
                self._out_file = None
            if self._ts_file is not None:
                try:
                    self._ts_file.flush()
                    self._ts_file.close()
                except OSError:
                    pass
                self._ts_file = None
            logger.info("Stopped video recording. Saved '%s/' (%d frames)", saved_dir, recorded_frames)
            return saved_dir

    def toggle_recording(self) -> bool:
        if self.is_recording:
            self.stop_recording()
            return False
        self.start_recording()
        return True

    def request_reconnect(self) -> None:
        logger.info("Manual camera reconnect requested.")
        self._reconnect_event.set()

    def start(self) -> None:
        if self.is_running:
            return
        if cv2 is None or np is None:
            raise RuntimeError("opencv-python and numpy are required for video capture.")
        self._stop_event.clear()
        self._reconnect_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="V4L2CaptureThread", daemon=True)
        self._thread.start()

    def stop(self, join_timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=join_timeout)
        self._thread = None
        self.stop_recording()

    def _emit_fallback_frame(self) -> None:
        """Emit standby picture (if active) or disconnect picture to the streamed output."""
        if self.on_frame is None:
            return
        with self._lock:
            show_standby = self._show_standby
        if show_standby:
            frame = self._get_standby_frame()
            self.stats.showing_standby = True
            self.stats.showing_disconnect = False
        else:
            frame = self._get_disconnect_frame()
            self.stats.showing_standby = False
            self.stats.showing_disconnect = True
        if frame is not None:
            fh, fw = frame.shape[:2]
            self.on_frame(frame, fw, fh)

    def _run_loop(self) -> None:
        if self._initial_record:
            self.start_recording()
        else:
            logger.info("Starting video monitor (preview only; recording is off until started).")

        # Store compressed MJPEG bytes (~100KB/frame vs 6MB decoded) so long stream delays stay lightweight
        max_cap = max(self.max_buffer_frames, 3600)
        frame_buffer: Deque[Tuple[float, bytes]] = collections.deque(maxlen=max_cap)
        cap: Optional[V4L2MJPEGCapture] = None
        node_path: Optional[str] = None
        locked_devpath: Optional[str] = None
        last_stats_emit = 0.0
        waiting_logged = False

        try:
            while not self._stop_event.is_set():
                if self._reconnect_event.is_set():
                    self._reconnect_event.clear()
                    if cap is not None:
                        cap.stop()
                        cap = None
                    frame_buffer.clear()
                    self.stats.connected = False

                if cap is None:
                    if locked_devpath:
                        node_path, found_name, usb_info = find_device_node_by_usb(
                            self.target_bus, target_devpath=locked_devpath
                        )
                    else:
                        node_path, found_name, usb_info = find_device_node_by_usb(
                            self.target_bus, target_dev=self.target_dev
                        )

                    if not node_path or not usb_info:
                        if not waiting_logged:
                            logger.warning(
                                "Waiting for camera (Bus %d, %s)...",
                                self.target_bus,
                                f"Port {locked_devpath}" if locked_devpath else f"Dev {self.target_dev}",
                            )
                            waiting_logged = True
                        self.stats.connected = False
                        self._emit_fallback_frame()
                        if self.on_stats:
                            self.on_stats(self.stats)
                        self._stop_event.wait(self.poll_interval)
                        continue

                    waiting_logged = False
                    if not locked_devpath:
                        locked_devpath = usb_info["devpath"]
                        logger.info("Locked onto physical USB Port: %s", locked_devpath)

                    logger.info("Found '%s' on %s. Initializing V4L2 MMAP stream...", found_name, node_path)
                    try:
                        cap = V4L2MJPEGCapture(
                            node_path,
                            width=self.requested_w,
                            height=self.requested_h,
                            num_buffers=self.num_buffers,
                        )
                        cap.start()
                        self.stats.connected = True
                        self.stats.showing_disconnect = False
                        self.stats.camera_name = found_name or ""
                        self.stats.node = node_path
                        self.stats.width = cap.actual_w
                        self.stats.height = cap.actual_h
                        logger.info("Raw hardware stream active: %dx%d", cap.actual_w, cap.actual_h)
                    except Exception as exc:
                        logger.error("Camera initialization error on %s: %s (retrying in %.1fs)", node_path, exc, self.poll_interval)
                        if cap is not None:
                            cap.stop()
                            cap = None
                        self._emit_fallback_frame()
                        self._stop_event.wait(max(1.0, self.poll_interval))
                        continue

                try:
                    raw_mjpeg, v4l2_ts = cap.read_frame(timeout=self.cam_timeout, stop_event=self._stop_event)
                    if raw_mjpeg is None:
                        break
                    capture_time = time.time()

                    with self._rec_lock:
                        if self._recording and self._out_file is not None and self._ts_file is not None:
                            self._out_file.write(raw_mjpeg)
                            self._ts_file.write(f"{v4l2_ts:.6f}\n")
                            self.stats.file_size_mb = self._out_file.tell() / (1024 * 1024)
                            self.stats.recorded_frames += 1

                    self.stats.frames_captured += 1
                    frame_buffer.append((capture_time, raw_mjpeg))

                    now = time.time()
                    with self._lock:
                        vid_delay = self._delay_sec
                        str_delay = self._stream_delay_sec
                        show_standby = self._show_standby
                        live_enabled = self._live_preview_enabled
                    eff_delay = vid_delay + str_delay
                    target_time = now - eff_delay

                    while len(frame_buffer) > 1 and frame_buffer[1][0] <= target_time:
                        frame_buffer.popleft()

                    # Decode live (0-delay) frame only if live preview is enabled
                    live_bgr = None
                    if live_enabled and self.on_live_frame is not None:
                        live_bgr = cv2.imdecode(np.frombuffer(raw_mjpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                        if live_bgr is not None:
                            self.on_live_frame(live_bgr, cap.actual_w, cap.actual_h)

                    # Determine streamed output frame (standby picture OR delayed camera frame)
                    if show_standby:
                        display_frame = self._get_standby_frame()
                        actual_delay = 0.0
                        self.stats.showing_standby = True
                        self.stats.showing_disconnect = False
                        out_h, out_w = (display_frame.shape[:2] if display_frame is not None else (cap.actual_h, cap.actual_w))
                    else:
                        self.stats.showing_standby = False
                        self.stats.showing_disconnect = False
                        if frame_buffer:
                            oldest_ts, oldest_bytes = frame_buffer[0]
                            actual_delay = now - oldest_ts
                            if oldest_bytes is raw_mjpeg and live_bgr is not None:
                                display_frame = live_bgr
                            else:
                                display_frame = cv2.imdecode(np.frombuffer(oldest_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
                        else:
                            display_frame = None
                            actual_delay = 0.0
                        if display_frame is None:
                            display_frame = np.zeros((cap.actual_h, cap.actual_w, 3), dtype=np.uint8)
                        out_w, out_h = cap.actual_w, cap.actual_h

                    self.stats.target_delay_sec = vid_delay
                    self.stats.stream_delay_sec = str_delay
                    self.stats.effective_delay_sec = eff_delay
                    self.stats.actual_delay_sec = actual_delay

                    if self.on_frame is not None and display_frame is not None:
                        self.on_frame(display_frame, out_w, out_h)

                    if self.on_stats is not None and (now - last_stats_emit) >= 0.2:
                        last_stats_emit = now
                        self.on_stats(self.stats)

                except (OSError, IOError, TimeoutError) as err:
                    self.stats.connected = False
                    if node_path and not os.path.exists(node_path):
                        logger.warning("Camera disconnected! Polling Port %s for reconnection...", locked_devpath)
                    else:
                        logger.error("Video stream error: %s. Reconnecting...", err)
                    if cap is not None:
                        cap.stop()
                        cap = None
                    frame_buffer.clear()
                    self._emit_fallback_frame()
                    self._stop_event.wait(self.poll_interval)

        finally:
            if cap is not None:
                cap.stop()
            self.stop_recording()
            self.stats.connected = False
            if self.on_stopped is not None:
                try:
                    self.on_stopped()
                except Exception:
                    pass


# ==============================================================================
# PyQt5 Delayed Monitor Window (imported lazily when UI is created)
# ==============================================================================
def create_video_window(
    config: configparser.ConfigParser,
    session: Optional[VideoCaptureSession] = None,
    on_close: Optional[Callable[[], None]] = None,
) -> Any:
    """Create and return a thread-safe PyQt5 VideoWindow."""
    os.environ.setdefault(
        "QT_LOGGING_RULES",
        config.get("display", "qt_logging_rules", fallback="qt.qpa.wayland*=false;*.debug=false"),
    )
    from PyQt5 import QtCore, QtGui, QtWidgets

    class VideoWindow(QtWidgets.QWidget):
        frame_ready = QtCore.pyqtSignal(object, int, int)

        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("AV Stream - Delayed Video Monitor")
            self.config = config
            self.session = session
            self._on_close = on_close

            self.has_borders = not config.getboolean("display", "start_borderless", fallback=True)
            self.is_fullscreen = config.getboolean("display", "start_fullscreen", fallback=False)
            self.step_delay = config.getfloat("display", "delay_step_sec", fallback=0.5)

            self.apply_window_flags()
            self.setStyleSheet("background-color: black;")

            self.layout = QtWidgets.QVBoxLayout(self)
            self.layout.setContentsMargins(0, 0, 0, 0)
            self.layout.setSpacing(0)

            self.label = QtWidgets.QLabel(self)
            self.label.setAlignment(QtCore.Qt.AlignCenter)
            self.label.setText("Waiting for camera stream...")
            self.label.setStyleSheet("color: #888; font-size: 14px;")
            self.layout.addWidget(self.label)

            self.target_w = 0
            self.target_h = 0
            self.resize(960, 540)

            self.frame_ready.connect(self._render_frame)

        def apply_window_flags(self) -> None:
            flags = QtCore.Qt.Window
            if not self.has_borders:
                flags |= QtCore.Qt.FramelessWindowHint
            self.setWindowFlags(flags)

        def toggle_borders(self) -> None:
            if not self.is_fullscreen:
                self.has_borders = not self.has_borders
                self.apply_window_flags()
                self.show()

        def toggle_fullscreen(self) -> None:
            self.is_fullscreen = not self.is_fullscreen
            if self.is_fullscreen:
                self.setMinimumSize(0, 0)
                self.setMaximumSize(16777215, 16777215)
                self.showFullScreen()
            else:
                self.showNormal()
                if self.target_w > 0 and self.target_h > 0:
                    self.setFixedSize(self.target_w, self.target_h)

        def set_display_resolution(self, raw_w: int, raw_h: int) -> None:
            if raw_w > 1920 or raw_h > 1080:
                scale = min(1920.0 / raw_w, 1080.0 / raw_h)
                disp_w = int(raw_w * scale)
                disp_h = int(raw_h * scale)
            else:
                disp_w = raw_w
                disp_h = raw_h

            if self.target_w != disp_w or self.target_h != disp_h:
                self.target_w = disp_w
                self.target_h = disp_h
                if not self.is_fullscreen:
                    self.setFixedSize(disp_w, disp_h)
                logger.info("Display preview window conformed to: %dx%d", disp_w, disp_h)

        def push_frame(self, frame_bgr: Any, raw_w: int, raw_h: int) -> None:
            """Thread-safe entry point from capture worker thread."""
            self.frame_ready.emit(frame_bgr, raw_w, raw_h)

        @QtCore.pyqtSlot(object, int, int)
        def _render_frame(self, frame_bgr: Any, raw_w: int, raw_h: int) -> None:
            self.set_display_resolution(raw_w, raw_h)
            frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
            h, w, ch = frame_rgb.shape
            bytes_per_line = ch * w
            qimg = QtGui.QImage(frame_rgb.data, w, h, bytes_per_line, QtGui.QImage.Format_RGB888).copy()

            mode = QtCore.Qt.KeepAspectRatio if self.is_fullscreen else QtCore.Qt.IgnoreAspectRatio
            pixmap = QtGui.QPixmap.fromImage(qimg).scaled(
                self.size(), mode, QtCore.Qt.SmoothTransformation
            )
            self.label.setPixmap(pixmap)

        def keyPressEvent(self, event: Any) -> None:
            key = event.key()
            if key in (QtCore.Qt.Key_Q, QtCore.Qt.Key_Escape):
                self.close()
            elif key in (QtCore.Qt.Key_Plus, QtCore.Qt.Key_Equal) and self.session:
                new_d = self.session.adjust_delay(self.step_delay)
                logger.info("Playback delay increased to %.1fs", new_d)
            elif key in (QtCore.Qt.Key_Minus, QtCore.Qt.Key_Underscore) and self.session:
                new_d = self.session.adjust_delay(-self.step_delay)
                logger.info("Playback delay decreased to %.1fs", new_d)
            elif key == QtCore.Qt.Key_B:
                self.toggle_borders()
            elif key == QtCore.Qt.Key_F:
                self.toggle_fullscreen()
            elif key == QtCore.Qt.Key_R and self.session:
                self.session.request_reconnect()
            elif key == QtCore.Qt.Key_C and self.session:
                self.session.toggle_recording()

        def closeEvent(self, event: Any) -> None:
            if self._on_close:
                self._on_close()
            super().closeEvent(event)

    return VideoWindow()


# ==============================================================================
# Standalone CLI Entry Point
# ==============================================================================
def run_stream(target_bus: int, target_dev: int, config: configparser.ConfigParser) -> None:
    os.environ["QT_LOGGING_RULES"] = config.get(
        "display", "qt_logging_rules", fallback="qt.qpa.wayland*=false;*.debug=false"
    )
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "wayland"
    try:
        from PyQt5 import QtCore, QtWidgets
    except ImportError:
        logger.error("PyQt5 is required. Run: pip install PyQt5")
        sys.exit(1)

    pyqt_plugins = QtCore.QLibraryInfo.location(QtCore.QLibraryInfo.PluginsPath)
    if pyqt_plugins and os.path.isdir(pyqt_plugins):
        os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = pyqt_plugins

    app = QtWidgets.QApplication(sys.argv)
    session_ref: Dict[str, Optional[VideoCaptureSession]] = {"session": None}

    def _on_stats(st: VideoStats) -> None:
        rec_tag = f"REC {st.file_size_mb:05.1f}MB" if st.recording else "PREVIEW"
        sys.stdout.write(
            f"\r[>] {rec_tag} | Tgt: {st.target_delay_sec:04.1f}s | Real: {st.actual_delay_sec:05.2f}s "
            f"[Keys: +/-, b, f, c=rec, r=reconn, q]   "
        )
        sys.stdout.flush()

    def _on_close() -> None:
        if session_ref["session"] is not None:
            session_ref["session"].stop()
        app.quit()

    win = create_video_window(config, session=None, on_close=_on_close)
    session = VideoCaptureSession(
        target_bus=target_bus,
        target_dev=target_dev,
        config=config,
        record=False,
        on_frame=win.push_frame,
        on_stats=_on_stats,
    )
    session_ref["session"] = session
    win.session = session

    # Allow Ctrl+C in terminal to quit Qt loop cleanly
    signal.signal(signal.SIGINT, lambda *_: win.close())
    sig_timer = QtCore.QTimer()
    sig_timer.timeout.connect(lambda: None)
    sig_timer.start(200)

    win.show()
    if config.getboolean("display", "start_fullscreen", fallback=False):
        win.showFullScreen()

    session.start()
    try:
        app.exec_()
    finally:
        session.stop()
        print()


def main() -> None:
    configure_logging()
    config = load_or_create_config()
    available = get_available_cameras()

    if not available:
        logger.error("No USB V4L2 cameras detected.")
        sys.exit(1)

    saved_name = config.get("camera", "name", fallback="").strip()
    matched_cam = None
    if saved_name:
        for cam in available:
            if saved_name.lower() in cam["name"].lower():
                matched_cam = cam
                break

    target_cam = None
    if matched_cam:
        choice = (
            input(
                f"Saved camera found: '{matched_cam['name']}' on Bus {matched_cam['bus']}, Dev {matched_cam['dev']}.\n"
                f"Continue with this camera? [Y/n]: "
            )
            .strip()
            .lower()
        )
        if choice in ("", "y", "yes"):
            target_cam = matched_cam

    if not target_cam:
        print("\nDetected USB Cameras:")
        for idx, cam in enumerate(available):
            print(
                f"  [{idx}] '{cam['name']}' (Bus {cam['bus']:03d}, Dev {cam['dev']:03d}, Port {cam['devpath']}) -> {cam['node']}"
            )
        while True:
            sel = input(f"\nSelect a camera [0-{len(available)-1}]: ").strip()
            try:
                idx = int(sel)
                if 0 <= idx < len(available):
                    target_cam = available[idx]
                    break
            except ValueError:
                pass
            print("Invalid choice. Enter a number from the list.")

        config.set("camera", "name", target_cam["name"])
        config.set("camera", "bus", str(target_cam["bus"]))
        config.set("camera", "device", str(target_cam["dev"]))
        save_video_config(config)

    run_stream(target_cam["bus"], target_cam["dev"], config)


if __name__ == "__main__":
    main()
