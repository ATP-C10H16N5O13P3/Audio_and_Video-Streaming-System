"""Minimalistic PyQt5 Control Panel for Audio Bridge, Video Monitor, Encoder, and Live Logs."""

from __future__ import annotations

import logging
import math
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from PyQt5 import QtCore, QtGui, QtWidgets

import audio_stream
import encode
import video_stream
from core.logging_setup import LogEntry, get_log_bus, get_logger
from gui.styles import DARK_STYLESHEET

logger = get_logger("gui")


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

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("AV Stream Control")
        self.resize(800, 680)
        self.setMinimumSize(680, 560)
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

        # Log bus bridge
        self._log_bridge = _LogSignalBridge()
        self._log_bridge.log_received.connect(self._append_log_entry)
        self._log_entries: List[LogEntry] = []

        self._video_stats_signal.connect(self._apply_video_stats)
        self._video_stopped_signal.connect(self._on_video_stopped)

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

        # --- Main Splitter: Controls (top) + Live Logs (bottom) ---
        splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        root.addWidget(splitter, 1)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(self._build_audio_tab(), "Audio Bridge")
        self.tabs.addTab(self._build_video_tab(), "Video Monitor")
        self.tabs.addTab(self._build_encode_tab(), "Encode MP4")
        splitter.addWidget(self.tabs)

        splitter.addWidget(self._build_logs_panel())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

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
        layout.setSpacing(10)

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

        # Actions row
        act_row = QtWidgets.QHBoxLayout()
        self.btn_video_toggle = QtWidgets.QPushButton("Start Video Monitor")
        self.btn_video_toggle.setObjectName("primaryBtn")
        self.btn_video_toggle.clicked.connect(self._toggle_video)
        act_row.addWidget(self.btn_video_toggle)

        self.btn_video_reconnect = QtWidgets.QPushButton("Reconnect Camera")
        self.btn_video_reconnect.setEnabled(False)
        self.btn_video_reconnect.clicked.connect(self._reconnect_camera)
        act_row.addWidget(self.btn_video_reconnect)

        self.chk_video_record = QtWidgets.QCheckBox("Record Raw MJPEG")
        self.chk_video_record.setChecked(True)
        act_row.addWidget(self.chk_video_record)
        act_row.addStretch()
        layout.addLayout(act_row)

        # Delay & Window Controls
        ctrl_box = QtWidgets.QGroupBox("Monitor Controls")
        cg = QtWidgets.QHBoxLayout(ctrl_box)

        cg.addWidget(QtWidgets.QLabel("Delay:"))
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

            # Select matching configured value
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
                raise RuntimeError(f"Slot {slot_idx + 1} failed to reconnect. Check if mic is plugged in or try Hard Reset.")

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
        try:
            self.audio_service.toggle_recording(fmt=fmt)
        except Exception as exc:
            logger.error("Audio recording toggle error: %s", exc)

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
        if self.video_session is not None and self.video_session.is_running:
            self._stop_video()
            return

        cam = self.combo_camera.currentData()
        if not cam:
            logger.warning("Cannot start video monitor: no V4L2 camera selected.")
            return

        # Save chosen camera to config
        self.video_config.set("camera", "name", cam["name"])
        self.video_config.set("camera", "bus", str(cam["bus"]))
        self.video_config.set("camera", "device", str(cam["dev"]))
        self.video_config.set("display", "initial_delay_sec", f"{self.spin_video_delay.value():.1f}")
        try:
            video_stream.save_video_config(self.video_config)
        except Exception as exc:
            logger.warning("Could not save video config: %s", exc)

        self.video_window = video_stream.create_video_window(
            self.video_config,
            session=None,
            on_close=self._stop_video,
        )
        self.video_session = video_stream.VideoCaptureSession(
            target_bus=cam["bus"],
            target_dev=cam["dev"],
            config=self.video_config,
            record=self.chk_video_record.isChecked(),
            on_frame=self.video_window.push_frame,
            on_stats=lambda st: self._video_stats_signal.emit(st),
            on_stopped=lambda: self._video_stopped_signal.emit(),
        )
        self.video_session.set_delay(self.spin_video_delay.value())
        self.video_window.session = self.video_session

        self.video_window.show()
        if self.video_config.getboolean("display", "start_fullscreen", fallback=False):
            self.video_window.showFullScreen()

        try:
            self.video_session.start()
        except Exception as exc:
            logger.error("Failed to start video session: %s", exc)
            self._stop_video()
            return

        self.btn_video_toggle.setText("Stop Video Monitor")
        self.btn_video_toggle.setObjectName("dangerBtn")
        self.btn_video_toggle.style().polish(self.btn_video_toggle)
        self.btn_video_reconnect.setEnabled(True)
        self.btn_video_borders.setEnabled(True)
        self.btn_video_fullscreen.setEnabled(True)
        self.chk_video_record.setEnabled(False)

    def _stop_video(self) -> None:
        session = self.video_session
        self.video_session = None
        if session is not None:
            session.stop()
        win = self.video_window
        self.video_window = None
        if win is not None:
            win._on_close = None
            win.close()
        self._on_video_stopped()
        self._refresh_capture_dirs()

    def _on_video_stopped(self) -> None:
        self.btn_video_toggle.setText("Start Video Monitor")
        self.btn_video_toggle.setObjectName("primaryBtn")
        self.btn_video_toggle.style().polish(self.btn_video_toggle)
        self.btn_video_reconnect.setEnabled(False)
        self.btn_video_borders.setEnabled(False)
        self.btn_video_fullscreen.setEnabled(False)
        self.chk_video_record.setEnabled(True)
        self.lbl_video_stats.setText("Status: Idle")

    def _reconnect_camera(self) -> None:
        if self.video_session is not None:
            self.video_session.request_reconnect()

    def _on_video_delay_changed(self, value: float) -> None:
        if self.video_session is not None:
            self.video_session.set_delay(value)

    @QtCore.pyqtSlot(object)
    def _apply_video_stats(self, st: video_stream.VideoStats) -> None:
        state = "Connected" if st.connected else "Reconnecting..."
        rec_info = f" | Size: {st.file_size_mb:.1f} MB" if st.recording else " | Preview only"
        self.lbl_video_stats.setText(
            f"{state} ({st.width}x{st.height}) | Tgt: {st.target_delay_sec:.1f}s | "
            f"Real: {st.actual_delay_sec:.2f}s | Frames: {st.frames_captured}{rec_info}"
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
    # Periodic Status Polling (Meters & Pills)
    # ==================================================================
    def _poll_status(self) -> None:
        st = self.audio_service.get_status()
        running = st["running"]

        # Audio toggle button & pill
        if running:
            if self.btn_audio_toggle.text() != "Stop Audio Bridge":
                self.btn_audio_toggle.setText("Stop Audio Bridge")
                self.btn_audio_toggle.setObjectName("dangerBtn")
                self.btn_audio_toggle.style().polish(self.btn_audio_toggle)
            self.pill_audio.setText("Audio: Live")
            self.pill_audio.setStyleSheet(
                "background-color: #143322; border: 1px solid #22c55e; border-radius: 10px; padding: 3px 10px; color: #86efac;"
            )
        else:
            if self.btn_audio_toggle.text() != "Start Audio Bridge":
                self.btn_audio_toggle.setText("Start Audio Bridge")
                self.btn_audio_toggle.setObjectName("primaryBtn")
                self.btn_audio_toggle.style().polish(self.btn_audio_toggle)
            self.pill_audio.setText("Audio: Idle")
            self.pill_audio.setStyleSheet("")

        # Recording button & pill
        if st["recording"]:
            self.btn_audio_rec.setText("Stop Audio Recording")
            self.lbl_audio_rec_path.setText(Path(st["recording_path"]).name if st["recording_path"] else "")
            self.pill_rec.setText("Rec: ON")
            self.pill_rec.setStyleSheet(
                "background-color: #3b1414; border: 1px solid #ef4444; border-radius: 10px; padding: 3px 10px; color: #fca5a5;"
            )
        else:
            self.btn_audio_rec.setText("Start Audio Recording")
            self.pill_rec.setText("Rec: Off")
            self.pill_rec.setStyleSheet("")

        # Per-slot status & VU meters
        for idx, slot in enumerate(st["slots"]):
            sw = self._slot_widgets[idx]
            if slot["active"]:
                sw["status"].setText("Active")
                sw["status"].setStyleSheet("color: #4ade80; font-size: 12px;")
            elif slot["last_error"]:
                sw["status"].setText("Error")
                sw["status"].setStyleSheet("color: #f87171; font-size: 12px;")
                sw["status"].setToolTip(slot["last_error"])
            else:
                sw["status"].setText("Standby")
                sw["status"].setStyleSheet("color: #8f96a3; font-size: 12px;")

            # Convert linear RMS to perceptual 0-100 scale
            rms = float(slot["rms"])
            if rms > 1e-6:
                db = 20.0 * math.log10(min(1.0, rms))
                level = int(max(0.0, min(100.0, (db + 60.0) * (100.0 / 60.0))))
            else:
                level = 0
            sw["vu"].setValue(level)

        # Video pill
        if self.video_session is not None and self.video_session.is_running:
            if self.video_session.stats.connected:
                self.pill_video.setText("Video: Live")
                self.pill_video.setStyleSheet(
                    "background-color: #143322; border: 1px solid #22c55e; border-radius: 10px; padding: 3px 10px; color: #86efac;"
                )
            else:
                self.pill_video.setText("Video: Waiting")
                self.pill_video.setStyleSheet(
                    "background-color: #3a2a10; border: 1px solid #f59e0b; border-radius: 10px; padding: 3px 10px; color: #fcd34d;"
                )
        else:
            self.pill_video.setText("Video: Idle")
            self.pill_video.setStyleSheet("")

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
        if self.encode_worker is not None:
            self.encode_worker.cancel()
        self._stop_video()
        if self.audio_service.is_running:
            self._run_bg(lambda: self.audio_service.stop(unload_sink=True), "Stop Audio Bridge")

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self._ui_timer.stop()
        get_log_bus().unsubscribe(self._on_log_from_any_thread)
        if self.encode_worker is not None:
            self.encode_worker.cancel()
            self.encode_worker.wait(2000)
        self._stop_video()
        self.audio_service.stop(unload_sink=True)
        super().closeEvent(event)
