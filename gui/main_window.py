"""Minimalistic PyQt5 Control Panel with Summary Dashboard, Hideable Dual Preview, Stream Delay, Scene Pictures, Audio Bridge, Video Monitor, Encoder, and Live Logs."""

from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
from PyQt5 import QtCore, QtGui, QtWidgets

import audio_stream
import encode
import video_stream
from core.logging_setup import LogEntry, get_log_bus, get_logger
from gui.styles import DARK_STYLESHEET

logger = get_logger("gui")

IMAGE_FILE_FILTER = "Images (*.png *.jpg *.jpeg *.bmp *.webp);;All Files (*)"


def _bgr_to_pixmap(frame_bgr: Any, target_size: QtCore.QSize) -> QtGui.QPixmap:
    frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    h, w, ch = frame_rgb.shape
    qimg = QtGui.QImage(frame_rgb.data, w, h, ch * w, QtGui.QImage.Format_RGB888).copy()
    return QtGui.QPixmap.fromImage(qimg).scaled(
        target_size, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation
    )


class _LogSignalBridge(QtCore.QObject):
    """Bridges thread-safe Python logging callbacks onto the Qt main thread."""

    log_received = QtCore.pyqtSignal(object)


class _EncodeWorker(QtCore.QThread):
    progress_changed = QtCore.pyqtSignal(int, str)
    finished_ok = QtCore.pyqtSignal(str)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, target_dir: str, overrides: Dict[str, Any]) -> None:
        super().__init__()
        self.target_dir = target_dir
        self.overrides = overrides
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        try:
            out_path = encode.encode_capture(
                self.target_dir,
                overrides=self.overrides,
                progress_cb=lambda pct, msg: self.progress_changed.emit(pct, msg),
                cancel_event=self.cancel_event,
            )
            self.finished_ok.emit(str(out_path))
        except encode.EncodeCancelled as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            logger.error("Encoding error: %s", exc)
            self.failed.emit(str(exc))


class _AsyncAction(QtCore.QThread):
    """Runs a short blocking audio/device action off the UI thread."""

    done = QtCore.pyqtSignal(bool, str)

    def __init__(self, fn: Any, label: str) -> None:
        super().__init__()
        self._fn = fn
        self._label = label

    def run(self) -> None:
        try:
            self._fn()
            self.done.emit(True, self._label)
        except Exception as exc:
            logger.error("%s failed: %s", self._label, exc)
            self.done.emit(False, str(exc))


class MainWindow(QtWidgets.QMainWindow):
    _video_stats_signal = QtCore.pyqtSignal(object)
    _video_stopped_signal = QtCore.pyqtSignal()
    _live_preview_signal = QtCore.pyqtSignal(object)
    _streamed_preview_signal = QtCore.pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("AV Stream Control")
        self.resize(880, 780)
        self.setMinimumSize(720, 600)
        self.setStyleSheet(DARK_STYLESHEET)

        # Services
        self.audio_service = audio_stream.AudioBridgeService()
        self.video_config = video_stream.load_or_create_config()
        self.video_session: Optional[video_stream.VideoCaptureSession] = None
        self.video_window: Any = None
        self.encode_worker: Optional[_EncodeWorker] = None
        self._bg_workers: List[QtCore.QThread] = []

        self._audio_sources: List[Dict[str, str]] = []
        self._cameras: List[Dict[str, Any]] = []
        self._preview_visible = True
        self._standby_active = False
        self._last_live_preview_ts = 0.0
        self._last_streamed_preview_ts = 0.0

        # Apply saved global stream delay to audio service on startup
        init_stream_delay = self.video_config.getfloat("display", "stream_delay_sec", fallback=0.0)
        if init_stream_delay > 0.0:
            self.audio_service.set_stream_delay(init_stream_delay)

        # Log bus bridge
        self._log_bridge = _LogSignalBridge()
        self._log_bridge.log_received.connect(self._append_log_entry)
        self._log_entries: List[LogEntry] = []

        self._video_stats_signal.connect(self._apply_video_stats)
        self._video_stopped_signal.connect(self._on_video_stopped)
        self._live_preview_signal.connect(self._render_live_preview)
        self._streamed_preview_signal.connect(self._render_streamed_preview)

        self._build_ui()

        # Subscribe to centralized log bus
        get_log_bus().subscribe(self._on_log_from_any_thread, replay=True)

        # Initial device discovery
        self._refresh_audio_sources()
        self._refresh_cameras()
        self._refresh_capture_dirs()

        # Periodic status/meter refresh (10 Hz)
        self._ui_timer = QtCore.QTimer(self)
        self._ui_timer.timeout.connect(self._poll_status)
        self._ui_timer.start(100)

        logger.info("AV Stream Control GUI initialized.")

    # ==================================================================
    # UI Construction
    # ==================================================================
    def _build_ui(self) -> None:
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # --- Top Header Bar ---
        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("AV Stream Control")
        title.setStyleSheet("font-size: 16px; font-weight: 700; color: #ffffff;")
        header.addWidget(title)
        header.addStretch()

        self.btn_toggle_preview = QtWidgets.QPushButton("Hide Preview")
        self.btn_toggle_preview.setToolTip("Show or hide the compact Real-Time & Streamed preview windows")
        self.btn_toggle_preview.clicked.connect(self._toggle_preview_panel)
        header.addWidget(self.btn_toggle_preview)

        self.pill_audio = QtWidgets.QLabel("Audio: Idle")
        self.pill_audio.setObjectName("statusPill")
        self.pill_video = QtWidgets.QLabel("Video: Idle")
        self.pill_video.setObjectName("statusPill")
        self.pill_rec = QtWidgets.QLabel("Rec: Off")
        self.pill_rec.setObjectName("statusPill")
        header.addWidget(self.pill_audio)
        header.addWidget(self.pill_video)
        header.addWidget(self.pill_rec)

        self.btn_stop_all = QtWidgets.QPushButton("Stop All")
        self.btn_stop_all.setObjectName("dangerBtn")
        self.btn_stop_all.clicked.connect(self._stop_all)
        header.addWidget(self.btn_stop_all)
        root.addLayout(header)

        # --- Compact Dual Preview Panel (Hideable) ---
        self.preview_container = self._build_preview_panel()
        root.addWidget(self.preview_container)

        # --- Main Splitter: Controls (top) + Live Logs (bottom) ---
        splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        root.addWidget(splitter, 1)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(self._build_summary_tab(), "Summary")
        self.tabs.addTab(self._build_audio_tab(), "Audio Bridge")
        self.tabs.addTab(self._build_video_tab(), "Video Monitor")
        self.tabs.addTab(self._build_encode_tab(), "Encode MP4")
        splitter.addWidget(self.tabs)

        splitter.addWidget(self._build_logs_panel())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

    def _build_preview_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(panel)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)

        # Real-Time (0-delay) preview
        live_box = QtWidgets.QGroupBox("Real-Time (Live Camera)")
        live_lay = QtWidgets.QVBoxLayout(live_box)
        live_lay.setContentsMargins(6, 6, 6, 6)
        self.lbl_preview_live = QtWidgets.QLabel("Camera Idle")
        self.lbl_preview_live.setAlignment(QtCore.Qt.AlignCenter)
        self.lbl_preview_live.setFixedHeight(150)
        self.lbl_preview_live.setStyleSheet("background-color: #0b0d10; color: #6e7684; border-radius: 4px;")
        live_lay.addWidget(self.lbl_preview_live)
        row.addWidget(live_box, 1)

        # Streamed (Delayed / Standby / Disconnect) preview
        stream_box = QtWidgets.QGroupBox("Streamed Output (Delayed / Scene)")
        stream_lay = QtWidgets.QVBoxLayout(stream_box)
        stream_lay.setContentsMargins(6, 6, 6, 6)
        self.lbl_preview_streamed = QtWidgets.QLabel("Output Idle")
        self.lbl_preview_streamed.setAlignment(QtCore.Qt.AlignCenter)
        self.lbl_preview_streamed.setFixedHeight(150)
        self.lbl_preview_streamed.setStyleSheet("background-color: #0b0d10; color: #6e7684; border-radius: 4px;")
        stream_lay.addWidget(self.lbl_preview_streamed)
        row.addWidget(stream_box, 1)

        return panel

    def _build_summary_tab(self) -> QtWidgets.QWidget:
        tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(tab)
        layout.setSpacing(8)

        # Master Action Row
        master_box = QtWidgets.QGroupBox("Master Controls")
        m_vbox = QtWidgets.QVBoxLayout(master_box)
        m_vbox.setSpacing(8)

        m_row = QtWidgets.QHBoxLayout()
        m_row.setSpacing(8)

        self.btn_sum_record_both = QtWidgets.QPushButton("Record Audio + Video")
        self.btn_sum_record_both.setObjectName("dangerBtn")
        self.btn_sum_record_both.setMinimumHeight(32)
        self.btn_sum_record_both.setToolTip(
            "Automatically starts Audio Bridge & Video Monitor if idle, then records both audio and raw video."
        )
        self.btn_sum_record_both.clicked.connect(self._toggle_record_both)
        m_row.addWidget(self.btn_sum_record_both, 2)

        self.btn_sum_stream_both = QtWidgets.QPushButton("Start Audio + Video")
        self.btn_sum_stream_both.setObjectName("primaryBtn")
        self.btn_sum_stream_both.setMinimumHeight(32)
        self.btn_sum_stream_both.setToolTip("Start/Stop live Audio Bridge and Video Monitor preview (does not auto-record)")
        self.btn_sum_stream_both.clicked.connect(self._toggle_stream_both)
        m_row.addWidget(self.btn_sum_stream_both, 2)

        self.btn_sum_standby = QtWidgets.QPushButton("Show Picture")
        self.btn_sum_standby.setMinimumHeight(32)
        self.btn_sum_standby.setToolTip("Display your Standby Picture (works even before starting the camera stream!)")
        self.btn_sum_standby.clicked.connect(self._toggle_standby_picture)
        m_row.addWidget(self.btn_sum_standby, 1)

        btn_sum_mic = QtWidgets.QPushButton("Restart Mic")
        btn_sum_mic.setMinimumHeight(32)
        btn_sum_mic.setToolTip("Soft-reconnect Slot 1 Microphone")
        btn_sum_mic.clicked.connect(lambda: self._restart_single_input(0))
        m_row.addWidget(btn_sum_mic, 1)

        btn_sum_hard = QtWidgets.QPushButton("Hard Reset Audio")
        btn_sum_hard.setObjectName("warnBtn")
        btn_sum_hard.setMinimumHeight(32)
        btn_sum_hard.setToolTip("Full PortAudio + PulseAudio sink reset (after USB mic replug)")
        btn_sum_hard.clicked.connect(self._hard_reset_audio)
        m_row.addWidget(btn_sum_hard, 1)

        self.btn_sum_cam_reconn = QtWidgets.QPushButton("Reconnect Cam")
        self.btn_sum_cam_reconn.setMinimumHeight(32)
        self.btn_sum_cam_reconn.setEnabled(False)
        self.btn_sum_cam_reconn.clicked.connect(self._reconnect_camera)
        m_row.addWidget(self.btn_sum_cam_reconn, 1)
        m_vbox.addLayout(m_row)

        # Global Stream Delay Row (applied ON TOP of both audio & video delays!)
        sd_row = QtWidgets.QHBoxLayout()
        sd_lbl = QtWidgets.QLabel("Stream Delay (Audio + Video):")
        sd_lbl.setStyleSheet("font-weight: 500; color: #cfd4dc;")
        sd_row.addWidget(sd_lbl)

        self.spin_stream_delay = QtWidgets.QDoubleSpinBox()
        self.spin_stream_delay.setRange(0.0, 30.0)
        self.spin_stream_delay.setSingleStep(0.5)
        self.spin_stream_delay.setSuffix(" s")
        self.spin_stream_delay.setValue(self.video_config.getfloat("display", "stream_delay_sec", fallback=0.0))
        self.spin_stream_delay.setToolTip("Extra delay added on top of BOTH audio slot delays and video monitor delay")
        self.spin_stream_delay.valueChanged.connect(self._on_stream_delay_changed)
        sd_row.addWidget(self.spin_stream_delay)

        btn_sd_m = QtWidgets.QPushButton("-1s")
        btn_sd_m.setFixedWidth(44)
        btn_sd_m.clicked.connect(lambda: self.spin_stream_delay.setValue(self.spin_stream_delay.value() - 1.0))
        btn_sd_p = QtWidgets.QPushButton("+1s")
        btn_sd_p.setFixedWidth(44)
        btn_sd_p.clicked.connect(lambda: self.spin_stream_delay.setValue(self.spin_stream_delay.value() + 1.0))
        btn_sd_z = QtWidgets.QPushButton("0s")
        btn_sd_z.setFixedWidth(40)
        btn_sd_z.clicked.connect(lambda: self.spin_stream_delay.setValue(0.0))
        sd_row.addWidget(btn_sd_m)
        sd_row.addWidget(btn_sd_p)
        sd_row.addWidget(btn_sd_z)

        self.lbl_stream_delay_info = QtWidgets.QLabel("Added on top of individual audio & video delays")
        self.lbl_stream_delay_info.setObjectName("mutedLabel")
        sd_row.addWidget(self.lbl_stream_delay_info, 1)
        m_vbox.addLayout(sd_row)

        layout.addWidget(master_box)

        # Two-column live status cards
        cards_row = QtWidgets.QHBoxLayout()
        cards_row.setSpacing(10)

        # --- Audio Summary Card ---
        audio_card = QtWidgets.QGroupBox("Audio Bridge")
        ac = QtWidgets.QGridLayout(audio_card)
        ac.setVerticalSpacing(5)

        self.lbl_sum_audio_state = QtWidgets.QLabel("Idle")
        self.lbl_sum_audio_state.setStyleSheet("font-weight: 600;")
        self.btn_sum_audio_toggle = QtWidgets.QPushButton("Start")
        self.btn_sum_audio_toggle.clicked.connect(self._toggle_audio_bridge)
        ac.addWidget(QtWidgets.QLabel("Status:"), 0, 0)
        ac.addWidget(self.lbl_sum_audio_state, 0, 1)
        ac.addWidget(self.btn_sum_audio_toggle, 0, 2)

        self.lbl_sum_slot1 = QtWidgets.QLabel("Slot 1 (Mic): -")
        self.lbl_sum_slot1.setObjectName("mutedLabel")
        self.vu_sum_slot1 = QtWidgets.QProgressBar()
        self.vu_sum_slot1.setObjectName("vuMeter")
        self.vu_sum_slot1.setRange(0, 100)
        self.vu_sum_slot1.setTextVisible(False)
        ac.addWidget(self.lbl_sum_slot1, 1, 0, 1, 3)
        ac.addWidget(self.vu_sum_slot1, 2, 0, 1, 3)

        self.lbl_sum_slot2 = QtWidgets.QLabel("Slot 2: -")
        self.lbl_sum_slot2.setObjectName("mutedLabel")
        self.vu_sum_slot2 = QtWidgets.QProgressBar()
        self.vu_sum_slot2.setObjectName("vuMeter")
        self.vu_sum_slot2.setRange(0, 100)
        self.vu_sum_slot2.setTextVisible(False)
        ac.addWidget(self.lbl_sum_slot2, 3, 0, 1, 3)
        ac.addWidget(self.vu_sum_slot2, 4, 0, 1, 3)

        self.lbl_sum_audio_rec = QtWidgets.QLabel("Recording: Off")
        self.lbl_sum_audio_rec.setObjectName("mutedLabel")
        ac.addWidget(self.lbl_sum_audio_rec, 5, 0, 1, 3)

        cards_row.addWidget(audio_card, 1)

        # --- Video Summary Card ---
        video_card = QtWidgets.QGroupBox("Video Monitor")
        vc = QtWidgets.QGridLayout(video_card)
        vc.setVerticalSpacing(5)

        self.lbl_sum_video_state = QtWidgets.QLabel("Idle")
        self.lbl_sum_video_state.setStyleSheet("font-weight: 600;")
        self.btn_sum_video_toggle = QtWidgets.QPushButton("Start")
        self.btn_sum_video_toggle.clicked.connect(self._toggle_video)
        vc.addWidget(QtWidgets.QLabel("Status:"), 0, 0)
        vc.addWidget(self.lbl_sum_video_state, 0, 1)
        vc.addWidget(self.btn_sum_video_toggle, 0, 2)

        self.lbl_sum_cam_info = QtWidgets.QLabel("Camera: -")
        self.lbl_sum_cam_info.setObjectName("mutedLabel")
        vc.addWidget(self.lbl_sum_cam_info, 1, 0, 1, 3)

        delay_bar = QtWidgets.QHBoxLayout()
        self.lbl_sum_delay = QtWidgets.QLabel("Delay: 0.0s")
        self.lbl_sum_delay.setObjectName("mutedLabel")
        btn_vd_minus = QtWidgets.QPushButton("-0.5s")
        btn_vd_minus.setFixedWidth(54)
        btn_vd_minus.clicked.connect(lambda: self.spin_video_delay.setValue(self.spin_video_delay.value() - 0.5))
        btn_vd_plus = QtWidgets.QPushButton("+0.5s")
        btn_vd_plus.setFixedWidth(54)
        btn_vd_plus.clicked.connect(lambda: self.spin_video_delay.setValue(self.spin_video_delay.value() + 0.5))
        delay_bar.addWidget(self.lbl_sum_delay, 1)
        delay_bar.addWidget(btn_vd_minus)
        delay_bar.addWidget(btn_vd_plus)
        vc.addLayout(delay_bar, 2, 0, 1, 3)

        self.lbl_sum_video_rec = QtWidgets.QLabel("Recording: Off (Preview Only)")
        self.lbl_sum_video_rec.setObjectName("mutedLabel")
        vc.addWidget(self.lbl_sum_video_rec, 3, 0, 1, 3)

        vc.setRowStretch(4, 1)
        cards_row.addWidget(video_card, 1)

        layout.addLayout(cards_row)

        # Quick Encode Strip
        enc_bar = QtWidgets.QHBoxLayout()
        self.lbl_sum_latest_cap = QtWidgets.QLabel("Latest capture: None")
        self.lbl_sum_latest_cap.setObjectName("mutedLabel")
        enc_bar.addWidget(self.lbl_sum_latest_cap, 1)

        self.btn_sum_encode_latest = QtWidgets.QPushButton("Encode Latest Capture")
        self.btn_sum_encode_latest.clicked.connect(self._encode_latest_from_summary)
        enc_bar.addWidget(self.btn_sum_encode_latest)
        layout.addLayout(enc_bar)
        layout.addStretch()
        return tab

    def _build_audio_tab(self) -> QtWidgets.QWidget:
        tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(tab)
        layout.setSpacing(8)

        # Control bar
        top_row = QtWidgets.QHBoxLayout()
        self.btn_audio_toggle = QtWidgets.QPushButton("Start Audio Bridge")
        self.btn_audio_toggle.setObjectName("primaryBtn")
        self.btn_audio_toggle.clicked.connect(self._toggle_audio_bridge)
        top_row.addWidget(self.btn_audio_toggle)

        self.btn_restart_all_inputs = QtWidgets.QPushButton("Restart Inputs")
        self.btn_restart_all_inputs.setToolTip("Soft-reconnect all active audio input slots")
        self.btn_restart_all_inputs.clicked.connect(self._restart_all_inputs)
        top_row.addWidget(self.btn_restart_all_inputs)

        self.btn_hard_reset = QtWidgets.QPushButton("Hard Reset Audio")
        self.btn_hard_reset.setObjectName("warnBtn")
        self.btn_hard_reset.setToolTip("Re-initialize PortAudio & null-sink (use after USB mic replug or PipeWire restart)")
        self.btn_hard_reset.clicked.connect(self._hard_reset_audio)
        top_row.addWidget(self.btn_hard_reset)

        self.btn_refresh_audio = QtWidgets.QPushButton("Refresh Devices")
        self.btn_refresh_audio.clicked.connect(self._refresh_audio_sources)
        top_row.addWidget(self.btn_refresh_audio)

        top_row.addStretch()
        sink_lbl = QtWidgets.QLabel(f"Sink: {self.audio_service.settings.out_sink_name}")
        sink_lbl.setObjectName("mutedLabel")
        top_row.addWidget(sink_lbl)
        layout.addLayout(top_row)

        # Input Slots (Slot 1 = Microphone, Slot 2 = Desktop / Loopback)
        self._slot_widgets: List[Dict[str, Any]] = []
        slot_titles = ["Slot 1 — Microphone", "Slot 2 — Secondary / Loopback"]
        for idx, title in enumerate(slot_titles):
            box = QtWidgets.QGroupBox(title)
            g = QtWidgets.QGridLayout(box)
            g.setVerticalSpacing(6)

            combo = QtWidgets.QComboBox()
            combo.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
            combo.activated.connect(lambda _i, s=idx: self._on_slot_device_selected(s))

            btn_restart = QtWidgets.QPushButton("Restart Mic" if idx == 0 else "Restart Input")
            btn_restart.setToolTip("Reconnect this audio input stream without interrupting the bridge")
            btn_restart.clicked.connect(lambda _c=False, s=idx: self._restart_single_input(s))

            status_lbl = QtWidgets.QLabel("Standby")
            status_lbl.setObjectName("mutedLabel")
            status_lbl.setMinimumWidth(80)

            g.addWidget(QtWidgets.QLabel("Source:"), 0, 0)
            g.addWidget(combo, 0, 1, 1, 3)
            g.addWidget(btn_restart, 0, 4)
            g.addWidget(status_lbl, 0, 5)

            # Volume slider + Delay spinbox
            vol_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
            vol_slider.setRange(0, 200)
            init_vol = int(round(self.audio_service.input_managers[idx].volume * 100))
            vol_slider.setValue(max(0, min(200, init_vol)))
            vol_val_lbl = QtWidgets.QLabel(f"{vol_slider.value()}%")
            vol_val_lbl.setMinimumWidth(40)
            vol_slider.valueChanged.connect(lambda v, s=idx, lbl=vol_val_lbl: self._on_slot_volume_changed(s, v, lbl))

            delay_spin = QtWidgets.QSpinBox()
            delay_spin.setRange(0, 5000)
            delay_spin.setSingleStep(10)
            delay_spin.setSuffix(" ms")
            delay_spin.setValue(int(round(self.audio_service.input_managers[idx].delay_ms)))
            delay_spin.editingFinished.connect(lambda s=idx, sp=delay_spin: self._on_slot_delay_changed(s, sp.value()))

            g.addWidget(QtWidgets.QLabel("Volume:"), 1, 0)
            g.addWidget(vol_slider, 1, 1)
            g.addWidget(vol_val_lbl, 1, 2)
            g.addWidget(QtWidgets.QLabel("Delay:"), 1, 3)
            g.addWidget(delay_spin, 1, 4, 1, 2)

            # Slim VU Meter
            vu = QtWidgets.QProgressBar()
            vu.setObjectName("vuMeter")
            vu.setRange(0, 100)
            vu.setTextVisible(False)
            vu.setValue(0)
            g.addWidget(vu, 2, 0, 1, 6)

            self._slot_widgets.append(
                {
                    "combo": combo,
                    "status": status_lbl,
                    "vol_slider": vol_slider,
                    "delay_spin": delay_spin,
                    "vu": vu,
                }
            )
            layout.addWidget(box)

        # Recording & Save Row
        rec_row = QtWidgets.QHBoxLayout()
        self.combo_rec_fmt = QtWidgets.QComboBox()
        self.combo_rec_fmt.addItems(["mp3", "wav"])
        self.combo_rec_fmt.setCurrentText(self.audio_service.settings.rec_format)
        self.combo_rec_fmt.setFixedWidth(72)

        self.btn_audio_rec = QtWidgets.QPushButton("Start Audio Recording")
        self.btn_audio_rec.clicked.connect(self._toggle_audio_recording)

        self.lbl_audio_rec_path = QtWidgets.QLabel("")
        self.lbl_audio_rec_path.setObjectName("mutedLabel")

        self.btn_save_audio_cfg = QtWidgets.QPushButton("Save Config")
        self.btn_save_audio_cfg.clicked.connect(self._save_audio_config)

        rec_row.addWidget(QtWidgets.QLabel("Format:"))
        rec_row.addWidget(self.combo_rec_fmt)
        rec_row.addWidget(self.btn_audio_rec)
        rec_row.addWidget(self.lbl_audio_rec_path, 1)
        rec_row.addWidget(self.btn_save_audio_cfg)
        layout.addLayout(rec_row)
        layout.addStretch()
        return tab

    def _build_video_tab(self) -> QtWidgets.QWidget:
        tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(tab)
        layout.setSpacing(8)

        # Camera selection row
        cam_row = QtWidgets.QHBoxLayout()
        cam_row.addWidget(QtWidgets.QLabel("Camera:"))
        self.combo_camera = QtWidgets.QComboBox()
        self.combo_camera.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        cam_row.addWidget(self.combo_camera, 1)

        btn_refresh_cam = QtWidgets.QPushButton("Refresh")
        btn_refresh_cam.clicked.connect(self._refresh_cameras)
        cam_row.addWidget(btn_refresh_cam)
        layout.addLayout(cam_row)

        # Actions row (viewing video does NOT auto-record; recording is toggled explicitly)
        act_row = QtWidgets.QHBoxLayout()
        self.btn_video_toggle = QtWidgets.QPushButton("Start Video Monitor")
        self.btn_video_toggle.setObjectName("primaryBtn")
        self.btn_video_toggle.clicked.connect(self._toggle_video)
        act_row.addWidget(self.btn_video_toggle)

        self.btn_video_rec = QtWidgets.QPushButton("Start Video Recording")
        self.btn_video_rec.setToolTip("Record raw MJPEG + hardware timestamps (starts monitor automatically if idle)")
        self.btn_video_rec.clicked.connect(self._toggle_video_recording)
        act_row.addWidget(self.btn_video_rec)

        self.btn_video_reconnect = QtWidgets.QPushButton("Reconnect Camera")
        self.btn_video_reconnect.setEnabled(False)
        self.btn_video_reconnect.clicked.connect(self._reconnect_camera)
        act_row.addWidget(self.btn_video_reconnect)

        act_row.addStretch()
        layout.addLayout(act_row)

        # Delay & Window Controls
        ctrl_box = QtWidgets.QGroupBox("Monitor Controls")
        cg = QtWidgets.QHBoxLayout(ctrl_box)

        cg.addWidget(QtWidgets.QLabel("Video Delay:"))
        self.spin_video_delay = QtWidgets.QDoubleSpinBox()
        self.spin_video_delay.setRange(
            self.video_config.getfloat("display", "min_delay_sec", fallback=0.0),
            self.video_config.getfloat("display", "max_delay_sec", fallback=10.0),
        )
        self.spin_video_delay.setSingleStep(self.video_config.getfloat("display", "delay_step_sec", fallback=0.5))
        self.spin_video_delay.setSuffix(" s")
        self.spin_video_delay.setValue(self.video_config.getfloat("display", "initial_delay_sec", fallback=0.0))
        self.spin_video_delay.valueChanged.connect(self._on_video_delay_changed)
        cg.addWidget(self.spin_video_delay)

        btn_d_minus = QtWidgets.QPushButton("-0.5s")
        btn_d_minus.clicked.connect(lambda: self.spin_video_delay.setValue(self.spin_video_delay.value() - 0.5))
        btn_d_plus = QtWidgets.QPushButton("+0.5s")
        btn_d_plus.clicked.connect(lambda: self.spin_video_delay.setValue(self.spin_video_delay.value() + 0.5))
        cg.addWidget(btn_d_minus)
        cg.addWidget(btn_d_plus)

        cg.addSpacing(12)
        self.btn_video_borders = QtWidgets.QPushButton("Toggle Borders")
        self.btn_video_borders.setEnabled(False)
        self.btn_video_borders.clicked.connect(lambda: self.video_window and self.video_window.toggle_borders())
        cg.addWidget(self.btn_video_borders)

        self.btn_video_fullscreen = QtWidgets.QPushButton("Toggle Fullscreen")
        self.btn_video_fullscreen.setEnabled(False)
        self.btn_video_fullscreen.clicked.connect(lambda: self.video_window and self.video_window.toggle_fullscreen())
        cg.addWidget(self.btn_video_fullscreen)
        cg.addStretch()
        layout.addWidget(ctrl_box)

        # Scene Pictures (Disconnect / Technical Difficulties + Manual Standby)
        pic_box = QtWidgets.QGroupBox("Scene Pictures (Disconnect & Standby)")
        pg = QtWidgets.QGridLayout(pic_box)
        pg.setVerticalSpacing(6)

        self.edit_disconnect_img = QtWidgets.QLineEdit(
            self.video_config.get("display", "disconnect_image", fallback="").strip()
        )
        self.edit_disconnect_img.setPlaceholderText("Picture shown automatically when camera disconnects (e.g. Technical Difficulties)")
        self.edit_disconnect_img.editingFinished.connect(self._apply_disconnect_image_from_edit)

        btn_disc_browse = QtWidgets.QPushButton("Browse...")
        btn_disc_browse.clicked.connect(self._browse_disconnect_image)
        btn_disc_clear = QtWidgets.QPushButton("Clear")
        btn_disc_clear.clicked.connect(lambda: self._set_disconnect_image(""))

        pg.addWidget(QtWidgets.QLabel("On Disconnect:"), 0, 0)
        pg.addWidget(self.edit_disconnect_img, 0, 1)
        pg.addWidget(btn_disc_browse, 0, 2)
        pg.addWidget(btn_disc_clear, 0, 3)

        self.edit_standby_img = QtWidgets.QLineEdit(
            self.video_config.get("display", "standby_image", fallback="").strip()
        )
        self.edit_standby_img.setPlaceholderText("Picture shown manually on demand (e.g. Starting Soon / BRB)")
        self.edit_standby_img.editingFinished.connect(self._apply_standby_image_from_edit)

        btn_stby_browse = QtWidgets.QPushButton("Browse...")
        btn_stby_browse.clicked.connect(self._browse_standby_image)
        self.btn_video_standby = QtWidgets.QPushButton("Show Picture")
        self.btn_video_standby.clicked.connect(self._toggle_standby_picture)

        pg.addWidget(QtWidgets.QLabel("Standby Picture:"), 1, 0)
        pg.addWidget(self.edit_standby_img, 1, 1)
        pg.addWidget(btn_stby_browse, 1, 2)
        pg.addWidget(self.btn_video_standby, 1, 3)

        layout.addWidget(pic_box)

        # Telemetry label
        self.lbl_video_stats = QtWidgets.QLabel("Status: Idle")
        self.lbl_video_stats.setObjectName("mutedLabel")
        layout.addWidget(self.lbl_video_stats)
        layout.addStretch()
        return tab

    def _build_encode_tab(self) -> QtWidgets.QWidget:
        tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(tab)
        layout.setSpacing(10)

        # Capture folder row
        dir_row = QtWidgets.QHBoxLayout()
        dir_row.addWidget(QtWidgets.QLabel("Capture:"))
        self.combo_capture_dir = QtWidgets.QComboBox()
        self.combo_capture_dir.setEditable(True)
        self.combo_capture_dir.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        dir_row.addWidget(self.combo_capture_dir, 1)

        btn_ref_dirs = QtWidgets.QPushButton("Refresh")
        btn_ref_dirs.clicked.connect(self._refresh_capture_dirs)
        dir_row.addWidget(btn_ref_dirs)

        btn_browse = QtWidgets.QPushButton("Browse...")
        btn_browse.clicked.connect(self._browse_capture_dir)
        dir_row.addWidget(btn_browse)
        layout.addLayout(dir_row)

        # Options row
        opt_row = QtWidgets.QHBoxLayout()
        opt_row.addWidget(QtWidgets.QLabel("Mode:"))
        self.combo_enc_mode = QtWidgets.QComboBox()
        self.combo_enc_mode.addItems(["cfr", "vfr"])
        self.combo_enc_mode.setCurrentText(self.video_config.get("encoding", "mode", fallback="cfr"))
        opt_row.addWidget(self.combo_enc_mode)

        opt_row.addWidget(QtWidgets.QLabel("FPS:"))
        self.spin_enc_fps = QtWidgets.QSpinBox()
        self.spin_enc_fps.setRange(1, 240)
        self.spin_enc_fps.setValue(self.video_config.getint("encoding", "target_fps", fallback=60))
        opt_row.addWidget(self.spin_enc_fps)

        opt_row.addWidget(QtWidgets.QLabel("CRF:"))
        self.spin_enc_crf = QtWidgets.QSpinBox()
        self.spin_enc_crf.setRange(0, 51)
        self.spin_enc_crf.setValue(self.video_config.getint("encoding", "crf", fallback=18))
        opt_row.addWidget(self.spin_enc_crf)

        opt_row.addWidget(QtWidgets.QLabel("Preset:"))
        self.combo_enc_preset = QtWidgets.QComboBox()
        self.combo_enc_preset.addItems(["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"])
        self.combo_enc_preset.setCurrentText(self.video_config.get("encoding", "preset", fallback="fast"))
        opt_row.addWidget(self.combo_enc_preset)
        opt_row.addStretch()
        layout.addLayout(opt_row)

        # Start / Cancel row
        run_row = QtWidgets.QHBoxLayout()
        self.btn_encode_start = QtWidgets.QPushButton("Encode to MP4")
        self.btn_encode_start.setObjectName("primaryBtn")
        self.btn_encode_start.clicked.connect(self._start_encode)
        run_row.addWidget(self.btn_encode_start)

        self.btn_encode_cancel = QtWidgets.QPushButton("Cancel")
        self.btn_encode_cancel.setEnabled(False)
        self.btn_encode_cancel.clicked.connect(self._cancel_encode)
        run_row.addWidget(self.btn_encode_cancel)

        self.lbl_encode_status = QtWidgets.QLabel("Ready")
        self.lbl_encode_status.setObjectName("mutedLabel")
        run_row.addWidget(self.lbl_encode_status, 1)
        layout.addLayout(run_row)

        self.prog_encode = QtWidgets.QProgressBar()
        self.prog_encode.setRange(0, 100)
        self.prog_encode.setValue(0)
        layout.addWidget(self.prog_encode)
        layout.addStretch()
        return tab

    def _build_logs_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(6)

        bar = QtWidgets.QHBoxLayout()
        lbl = QtWidgets.QLabel("Logs")
        lbl.setStyleSheet("font-weight: 600; color: #cfd4dc;")
        bar.addWidget(lbl)

        bar.addSpacing(8)
        self.combo_log_level = QtWidgets.QComboBox()
        self.combo_log_level.addItems(["ALL", "INFO+", "WARN+", "ERROR"])
        self.combo_log_level.setCurrentText("INFO+")
        self.combo_log_level.currentTextChanged.connect(self._rebuild_log_view)
        bar.addWidget(self.combo_log_level)

        self.combo_log_source = QtWidgets.QComboBox()
        self.combo_log_source.addItems(["All Sources", "audio", "video", "encode", "gui"])
        self.combo_log_source.currentTextChanged.connect(self._rebuild_log_view)
        bar.addWidget(self.combo_log_source)

        bar.addStretch()
        btn_clear = QtWidgets.QPushButton("Clear")
        btn_clear.clicked.connect(self._clear_logs)
        bar.addWidget(btn_clear)

        btn_export = QtWidgets.QPushButton("Export...")
        btn_export.clicked.connect(self._export_logs)
        bar.addWidget(btn_export)
        layout.addLayout(bar)

        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setObjectName("logView")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        layout.addWidget(self.log_view, 1)
        return panel

    # ==================================================================
    # Background Helper
    # ==================================================================
    def _run_bg(self, fn: Any, label: str, on_done: Optional[Any] = None) -> None:
        worker = _AsyncAction(fn, label)
        self._bg_workers.append(worker)

        def _cleanup(ok: bool, msg: str) -> None:
            if worker in self._bg_workers:
                self._bg_workers.remove(worker)
            if on_done:
                on_done(ok, msg)

        worker.done.connect(_cleanup)
        worker.start()

    # ==================================================================
    # Dual Preview Panel & Stream Delay
    # ==================================================================
    def _toggle_preview_panel(self) -> None:
        self._preview_visible = not self._preview_visible
        self.preview_container.setVisible(self._preview_visible)
        self.btn_toggle_preview.setText("Hide Preview" if self._preview_visible else "Show Preview")
        if self.video_session is not None:
            self.video_session.set_live_preview_enabled(self._preview_visible)

    def _on_live_frame_from_worker(self, frame_bgr: Any, _w: int, _h: int) -> None:
        if not self._preview_visible:
            return
        now = time.monotonic()
        if (now - self._last_live_preview_ts) >= 0.05:
            self._last_live_preview_ts = now
            self._live_preview_signal.emit(frame_bgr)

    def _on_streamed_frame_from_worker(self, frame_bgr: Any, w: int, h: int) -> None:
        # Always forward full-rate frames to the dedicated VideoWindow
        if self.video_window is not None:
            self.video_window.push_frame(frame_bgr, w, h)
        if not self._preview_visible:
            return
        now = time.monotonic()
        if (now - self._last_streamed_preview_ts) >= 0.05:
            self._last_streamed_preview_ts = now
            self._streamed_preview_signal.emit(frame_bgr)

    @QtCore.pyqtSlot(object)
    def _render_live_preview(self, frame_bgr: Any) -> None:
        if self._preview_visible and frame_bgr is not None:
            self.lbl_preview_live.setPixmap(_bgr_to_pixmap(frame_bgr, self.lbl_preview_live.size()))

    @QtCore.pyqtSlot(object)
    def _render_streamed_preview(self, frame_bgr: Any) -> None:
        if self._preview_visible and frame_bgr is not None:
            self.lbl_preview_streamed.setPixmap(_bgr_to_pixmap(frame_bgr, self.lbl_preview_streamed.size()))

    def _on_stream_delay_changed(self, value: float) -> None:
        self.audio_service.set_stream_delay(value)
        if self.video_session is not None:
            self.video_session.set_stream_delay(value)
        self.video_config.set("display", "stream_delay_sec", f"{value:.1f}")
        try:
            video_stream.save_video_config(self.video_config)
        except Exception as exc:
            logger.debug("Could not persist stream_delay_sec: %s", exc)

    # ==================================================================
    # Disconnect & Standby Picture Controls
    # ==================================================================
    def _set_disconnect_image(self, path: str) -> None:
        clean = path.strip()
        self.edit_disconnect_img.setText(clean)
        self.video_config.set("display", "disconnect_image", clean)
        try:
            video_stream.save_video_config(self.video_config)
        except Exception as exc:
            logger.warning("Could not save disconnect_image: %s", exc)
        if self.video_session is not None:
            self.video_session.set_disconnect_image(clean)

    def _apply_disconnect_image_from_edit(self) -> None:
        self._set_disconnect_image(self.edit_disconnect_img.text())

    def _browse_disconnect_image(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Select Disconnect Picture", "", IMAGE_FILE_FILTER)
        if path:
            self._set_disconnect_image(path)

    def _set_standby_image(self, path: str) -> None:
        clean = path.strip()
        self.edit_standby_img.setText(clean)
        self.video_config.set("display", "standby_image", clean)
        try:
            video_stream.save_video_config(self.video_config)
        except Exception as exc:
            logger.warning("Could not save standby_image: %s", exc)
        if self.video_session is not None:
            self.video_session.set_standby_image(clean)
        if self._standby_active:
            self._push_standby_to_output()

    def _apply_standby_image_from_edit(self) -> None:
        self._set_standby_image(self.edit_standby_img.text())

    def _browse_standby_image(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Select Standby Picture", "", IMAGE_FILE_FILTER)
        if path:
            self._set_standby_image(path)

    def _ensure_video_window(self) -> Any:
        if self.video_window is None:
            self.video_window = video_stream.create_video_window(
                self.video_config,
                session=self.video_session,
                on_close=self._on_video_window_closed,
            )
            self.video_window.show()
            if self.video_config.getboolean("display", "start_fullscreen", fallback=False):
                self.video_window.showFullScreen()
            self.btn_video_borders.setEnabled(True)
            self.btn_video_fullscreen.setEnabled(True)
        return self.video_window

    def _push_standby_to_output(self) -> None:
        frame = video_stream.load_image_bgr(self.edit_standby_img.text().strip())
        if frame is None:
            frame = video_stream.make_placeholder_frame("Stream Standby", "Starting soon...")
        if frame is not None:
            h, w = frame.shape[:2]
            win = self._ensure_video_window()
            win.push_frame(frame, w, h)
            if self._preview_visible:
                self._render_streamed_preview(frame)

    def _toggle_standby_picture(self) -> None:
        self._standby_active = not self._standby_active
        if self.video_session is not None:
            self.video_session.set_show_standby(self._standby_active)

        if self._standby_active:
            logger.info("Standby picture enabled on streamed output.")
            self._push_standby_to_output()
        else:
            logger.info("Standby picture disabled; returning to live/idle.")
            if not self._is_video_running():
                # Close standby-only window if camera isn't running
                win = self.video_window
                self.video_window = None
                if win is not None:
                    win._on_close = None
                    win.close()
                self.btn_video_borders.setEnabled(False)
                self.btn_video_fullscreen.setEnabled(False)
                self.lbl_preview_streamed.clear()
                self.lbl_preview_streamed.setText("Output Idle")

        self._update_standby_buttons()

    def _update_standby_buttons(self) -> None:
        text = "Back to Live" if self._standby_active else "Show Picture"
        style_name = "warnBtn" if self._standby_active else ""
        for btn in (self.btn_sum_standby, self.btn_video_standby):
            btn.setText(text)
            btn.setObjectName(style_name)
            btn.style().polish(btn)

    def _on_video_window_closed(self) -> None:
        self._standby_active = False
        self._update_standby_buttons()
        self._stop_video()

    # ==================================================================
    # Master / Summary Coordinated Actions
    # ==================================================================
    def _is_video_running(self) -> bool:
        return self.video_session is not None and self.video_session.is_running

    def _is_video_recording(self) -> bool:
        return self.video_session is not None and self.video_session.is_recording

    def _toggle_stream_both(self) -> None:
        if self.audio_service.is_running or self._is_video_running():
            self._stop_all()
            return

        logger.info("Starting both Audio Bridge and Video Monitor (preview only)...")
        if not self.audio_service.is_running:
            self._run_bg(lambda: self.audio_service.start(auto_skip_invalid=True), "Start Audio Bridge")
        if not self._is_video_running():
            self._start_video(start_recording=False)

    def _toggle_record_both(self) -> None:
        if self.audio_service.recorder.active or self._is_video_recording():
            logger.info("Stopping synchronized Audio + Video recording...")
            if self.audio_service.recorder.active:
                self.audio_service.recorder.stop()
            if self._is_video_recording() and self.video_session is not None:
                self.video_session.stop_recording()
                self._refresh_capture_dirs()
            return

        logger.info("Master Record triggered: starting Audio + Video streams and recording both...")
        fmt = self.combo_rec_fmt.currentText()

        if self._is_video_running() and self.video_session is not None:
            self.video_session.start_recording()
        else:
            self._start_video(start_recording=True)

        def _ensure_audio_and_record() -> None:
            if not self.audio_service.is_running:
                self.audio_service.start(auto_skip_invalid=True)
            if not self.audio_service.recorder.active:
                self.audio_service.recorder.start(override_format=fmt)

        self._run_bg(_ensure_audio_and_record, "Start Audio + Recording")

    def _encode_latest_from_summary(self) -> None:
        self._refresh_capture_dirs()
        if self.combo_capture_dir.count() == 0:
            logger.warning("No raw capture folders found in recordings/ to encode.")
            return
        self.combo_capture_dir.setCurrentIndex(0)
        self.tabs.setCurrentIndex(3)
        self._start_encode()

    # ==================================================================
    # Audio Bridge Actions
    # ==================================================================
    def _refresh_audio_sources(self) -> None:
        self._audio_sources = self.audio_service.list_sources()
        for idx, sw in enumerate(self._slot_widgets):
            combo: QtWidgets.QComboBox = sw["combo"]
            current_target = self.audio_service.input_managers[idx].source_name
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("skip (Disabled / Silence)", "skip")
            combo.addItem("default (System Default Source)", "default")
            for src in self._audio_sources:
                combo.addItem(f"{src['label']}  [{src['name']}]", src["name"])

            matched_idx = combo.findData(current_target)
            if matched_idx < 0 and current_target not in ("skip", "default"):
                combo.addItem(f"[Not Found] {current_target}", current_target)
                matched_idx = combo.count() - 1
            combo.setCurrentIndex(max(0, matched_idx))
            combo.blockSignals(False)

        logger.info("Detected %d PulseAudio/PipeWire input source(s).", len(self._audio_sources))

    def _toggle_audio_bridge(self) -> None:
        self.btn_audio_toggle.setEnabled(False)
        if self.audio_service.is_running:
            self._run_bg(
                lambda: self.audio_service.stop(unload_sink=True),
                "Stop Audio Bridge",
                on_done=lambda _ok, _m: self.btn_audio_toggle.setEnabled(True),
            )
        else:
            self._run_bg(
                lambda: self.audio_service.start(auto_skip_invalid=True),
                "Start Audio Bridge",
                on_done=lambda _ok, _m: self.btn_audio_toggle.setEnabled(True),
            )

    def _restart_single_input(self, slot_idx: int) -> None:
        def _action() -> None:
            ok = self.audio_service.restart_input(slot_idx)
            if not ok:
                raise RuntimeError(
                    f"Slot {slot_idx + 1} failed to reconnect. Check if mic is plugged in or try Hard Reset."
                )

        self._run_bg(_action, f"Restart Slot {slot_idx + 1}")

    def _restart_all_inputs(self) -> None:
        self._run_bg(self.audio_service.restart_all_inputs, "Restart All Inputs")

    def _hard_reset_audio(self) -> None:
        self.btn_hard_reset.setEnabled(False)
        self._run_bg(
            self.audio_service.hard_restart,
            "Hard Reset Audio Engine",
            on_done=lambda _ok, _m: (self.btn_hard_reset.setEnabled(True), self._refresh_audio_sources()),
        )

    def _on_slot_device_selected(self, slot_idx: int) -> None:
        combo: QtWidgets.QComboBox = self._slot_widgets[slot_idx]["combo"]
        dev_name = combo.currentData()
        self._run_bg(
            lambda: self.audio_service.configure_slot(slot_idx, source_name=dev_name, save=True),
            f"Configure Slot {slot_idx + 1}",
        )

    def _on_slot_volume_changed(self, slot_idx: int, slider_val: int, label: QtWidgets.QLabel) -> None:
        label.setText(f"{slider_val}%")
        self.audio_service.configure_slot(slot_idx, volume=slider_val / 100.0, save=False)

    def _on_slot_delay_changed(self, slot_idx: int, delay_ms: int) -> None:
        self._run_bg(
            lambda: self.audio_service.configure_slot(slot_idx, delay_ms=float(delay_ms), save=True),
            f"Set Slot {slot_idx + 1} Delay",
        )

    def _toggle_audio_recording(self) -> None:
        fmt = self.combo_rec_fmt.currentText()
        if self.audio_service.recorder.active:
            self.audio_service.recorder.stop()
            return

        def _ensure_and_rec() -> None:
            if not self.audio_service.is_running:
                self.audio_service.start(auto_skip_invalid=True)
            self.audio_service.recorder.start(override_format=fmt)

        self._run_bg(_ensure_and_rec, "Start Audio Recording")

    def _save_audio_config(self) -> None:
        try:
            self.audio_service.persist_config()
        except Exception as exc:
            logger.error("Failed to save audio config: %s", exc)

    # ==================================================================
    # Video Monitor Actions
    # ==================================================================
    def _refresh_cameras(self) -> None:
        self._cameras = video_stream.get_available_cameras()
        self.combo_camera.clear()
        saved_name = self.video_config.get("camera", "name", fallback="").strip().lower()
        selected_idx = 0
        for i, cam in enumerate(self._cameras):
            label = f"{cam['name']}  (Bus {cam['bus']}, Dev {cam['dev']}, {cam['node']})"
            self.combo_camera.addItem(label, cam)
            if saved_name and saved_name in cam["name"].lower():
                selected_idx = i
        if self._cameras:
            self.combo_camera.setCurrentIndex(selected_idx)
        else:
            self.combo_camera.addItem("No USB V4L2 cameras detected", None)
        logger.info("Detected %d V4L2 USB camera(s).", len(self._cameras))

    def _toggle_video(self) -> None:
        if self._is_video_running():
            self._stop_video()
            return
        self._start_video(start_recording=False)

    def _start_video(self, start_recording: bool = False) -> bool:
        cam = self.combo_camera.currentData()
        if not cam:
            logger.warning("Cannot start video monitor: no V4L2 camera selected.")
            return False

        self.video_config.set("camera", "name", cam["name"])
        self.video_config.set("camera", "bus", str(cam["bus"]))
        self.video_config.set("camera", "device", str(cam["dev"]))
        self.video_config.set("display", "initial_delay_sec", f"{self.spin_video_delay.value():.1f}")
        self.video_config.set("display", "stream_delay_sec", f"{self.spin_stream_delay.value():.1f}")
        try:
            video_stream.save_video_config(self.video_config)
        except Exception as exc:
            logger.warning("Could not save video config: %s", exc)

        # Reuse existing VideoWindow if already open for Standby Picture!
        win = self._ensure_video_window()

        self.video_session = video_stream.VideoCaptureSession(
            target_bus=cam["bus"],
            target_dev=cam["dev"],
            config=self.video_config,
            record=start_recording,
            on_frame=self._on_streamed_frame_from_worker,
            on_live_frame=self._on_live_frame_from_worker,
            on_stats=lambda st: self._video_stats_signal.emit(st),
            on_stopped=lambda: self._video_stopped_signal.emit(),
            disconnect_image_path=self.edit_disconnect_img.text().strip(),
            standby_image_path=self.edit_standby_img.text().strip(),
        )
        self.video_session.set_delay(self.spin_video_delay.value())
        self.video_session.set_stream_delay(self.spin_stream_delay.value())
        self.video_session.set_live_preview_enabled(self._preview_visible)
        self.video_session.set_show_standby(self._standby_active)
        win.session = self.video_session

        try:
            self.video_session.start()
        except Exception as exc:
            logger.error("Failed to start video session: %s", exc)
            self._stop_video()
            return False

        self.btn_video_toggle.setText("Stop Video Monitor")
        self.btn_video_toggle.setObjectName("dangerBtn")
        self.btn_video_toggle.style().polish(self.btn_video_toggle)
        self.btn_video_reconnect.setEnabled(True)
        self.btn_sum_cam_reconn.setEnabled(True)
        return True

    def _toggle_video_recording(self) -> None:
        if self._is_video_running() and self.video_session is not None:
            if self.video_session.is_recording:
                self.video_session.stop_recording()
                self._refresh_capture_dirs()
            else:
                self.video_session.start_recording()
        else:
            self._start_video(start_recording=True)

    def _stop_video(self) -> None:
        session = self.video_session
        self.video_session = None
        if session is not None:
            session.stop()

        if not self._standby_active:
            win = self.video_window
            self.video_window = None
            if win is not None:
                win._on_close = None
                win.close()
            self.btn_video_borders.setEnabled(False)
            self.btn_video_fullscreen.setEnabled(False)
            self.lbl_preview_streamed.clear()
            self.lbl_preview_streamed.setText("Output Idle")
        else:
            if self.video_window is not None:
                self.video_window.session = None
            self._push_standby_to_output()

        self.lbl_preview_live.clear()
        self.lbl_preview_live.setText("Camera Idle")
        self._on_video_stopped()
        self._refresh_capture_dirs()

    def _on_video_stopped(self) -> None:
        self.btn_video_toggle.setText("Start Video Monitor")
        self.btn_video_toggle.setObjectName("primaryBtn")
        self.btn_video_toggle.style().polish(self.btn_video_toggle)
        self.btn_video_reconnect.setEnabled(False)
        self.btn_sum_cam_reconn.setEnabled(False)
        self.lbl_video_stats.setText("Status: Idle")

    def _reconnect_camera(self) -> None:
        if self.video_session is not None:
            self.video_session.request_reconnect()

    def _on_video_delay_changed(self, value: float) -> None:
        if self.video_session is not None:
            self.video_session.set_delay(value)

    @QtCore.pyqtSlot(object)
    def _apply_video_stats(self, st: video_stream.VideoStats) -> None:
        if st.showing_standby:
            state = "Standby Picture"
        elif st.connected:
            state = "Connected"
        else:
            state = "Disconnected (Fallback Pic)"
        rec_info = (
            f" | REC: {st.file_size_mb:.1f} MB ({st.recorded_frames} frames)"
            if st.recording
            else " | Preview only"
        )
        self.lbl_video_stats.setText(
            f"{state} ({st.width}x{st.height}) | Total Delay: {st.effective_delay_sec:.1f}s "
            f"(vid {st.target_delay_sec:.1f}s + stream {st.stream_delay_sec:.1f}s | real {st.actual_delay_sec:.2f}s){rec_info}"
        )

    # ==================================================================
    # Encoder Actions
    # ==================================================================
    def _refresh_capture_dirs(self) -> None:
        base_dir = self.video_config.get("recording", "output_base_dir", fallback="recordings")
        dirs = encode.list_capture_directories(base_dir)
        current_text = self.combo_capture_dir.currentText()
        self.combo_capture_dir.clear()
        for d in dirs:
            self.combo_capture_dir.addItem(str(d))
        if current_text and self.combo_capture_dir.findText(current_text) >= 0:
            self.combo_capture_dir.setCurrentText(current_text)

        if dirs:
            self.lbl_sum_latest_cap.setText(f"Latest capture: {dirs[0].name}")
            self.btn_sum_encode_latest.setEnabled(True)
        else:
            self.lbl_sum_latest_cap.setText("Latest capture: None")
            self.btn_sum_encode_latest.setEnabled(False)

    def _browse_capture_dir(self) -> None:
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Select Raw Capture Folder", "recordings")
        if folder:
            self.combo_capture_dir.setCurrentText(folder)

    def _start_encode(self) -> None:
        target = self.combo_capture_dir.currentText().strip()
        if not target:
            logger.warning("Select a capture folder before encoding.")
            return

        overrides = {
            "mode": self.combo_enc_mode.currentText(),
            "target_fps": self.spin_enc_fps.value(),
            "crf": self.spin_enc_crf.value(),
            "preset": self.combo_enc_preset.currentText(),
        }

        self.btn_encode_start.setEnabled(False)
        self.btn_encode_cancel.setEnabled(True)
        self.prog_encode.setValue(0)
        self.lbl_encode_status.setText("Starting...")

        self.encode_worker = _EncodeWorker(target, overrides)
        self.encode_worker.progress_changed.connect(self._on_encode_progress)
        self.encode_worker.finished_ok.connect(self._on_encode_finished)
        self.encode_worker.failed.connect(self._on_encode_failed)
        self.encode_worker.start()

    def _cancel_encode(self) -> None:
        if self.encode_worker is not None:
            self.encode_worker.cancel()
            self.lbl_encode_status.setText("Cancelling...")

    def _on_encode_progress(self, pct: int, msg: str) -> None:
        self.prog_encode.setValue(pct)
        self.lbl_encode_status.setText(msg)

    def _on_encode_finished(self, out_path: str) -> None:
        self.btn_encode_start.setEnabled(True)
        self.btn_encode_cancel.setEnabled(False)
        self.prog_encode.setValue(100)
        self.lbl_encode_status.setText(f"Saved: {out_path}")
        self.encode_worker = None

    def _on_encode_failed(self, err: str) -> None:
        self.btn_encode_start.setEnabled(True)
        self.btn_encode_cancel.setEnabled(False)
        self.lbl_encode_status.setText(f"Stopped: {err}")
        self.encode_worker = None

    # ==================================================================
    # Periodic Status Polling (Meters, Pills & Summary Cards)
    # ==================================================================
    @staticmethod
    def _rms_to_vu(rms: float) -> int:
        if rms > 1e-6:
            db = 20.0 * math.log10(min(1.0, rms))
            return int(max(0.0, min(100.0, (db + 60.0) * (100.0 / 60.0))))
        return 0

    def _poll_status(self) -> None:
        st = self.audio_service.get_status()
        audio_running = st["running"]
        audio_rec = st["recording"]
        video_running = self._is_video_running()
        video_rec = self._is_video_recording()
        any_rec = audio_rec or video_rec
        stream_d = self.spin_stream_delay.value()
        vid_d = self.spin_video_delay.value()

        # Stream delay info readout
        self.lbl_stream_delay_info.setText(
            f"Effective: Audio +{stream_d:.1f}s (+slot) | Video {vid_d + stream_d:.1f}s ({vid_d:.1f}s + {stream_d:.1f}s)"
        )

        # Audio toggle buttons & pill
        if audio_running:
            if self.btn_audio_toggle.text() != "Stop Audio Bridge":
                self.btn_audio_toggle.setText("Stop Audio Bridge")
                self.btn_audio_toggle.setObjectName("dangerBtn")
                self.btn_audio_toggle.style().polish(self.btn_audio_toggle)
            self.btn_sum_audio_toggle.setText("Stop")
            self.lbl_sum_audio_state.setText(f"Live ({st['sink_name']})")
            self.lbl_sum_audio_state.setStyleSheet("color: #4ade80; font-weight: 600;")
            self.pill_audio.setText("Audio: Live")
            self.pill_audio.setStyleSheet(
                "background-color: #143322; border: 1px solid #22c55e; border-radius: 10px; padding: 3px 10px; color: #86efac;"
            )
        else:
            if self.btn_audio_toggle.text() != "Start Audio Bridge":
                self.btn_audio_toggle.setText("Start Audio Bridge")
                self.btn_audio_toggle.setObjectName("primaryBtn")
                self.btn_audio_toggle.style().polish(self.btn_audio_toggle)
            self.btn_sum_audio_toggle.setText("Start")
            self.lbl_sum_audio_state.setText("Idle")
            self.lbl_sum_audio_state.setStyleSheet("color: #9ba3b0; font-weight: 600;")
            self.pill_audio.setText("Audio: Idle")
            self.pill_audio.setStyleSheet("")

        # Audio recording button & summary label
        if audio_rec:
            rec_name = Path(st["recording_path"]).name if st["recording_path"] else ""
            self.btn_audio_rec.setText("Stop Audio Recording")
            self.lbl_audio_rec_path.setText(rec_name)
            self.lbl_sum_audio_rec.setText(f"Recording ({st['recording_format'].upper()}): {rec_name}")
            self.lbl_sum_audio_rec.setStyleSheet("color: #fca5a5; font-size: 12px;")
        else:
            self.btn_audio_rec.setText("Start Audio Recording")
            self.lbl_sum_audio_rec.setText("Recording: Off")
            self.lbl_sum_audio_rec.setStyleSheet("color: #8f96a3; font-size: 12px;")

        # Per-slot status & VU meters
        sum_slot_labels = (self.lbl_sum_slot1, self.lbl_sum_slot2)
        sum_slot_vus = (self.vu_sum_slot1, self.vu_sum_slot2)
        for idx, slot in enumerate(st["slots"]):
            sw = self._slot_widgets[idx]
            if slot["active"]:
                sw["status"].setText("Active")
                sw["status"].setStyleSheet("color: #4ade80; font-size: 12px;")
                state_str = "Active"
            elif slot["last_error"]:
                sw["status"].setText("Error")
                sw["status"].setStyleSheet("color: #f87171; font-size: 12px;")
                sw["status"].setToolTip(slot["last_error"])
                state_str = "Error"
            else:
                sw["status"].setText("Standby")
                sw["status"].setStyleSheet("color: #8f96a3; font-size: 12px;")
                state_str = "Standby"

            level = self._rms_to_vu(float(slot["rms"]))
            sw["vu"].setValue(level)

            short_label = slot["source_label"] or slot["source_name"]
            if len(short_label) > 36:
                short_label = short_label[:33] + "..."
            prefix = "Slot 1 (Mic)" if idx == 0 else "Slot 2"
            sum_slot_labels[idx].setText(f"{prefix}: {short_label} [{state_str}]")
            sum_slot_vus[idx].setValue(level)

        # Video pill & Summary Video Card
        if video_running and self.video_session is not None:
            vst = self.video_session.stats
            self.btn_sum_video_toggle.setText("Stop")
            self.btn_video_rec.setText("Stop Video Recording" if video_rec else "Start Video Recording")
            if self._standby_active:
                self.pill_video.setText("Video: Picture")
                self.pill_video.setStyleSheet(
                    "background-color: #3a2a10; border: 1px solid #f59e0b; border-radius: 10px; padding: 3px 10px; color: #fcd34d;"
                )
                self.lbl_sum_video_state.setText("Standby Picture")
                self.lbl_sum_video_state.setStyleSheet("color: #fcd34d; font-weight: 600;")
            elif vst.connected:
                self.pill_video.setText("Video: Live")
                self.pill_video.setStyleSheet(
                    "background-color: #143322; border: 1px solid #22c55e; border-radius: 10px; padding: 3px 10px; color: #86efac;"
                )
                self.lbl_sum_video_state.setText(f"Live ({vst.width}x{vst.height})")
                self.lbl_sum_video_state.setStyleSheet("color: #4ade80; font-weight: 600;")
            else:
                self.pill_video.setText("Video: Disconn")
                self.pill_video.setStyleSheet(
                    "background-color: #3a2a10; border: 1px solid #f59e0b; border-radius: 10px; padding: 3px 10px; color: #fcd34d;"
                )
                self.lbl_sum_video_state.setText("Disconnected (Fallback)")
                self.lbl_sum_video_state.setStyleSheet("color: #fcd34d; font-weight: 600;")

            cam_name = vst.camera_name or (self.combo_camera.currentText().split("  (")[0] if self.combo_camera.count() else "-")
            self.lbl_sum_cam_info.setText(f"Camera: {cam_name}")
            self.lbl_sum_delay.setText(
                f"Total: {vst.effective_delay_sec:.1f}s (vid {vst.target_delay_sec:.1f}s + str {vst.stream_delay_sec:.1f}s)"
            )
            if video_rec:
                self.lbl_sum_video_rec.setText(f"Recording: {vst.file_size_mb:.1f} MB ({vst.recorded_frames} frames)")
                self.lbl_sum_video_rec.setStyleSheet("color: #fca5a5; font-size: 12px;")
            else:
                self.lbl_sum_video_rec.setText("Recording: Off (Preview Only)")
                self.lbl_sum_video_rec.setStyleSheet("color: #8f96a3; font-size: 12px;")
        else:
            self.btn_sum_video_toggle.setText("Start")
            self.btn_video_rec.setText("Start Video Recording")
            if self._standby_active:
                self.pill_video.setText("Video: Picture")
                self.pill_video.setStyleSheet(
                    "background-color: #3a2a10; border: 1px solid #f59e0b; border-radius: 10px; padding: 3px 10px; color: #fcd34d;"
                )
                self.lbl_sum_video_state.setText("Standby Picture")
                self.lbl_sum_video_state.setStyleSheet("color: #fcd34d; font-weight: 600;")
            else:
                self.pill_video.setText("Video: Idle")
                self.pill_video.setStyleSheet("")
                self.lbl_sum_video_state.setText("Idle")
                self.lbl_sum_video_state.setStyleSheet("color: #9ba3b0; font-weight: 600;")
            cam_text = self.combo_camera.currentText().split("  (")[0] if self.combo_camera.count() else "None"
            self.lbl_sum_cam_info.setText(f"Camera: {cam_text}")
            self.lbl_sum_delay.setText(f"Total: {vid_d + stream_d:.1f}s (vid {vid_d:.1f}s + str {stream_d:.1f}s)")
            self.lbl_sum_video_rec.setText("Recording: Off (Preview Only)")
            self.lbl_sum_video_rec.setStyleSheet("color: #8f96a3; font-size: 12px;")

        # Master Summary buttons & Global Rec Pill
        if audio_running or video_running:
            self.btn_sum_stream_both.setText("Stop Audio + Video")
        else:
            self.btn_sum_stream_both.setText("Start Audio + Video")

        if any_rec:
            rec_parts = []
            if audio_rec:
                rec_parts.append("A")
            if video_rec:
                rec_parts.append("V")
            self.pill_rec.setText(f"Rec: {'+'.join(rec_parts)}")
            self.pill_rec.setStyleSheet(
                "background-color: #3b1414; border: 1px solid #ef4444; border-radius: 10px; padding: 3px 10px; color: #fca5a5;"
            )
            self.btn_sum_record_both.setText("Stop Recording (A + V)")
        else:
            self.pill_rec.setText("Rec: Off")
            self.pill_rec.setStyleSheet("")
            self.btn_sum_record_both.setText("Record Audio + Video")

    # ==================================================================
    # Live Logs Panel
    # ==================================================================
    def _on_log_from_any_thread(self, entry: LogEntry) -> None:
        self._log_bridge.log_received.emit(entry)

    def _entry_matches_filter(self, entry: LogEntry) -> bool:
        lvl_filter = self.combo_log_level.currentText()
        min_lvl = {
            "ALL": logging.DEBUG,
            "INFO+": logging.INFO,
            "WARN+": logging.WARNING,
            "ERROR": logging.ERROR,
        }.get(lvl_filter, logging.INFO)
        if entry.levelno < min_lvl:
            return False

        src_filter = self.combo_log_source.currentText()
        if src_filter != "All Sources" and f".{src_filter}" not in entry.logger_name:
            return False
        return True

    def _format_entry_html(self, entry: LogEntry) -> str:
        color = "#9ba3b0"
        if entry.levelno >= logging.ERROR:
            color = "#f87171"
        elif entry.levelno >= logging.WARNING:
            color = "#fbbf24"
        elif entry.levelno >= logging.INFO:
            color = "#e2e8f0"
        escaped = (
            entry.format_line()
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br>")
        )
        return f'<span style="color:{color};">{escaped}</span>'

    @QtCore.pyqtSlot(object)
    def _append_log_entry(self, entry: LogEntry) -> None:
        self._log_entries.append(entry)
        if len(self._log_entries) > 2000:
            self._log_entries = self._log_entries[-2000:]
        if self._entry_matches_filter(entry):
            self.log_view.appendHtml(self._format_entry_html(entry))
            sb = self.log_view.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _rebuild_log_view(self) -> None:
        self.log_view.clear()
        for entry in self._log_entries:
            if self._entry_matches_filter(entry):
                self.log_view.appendHtml(self._format_entry_html(entry))
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _clear_logs(self) -> None:
        self._log_entries.clear()
        get_log_bus().clear_history()
        self.log_view.clear()

    def _export_logs(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export Logs", "avstream.log", "Log Files (*.log *.txt)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                for entry in self._log_entries:
                    f.write(entry.format_line() + "\n")
            logger.info("Exported %d log lines to '%s'", len(self._log_entries), path)
        except OSError as exc:
            logger.error("Failed to export logs: %s", exc)

    # ==================================================================
    # Global Stop & Clean Shutdown
    # ==================================================================
    def _stop_all(self) -> None:
        logger.info("Stopping all active subsystems...")
        self._standby_active = False
        self._update_standby_buttons()
        if self.encode_worker is not None:
            self.encode_worker.cancel()
        self._stop_video()
        if self.audio_service.is_running:
            self._run_bg(lambda: self.audio_service.stop(unload_sink=True), "Stop Audio Bridge")

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self._ui_timer.stop()
        get_log_bus().unsubscribe(self._on_log_from_any_thread)
        self._standby_active = False
        if self.encode_worker is not None:
            self.encode_worker.cancel()
            self.encode_worker.wait(2000)
        self._stop_video()
        self.audio_service.stop(unload_sink=True)
        super().closeEvent(event)
