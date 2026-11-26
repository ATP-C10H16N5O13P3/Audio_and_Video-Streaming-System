#!/usr/bin/env python3
"""Entry point for the minimalistic AV Stream Control PyQt5 GUI."""

from __future__ import annotations

import logging
import os
import signal
import sys

from core.logging_setup import configure_logging
import video_stream


def main() -> int:
    # Apply Qt/Wayland logging rules before importing PyQt5
    vcfg = video_stream.load_or_create_config()
    os.environ.setdefault(
        "QT_LOGGING_RULES",
        vcfg.get("display", "qt_logging_rules", fallback="qt.qpa.wayland*=false;*.debug=false"),
    )

    configure_logging(level=logging.DEBUG, enable_console=True)

    try:
        from PyQt5 import QtCore, QtWidgets
    except ImportError:
        print("[!] Error: PyQt5 is required to run the GUI. Install with: pip install PyQt5", file=sys.stderr)
        return 1

    from gui.main_window import MainWindow

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("AV Stream Control")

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
