#!/usr/bin/env python3
"""
V4L2 Raw MJPEG Recorder & Delayed Playback Monitor
- Direct MMAP buffer streaming with microsecond hardware timestamping.
- 64-bit V4L2 struct alignment fix (enforces native 1080p/720p 16:9 negotiation).
- Dynamic Window Resolution: Downscales 4K to 1080p, keeps 720p at 720p without bars.
- Centralized configuration via config/video.config.
"""

import collections
import configparser
import ctypes
import datetime
import fcntl
import glob
import mmap
import os
import select
import struct
import sys
import time

import cv2
import numpy as np

CONFIG_DIR = "config"
CONFIG_FILE = os.path.join(CONFIG_DIR, "video.config")

# ==============================================================================
# Configuration Manager
# ==============================================================================
def load_or_create_config():
    config = configparser.ConfigParser()
    if not os.path.exists(CONFIG_FILE):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        config["camera"] = {
            "name": "",
            "bus": "0",
            "device": "0",
            "width": "1920",
            "height": "1080",
            "num_buffers": "4",
            "timeout": "2.0",
            "reconnect_poll_interval": "0.7",
        }
        config["recording"] = {
            "output_base_dir": "recordings",
            "dir_prefix": "capture_",
            "video_filename": "video.mjpeg",
            "timestamps_filename": "timestamps.txt",
        }
        config["display"] = {
            "initial_delay_sec": "0.0",
            "min_delay_sec": "0.0",
            "max_delay_sec": "10.0",
            "delay_step_sec": "0.5",
            "max_buffer_frames": "1000",
            "start_borderless": "true",
            "start_fullscreen": "false",
            "qt_logging_rules": "qt.qpa.wayland*=false;*.debug=false",
        }
        config["encoding"] = {
            "mode": "cfr",
            "target_fps": "60",
            "crf": "18",
            "preset": "fast",
            "pixel_format": "yuv420p",
            "output_filename": "output_synced.mp4",
        }
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            config.write(f)
    else:
        config.read(CONFIG_FILE, encoding="utf-8")
    return config

CFG = load_or_create_config()
os.environ["QT_LOGGING_RULES"] = CFG.get(
    "display", "qt_logging_rules", fallback="qt.qpa.wayland*=false;*.debug=false"
)

try:
    from PyQt5 import QtCore, QtGui, QtWidgets
except ImportError:
    print("[!] Error: PyQt5 is required. Run: pip install PyQt5")
    sys.exit(1)

# ==============================================================================
# Linux V4L2 Kernel Definitions (ctypes 64-bit alignment fix)
# ==============================================================================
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

def v4l2_fourcc(a, b, c, d):
    return ord(a) | (ord(b) << 8) | (ord(c) << 16) | (ord(d) << 24)

V4L2_PIX_FMT_MJPEG = v4l2_fourcc("M", "J", "P", "G")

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
def get_usb_info(video_name_file):
    video_dir = os.path.dirname(video_name_file)
    device_link = os.path.join(video_dir, "device")
    if not os.path.exists(device_link):
        return None
    usb_device_dir = os.path.dirname(os.path.realpath(device_link))
    try:
        with open(os.path.join(usb_device_dir, "busnum")) as f:
            bus = int(f.read().strip())
        with open(os.path.join(usb_device_dir, "devnum")) as f:
            dev = int(f.read().strip())
        with open(os.path.join(usb_device_dir, "devpath")) as f:
            devpath = f.read().strip()
        return {"bus": bus, "dev": dev, "devpath": devpath}
    except Exception:
        return None

def get_available_cameras():
    cameras = []
    for name_file in sorted(glob.glob("/sys/class/video4linux/video*/name")):
        try:
            usb_info = get_usb_info(name_file)
            if not usb_info:
                continue
            with open(name_file, "r", encoding="utf-8") as f:
                name = f.read().strip()
            dev = f"/dev/{os.path.basename(os.path.dirname(name_file))}"
            cameras.append({
                "node": dev,
                "name": name,
                "bus": usb_info["bus"],
                "dev": usb_info["dev"],
                "devpath": usb_info["devpath"],
            })
        except Exception:
            pass
    return cameras

def find_device_node_by_usb(target_bus, target_dev=None, target_devpath=None):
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
    def __init__(self, dev_node, width=1920, height=1080, num_buffers=4):
        self.dev_node = dev_node
        self.width = width
        self.height = height
        self.num_buffers = num_buffers
        self.fd = None
        self.buffers = []
        self.actual_w = width
        self.actual_h = height

    def start(self):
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

    def read_frame(self, timeout=2.0):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            raise TimeoutError("Camera frame timeout.")
        buf = v4l2_buffer()
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
        buf.memory = V4L2_MEMORY_MMAP
        fcntl.ioctl(self.fd, VIDIOC_DQBUF, buf)

        raw_bytes = self.buffers[buf.index][0][: buf.bytesused]
        v4l2_timestamp = buf.timestamp.tv_sec + (buf.timestamp.tv_usec / 1_000_000.0)

        fcntl.ioctl(self.fd, VIDIOC_QBUF, buf)
        return raw_bytes, v4l2_timestamp

    def stop(self):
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
# UI Window
# ==============================================================================
class VideoWindow(QtWidgets.QWidget):
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.has_borders = not config.getboolean(
            "display", "start_borderless", fallback=True
        )
        self.is_fullscreen = config.getboolean(
            "display", "start_fullscreen", fallback=False
        )
        self.delay_sec = config.getfloat(
            "display", "initial_delay_sec", fallback=0.0
        )
        self.min_delay = config.getfloat("display", "min_delay_sec", fallback=0.0)
        self.max_delay = config.getfloat("display", "max_delay_sec", fallback=10.0)
        self.step_delay = config.getfloat(
            "display", "delay_step_sec", fallback=0.5
        )

        self.apply_window_flags()
        self.setStyleSheet("background-color: black;")

        self.layout = QtWidgets.QVBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)

        self.label = QtWidgets.QLabel(self)
        self.label.setAlignment(QtCore.Qt.AlignCenter)
        self.layout.addWidget(self.label)

        self.exit_req = False
        self.target_w = 0
        self.target_h = 0

    def apply_window_flags(self):
        flags = QtCore.Qt.Window
        if not self.has_borders:
            flags |= QtCore.Qt.FramelessWindowHint
        self.setWindowFlags(flags)

    def set_display_resolution(self, raw_w, raw_h):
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

    def keyPressEvent(self, event):
        if event.key() in (QtCore.Qt.Key_Q, QtCore.Qt.Key_Escape):
            self.exit_req = True
        elif event.key() in (QtCore.Qt.Key_Plus, QtCore.Qt.Key_Equal):
            self.delay_sec = min(self.max_delay, self.delay_sec + self.step_delay)
        elif event.key() in (QtCore.Qt.Key_Minus, QtCore.Qt.Key_Underscore):
            self.delay_sec = max(self.min_delay, self.delay_sec - self.step_delay)
        elif event.key() == QtCore.Qt.Key_B:
            if not self.is_fullscreen:
                self.has_borders = not self.has_borders
                self.apply_window_flags()
                self.show()
        elif event.key() == QtCore.Qt.Key_F:
            self.is_fullscreen = not self.is_fullscreen
            if self.is_fullscreen:
                self.setMinimumSize(0, 0)
                self.setMaximumSize(16777215, 16777215)
                self.showFullScreen()
            else:
                self.showNormal()
                self.setFixedSize(self.target_w, self.target_h)

    def update_frame(self, frame_bgr):
        frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        h, w, ch = frame_rgb.shape
        bytes_per_line = ch * w
        qimg = QtGui.QImage(
            frame_rgb.data, w, h, bytes_per_line, QtGui.QImage.Format_RGB888
        )

        if self.is_fullscreen:
            pixmap = QtGui.QPixmap.fromImage(qimg).scaled(
                self.size(), QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation
            )
        else:
            pixmap = QtGui.QPixmap.fromImage(qimg).scaled(
                self.size(),
                QtCore.Qt.IgnoreAspectRatio,
                QtCore.Qt.SmoothTransformation,
            )

        self.label.setPixmap(pixmap)

# ==============================================================================
# Stream Loop
# ==============================================================================
def run_stream(target_bus, target_dev, config):
    requested_w = config.getint("camera", "width", fallback=1920)
    requested_h = config.getint("camera", "height", fallback=1080)
    num_buffers = config.getint("camera", "num_buffers", fallback=4)
    cam_timeout = config.getfloat("camera", "timeout", fallback=2.0)
    poll_interval = config.getfloat(
        "camera", "reconnect_poll_interval", fallback=0.7
    )
    max_buffer_frames = config.getint(
        "display", "max_buffer_frames", fallback=1000
    )

    app = QtWidgets.QApplication(sys.argv)
    win = VideoWindow(config)
    win.show()

    base_dir = config.get("recording", "output_base_dir", fallback="recordings")
    dir_prefix = config.get("recording", "dir_prefix", fallback="capture_")
    timestamp_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    save_dir = os.path.join(base_dir, f"{dir_prefix}{timestamp_str}")
    os.makedirs(save_dir, exist_ok=True)

    out_filename = os.path.join(
        save_dir,
        config.get("recording", "video_filename", fallback="video.mjpeg"),
    )
    ts_filename = os.path.join(
        save_dir,
        config.get("recording", "timestamps_filename", fallback="timestamps.txt"),
    )

    frame_buffer = collections.deque(maxlen=max_buffer_frames)
    cap = None
    node_path = None
    locked_devpath = None

    print(f"\n[*] Recording to folder: '{save_dir}/'")

    with open(out_filename, "wb") as out_file, open(
        ts_filename, "w", encoding="utf-8"
    ) as ts_file:
        try:
            while not win.exit_req:
                if cap is None:
                    if locked_devpath:
                        node_path, found_name, usb_info = find_device_node_by_usb(
                            target_bus, target_devpath=locked_devpath
                        )
                        sys.stdout.write(
                            f"\r[!] Waiting for camera on Bus {target_bus} Port {locked_devpath}... "
                        )
                    else:
                        node_path, found_name, usb_info = find_device_node_by_usb(
                            target_bus, target_dev=target_dev
                        )
                        sys.stdout.write(
                            f"\r[!] Searching for camera Bus {target_bus} Device {target_dev}... "
                        )

                    sys.stdout.flush()

                    if not node_path:
                        end_time = time.time() + poll_interval
                        while time.time() < end_time:
                            app.processEvents()
                            time.sleep(0.05)
                        continue

                    if not locked_devpath:
                        locked_devpath = usb_info["devpath"]
                        print(f"\n[+] Locked onto physical USB Port: {locked_devpath}")

                    print(f"\n[+] Found '{found_name}' on {node_path}. Initializing...")
                    try:
                        cap = V4L2MJPEGCapture(
                            node_path,
                            width=requested_w,
                            height=requested_h,
                            num_buffers=num_buffers,
                        )
                        cap.start()
                        win.set_display_resolution(cap.actual_w, cap.actual_h)
                        print(f"[+] Raw hardware stream: {cap.actual_w}x{cap.actual_h}")
                        print(
                            f"[+] Display preview window conformed to: {win.target_w}x{win.target_h}\n"
                        )
                    except Exception as e:
                        print(f"\n[X] Initialization error: {e}")
                        if cap:
                            cap.stop()
                            cap = None
                        app.processEvents()
                        input("\n[TERMINAL] Press [ENTER] to retry opening device...")
                        continue

                try:
                    raw_mjpeg, v4l2_ts = cap.read_frame(timeout=cam_timeout)
                    capture_time = time.time()

                    out_file.write(raw_mjpeg)
                    ts_file.write(f"{v4l2_ts:.6f}\n")

                    np_arr = np.frombuffer(raw_mjpeg, dtype=np.uint8)
                    frame_bgr = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

                    if frame_bgr is not None:
                        frame_buffer.append((capture_time, frame_bgr))

                    now = time.time()
                    target_time = now - win.delay_sec

                    while len(frame_buffer) > 1 and frame_buffer[1][0] <= target_time:
                        frame_buffer.popleft()

                    if frame_buffer:
                        display_frame = frame_buffer[0][1]
                        actual_delay = now - frame_buffer[0][0]
                    else:
                        display_frame = np.zeros(
                            (cap.actual_h, cap.actual_w, 3), dtype=np.uint8
                        )
                        actual_delay = 0.0

                    win.update_frame(display_frame)
                    app.processEvents()

                    file_size_mb = out_file.tell() / (1024 * 1024)
                    sys.stdout.write(
                        f"\r[>] Tgt: {win.delay_sec:04.1f}s | Real: {actual_delay:05.2f}s |"
                        f" Size: {file_size_mb:05.1f}MB [Keys: +/-, b, f, q]   "
                    )
                    sys.stdout.flush()

                except (OSError, IOError, TimeoutError) as err:
                    print()
                    if not os.path.exists(node_path):
                        print(
                            f"\n[!] Camera disconnected! Polling Port {locked_devpath} for reconnection..."
                        )
                        if cap:
                            cap.stop()
                            cap = None
                        frame_buffer.clear()
                        end_time = time.time() + poll_interval
                        while time.time() < end_time:
                            app.processEvents()
                            time.sleep(0.05)
                    else:
                        print(f"\n[!] Stream Error: {err}")
                        if cap:
                            cap.stop()
                            cap = None
                        frame_buffer.clear()
                        app.processEvents()
                        input("\n[TERMINAL] Press [ENTER] to restart stream...")

        finally:
            if cap:
                cap.stop()
            print(f"\n\n[+] Recording safely saved in: '{save_dir}/'")

# ==============================================================================
# Entry Point & Camera Selection
# ==============================================================================
if __name__ == "__main__":
    config = load_or_create_config()
    available = get_available_cameras()

    if not available:
        print("[!] No USB V4L2 cameras detected.")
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
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            config.write(f)
        print(f"[*] Saved camera choice to {CONFIG_FILE}")

    run_stream(target_cam["bus"], target_cam["dev"], config)