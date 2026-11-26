"""Minimalistic dark stylesheet for the AV Stream Control GUI."""

DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #141619;
    color: #e6e8eb;
    font-family: "Inter", "Segoe UI", "Ubuntu", sans-serif;
    font-size: 13px;
}

QTabWidget::pane {
    border: 1px solid #262a31;
    border-radius: 6px;
    background-color: #181b20;
    padding: 8px;
}

QTabBar::tab {
    background-color: #141619;
    color: #8f96a3;
    border: 1px solid transparent;
    border-bottom: none;
    padding: 7px 16px;
    margin-right: 4px;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
    font-weight: 500;
}

QTabBar::tab:selected {
    background-color: #181b20;
    color: #ffffff;
    border-color: #262a31;
}

QTabBar::tab:hover:!selected {
    color: #cfd4dc;
}

QGroupBox {
    border: 1px solid #262a31;
    border-radius: 6px;
    margin-top: 10px;
    padding: 10px 10px 8px 10px;
    font-weight: 600;
    color: #cfd4dc;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    color: #9ba3b0;
    font-size: 12px;
}

QPushButton {
    background-color: #232730;
    color: #e6e8eb;
    border: 1px solid #323844;
    border-radius: 5px;
    padding: 6px 12px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #2c313d;
    border-color: #454d5e;
}

QPushButton:pressed {
    background-color: #1d2028;
}

QPushButton:disabled {
    background-color: #1b1e24;
    color: #5a616e;
    border-color: #252930;
}

QPushButton#primaryBtn {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
}

QPushButton#primaryBtn:hover {
    background-color: #1d4ed8;
}

QPushButton#dangerBtn {
    background-color: #991b1b;
    border-color: #dc2626;
    color: #ffffff;
}

QPushButton#dangerBtn:hover {
    background-color: #b91c1c;
}

QPushButton#warnBtn {
    background-color: #78350f;
    border-color: #d97706;
    color: #fef3c7;
}

QPushButton#warnBtn:hover {
    background-color: #92400e;
}

QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit {
    background-color: #111317;
    color: #e6e8eb;
    border: 1px solid #2c313c;
    border-radius: 4px;
    padding: 4px 8px;
}

QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {
    border-color: #464e60;
}

QComboBox::drop-down {
    border: none;
    width: 20px;
}

QSlider::groove:horizontal {
    height: 4px;
    background: #2c313c;
    border-radius: 2px;
}

QSlider::handle:horizontal {
    background: #3b82f6;
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
}

QProgressBar {
    background-color: #111317;
    border: 1px solid #262a31;
    border-radius: 3px;
    text-align: center;
    color: #cfd4dc;
    font-size: 11px;
}

QProgressBar::chunk {
    background-color: #22c55e;
    border-radius: 2px;
}

QProgressBar#vuMeter {
    max-height: 8px;
    border: none;
    background-color: #1f232b;
}

QProgressBar#vuMeter::chunk {
    background-color: #22c55e;
}

QPlainTextEdit#logView {
    background-color: #0e1013;
    color: #cfd4dc;
    border: 1px solid #262a31;
    border-radius: 5px;
    font-family: "JetBrains Mono", "Fira Code", "DejaVu Sans Mono", monospace;
    font-size: 12px;
    padding: 6px;
}

QLabel#statusPill {
    background-color: #1e222a;
    border: 1px solid #2c313c;
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 12px;
    color: #9ba3b0;
}

QLabel#mutedLabel {
    color: #8f96a3;
    font-size: 12px;
}

QSplitter::handle {
    background-color: #262a31;
    height: 3px;
}
"""
