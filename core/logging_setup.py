"""Centralized logging configuration with thread-safe callback/GUI dispatch."""

from __future__ import annotations

import collections
import logging
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Deque, List, Optional


@dataclass(frozen=True)
class LogEntry:
    timestamp: str
    level: str
    levelno: int
    logger_name: str
    message: str

    def format_line(self) -> str:
        return f"[{self.timestamp}] [{self.level:<7}] [{self.logger_name}] {self.message}"


class CallbackLogHandler(logging.Handler):
    """Thread-safe logging handler that stores recent logs and notifies subscribers."""

    def __init__(self, max_entries: int = 2000) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._history: Deque[LogEntry] = collections.deque(maxlen=max_entries)
        self._subscribers: List[Callable[[LogEntry], None]] = []

    def subscribe(self, callback: Callable[[LogEntry], None], replay: bool = True) -> None:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)
            snapshot = list(self._history) if replay else []
        for entry in snapshot:
            try:
                callback(entry)
            except Exception:
                pass

    def unsubscribe(self, callback: Callable[[LogEntry], None]) -> None:
        with self._lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

    def get_history(self) -> List[LogEntry]:
        with self._lock:
            return list(self._history)

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                formatter = self.formatter or logging.Formatter()
                exc_text = formatter.formatException(record.exc_info)
                msg = f"{msg}\n{exc_text}"
            entry = LogEntry(
                timestamp=datetime.fromtimestamp(record.created).strftime("%H:%M:%S.%f")[:-3],
                level=record.levelname,
                levelno=record.levelno,
                logger_name=record.name,
                message=msg,
            )
            with self._lock:
                self._history.append(entry)
                subscribers = list(self._subscribers)
            for cb in subscribers:
                try:
                    cb(entry)
                except Exception:
                    pass
        except Exception:
            self.handleError(record)


_LOG_BUS = CallbackLogHandler()
_CONFIGURED = False
_CONFIG_LOCK = threading.Lock()


def get_log_bus() -> CallbackLogHandler:
    """Return the global in-memory log bus for GUI or programmatic subscribers."""
    return _LOG_BUS


def configure_logging(
    level: int = logging.INFO,
    enable_console: bool = True,
    log_file: Optional[str] = None,
) -> logging.Logger:
    """Configure root 'avstream' logger once and return it."""
    global _CONFIGURED
    logger = logging.getLogger("avstream")
    with _CONFIG_LOCK:
        logger.setLevel(level)
        if not _CONFIGURED:
            formatter = logging.Formatter(
                fmt="[%(asctime)s] [%(levelname)-7s] [%(name)s] %(message)s",
                datefmt="%H:%M:%S",
            )
            _LOG_BUS.setFormatter(formatter)
            logger.addHandler(_LOG_BUS)

            if enable_console:
                console = logging.StreamHandler(sys.stdout)
                console.setFormatter(formatter)
                logger.addHandler(console)

            if log_file:
                file_handler = logging.FileHandler(log_file, encoding="utf-8")
                file_handler.setFormatter(formatter)
                logger.addHandler(file_handler)

            logger.propagate = False
            _CONFIGURED = True
    return logger


def get_logger(component: str) -> logging.Logger:
    """Get a namespaced child logger under 'avstream'."""
    configure_logging()
    return logging.getLogger(f"avstream.{component}")
