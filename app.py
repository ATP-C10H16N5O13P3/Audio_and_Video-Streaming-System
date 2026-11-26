#!/usr/bin/env python3
"""Entry point for the minimalistic AV Stream Control PyQt5 GUI."""

from __future__ import annotations

import logging
import os
import signal
import sys

from core.config_manager import load_or_create_ini
from core.logging_setup import configure_logging


def _prepare_qt_environment() -> None:
    """Configure Qt/Wayland env and import PyQt5 BEFORE OpenCV (cv2) to avoid Qt plugin conflicts."""
    vcfg = load_or_create_ini("config/video.config", {"display": {"qt_logging_rules": "qt.qpa.wayland*=false;*.debug=false"}})
    os.environ.setdefault(
        "QT_LOGGING_RULES",
        vcfg.get("display", "qt_logging_rules", fallback="qt.qpa.wayland*=false;*.debug=false"),
    )
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "wayland"


def main() -> int:
    _prepare_qt_environment()
    configure_logging(level=logging.DEBUG, enable_console=True)

    # Import PyQt5 BEFORE any module that imports cv2
    try:
        from PyQt5 import QtCore, QtWidgets
    except ImportError:
        print("[!] Error: PyQt5 is required to run the GUI. Install with: pip install PyQt5", file=sys.stderr)
        return 1

    pyqt_plugins = QtCore.QLibraryInfo.location(QtCore.QLibraryInfo.PluginsPath)
    if pyqt_plugins and os.path.isdir(pyqt_plugins):
        os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = pyqt_plugins

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("AV Stream Control")

    # Now safe to import MainWindow (which imports video_stream -> cv2)
    from gui.main_window import MainWindow

    window = MainWindow()
    window.show()

    # Ensure Ctrl+C in terminal exits cleanly
    signal.signal(signal.SIGINT, lambda *_: window.close())
    sig_timer = QtCore.QTimer()
    sig_timer.timeout.connect(lambda: None)
    sig_timer.start(200)

    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
