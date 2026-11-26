"""Atomic INI configuration loading, defaulting, and persistence helpers."""

from __future__ import annotations

import configparser
import os
import tempfile
from pathlib import Path
from typing import Dict, Mapping

from core.logging_setup import get_logger

logger = get_logger("config")


def load_or_create_ini(
    path: Path | str,
    defaults: Mapping[str, Mapping[str, str]],
) -> configparser.ConfigParser:
    """Load an INI file, creating it with defaults if missing, and backfill missing keys."""
    cfg_path = Path(path)
    parser = configparser.ConfigParser()

    if not cfg_path.is_file():
        parser.read_dict({s: dict(v) for s, v in defaults.items()})
        atomic_save_ini(cfg_path, parser)
        logger.info("Initialized default configuration at '%s'", cfg_path)
        return parser

    parser.read(cfg_path, encoding="utf-8")

    # Backfill missing sections/keys in memory without overwriting user values
    changed = False
    for section, values in defaults.items():
        if not parser.has_section(section):
            parser.add_section(section)
            changed = True
        for key, default_val in values.items():
            if not parser.has_option(section, key):
                parser.set(section, key, str(default_val))
                changed = True

    if changed:
        logger.debug("Backfilled missing default keys in memory for '%s'", cfg_path)
    return parser


def atomic_save_ini(path: Path | str, parser: configparser.ConfigParser) -> None:
    """Atomically write an INI file via temp-file + os.replace to prevent corruption."""
    cfg_path = Path(path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{cfg_path.name}.",
        suffix=".tmp",
        dir=str(cfg_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            parser.write(tmp_file)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, cfg_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def parse_csv_list(raw: str, count: int, default: str) -> list[str]:
    """Parse a comma-separated config value and pad to at least `count` items."""
    items = [item.strip() for item in raw.split(",") if item.strip() != ""]
    while len(items) < count:
        items.append(default)
    return items[:count]


def parse_csv_floats(raw: str, count: int, default: float) -> list[float]:
    """Parse a comma-separated list of floats safely with fallback per element."""
    raw_items = [item.strip() for item in raw.split(",")]
    result: list[float] = []
    for item in raw_items[:count]:
        try:
            result.append(float(item))
        except ValueError:
            result.append(default)
    while len(result) < count:
        result.append(default)
    return result
