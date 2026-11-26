#!/usr/bin/env python3
"""
Production-Ready Hardware Timestamp-Synchronized Video Encoder.
- Reads config/video.config using shared config loader.
- Supports both CFR (recommended for Premiere/Resolve/FCP) and VFR modes.
- Parses raw MJPEG buffers chunk-by-chunk (zero intermediate JPEG disk overhead).
- Uses mkvmerge timecode v2 integration for sub-millisecond physical time locking.
- Guaranteed temp-file cleanup, subprocess exit checks, progress callbacks, and cancellation.
"""

from __future__ import annotations

import argparse
import configparser
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from core.config_manager import load_or_create_ini
from core.logging_setup import configure_logging, get_logger

logger = get_logger("encode")

CONFIG_PATH = Path("config/video.config")
SOI_MARKER = b"\xff\xd8"
EOI_MARKER = b"\xff\xd9"

DEFAULT_ENCODING_CONFIG: Dict[str, Dict[str, str]] = {
    "recording": {
        "output_base_dir": "recordings",
        "video_filename": "video.mjpeg",
        "timestamps_filename": "timestamps.txt",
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


class EncodeError(RuntimeError):
    """Raised when encoding fails due to missing tools, bad inputs, or subprocess errors."""


class EncodeCancelled(RuntimeError):
    """Raised when an encoding job is cancelled by the user."""


def load_config(path: Path | str = CONFIG_PATH) -> configparser.ConfigParser:
    cfg_path = Path(path)
    if cfg_path.is_file():
        return load_or_create_ini(cfg_path, DEFAULT_ENCODING_CONFIG)
    parser = configparser.ConfigParser()
    parser.read_dict(DEFAULT_ENCODING_CONFIG)
    return parser


def list_capture_directories(
    base_dir: Path | str = "recordings",
    video_filename: str = "video.mjpeg",
    timestamps_filename: str = "timestamps.txt",
) -> List[Path]:
    """Return valid raw capture directories sorted newest-first."""
    root = Path(base_dir)
    if not root.is_dir():
        return []
    found: List[Path] = []
    for entry in root.iterdir():
        if entry.is_dir() and (entry / video_filename).is_file() and (entry / timestamps_filename).is_file():
            found.append(entry)
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found


def parse_timestamps(ts_file: Path | str) -> Tuple[List[float], float]:
    """Parse hardware V4L2 timestamps into monotonic zero-based milliseconds and total duration."""
    raw_ts: List[float] = []
    with open(ts_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                raw_ts.append(float(line))
            except ValueError:
                continue

    if not raw_ts:
        raise EncodeError(f"Timestamp file '{ts_file}' is empty or contains no valid timestamps.")

    t0 = raw_ts[0]
    norm_ts: List[float] = []
    last = -1.0
    for ts in raw_ts:
        delta_ms = (ts - t0) * 1000.0
        if delta_ms <= last:
            delta_ms = last + 1.0
        norm_ts.append(delta_ms)
        last = delta_ms

    duration_sec = max(0.0, raw_ts[-1] - raw_ts[0])
    return norm_ts, duration_sec


def extract_raw_mjpeg_frames(mjpeg_path: Path | str) -> Iterator[bytes]:
    """Scan a raw MJPEG file chunk-by-chunk for SOI/EOI markers and yield full JPEG frames."""
    buffer = bytearray()
    chunk_size = 1024 * 1024

    with open(mjpeg_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            buffer.extend(chunk)

            while True:
                soi_idx = buffer.find(SOI_MARKER)
                if soi_idx == -1:
                    buffer.clear()
                    break

                eoi_idx = buffer.find(EOI_MARKER, soi_idx + 2)
                if eoi_idx == -1:
                    if soi_idx > 0:
                        del buffer[:soi_idx]
                    break

                frame_data = bytes(buffer[soi_idx : eoi_idx + 2])
                del buffer[: eoi_idx + 2]
                yield frame_data


def _run_cancellable_process(
    cmd: List[str],
    cancel_event: Optional[threading.Event] = None,
    stage_name: str = "process",
) -> Tuple[int, str]:
    """Run a subprocess while polling cancel_event and capturing stderr."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise EncodeCancelled(f"Encoding cancelled during {stage_name}.")
            time.sleep(0.1)
        stderr_out = proc.stderr.read() if proc.stderr else ""
        return proc.returncode or 0, stderr_out.strip()
    finally:
        if proc.stderr:
            try:
                proc.stderr.close()
            except OSError:
                pass


def encode_capture(
    target_dir: Path | str,
    config: Optional[configparser.ConfigParser] = None,
    overrides: Optional[Dict[str, Any]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """
    Convert raw V4L2 MJPEG + timestamps.txt in `target_dir` into a synced MP4.
    Raises EncodeError on failure or EncodeCancelled if cancelled.
    """
    cfg = config or load_config()
    ov = overrides or {}

    def _report(pct: int, msg: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(pct, msg)
            except Exception:
                pass

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise EncodeCancelled("Encoding cancelled by user.")

    target_path = Path(str(target_dir).rstrip("/"))
    video_fn = cfg.get("recording", "video_filename", fallback="video.mjpeg")
    ts_fn = cfg.get("recording", "timestamps_filename", fallback="timestamps.txt")

    encode_mode = str(ov.get("mode", cfg.get("encoding", "mode", fallback="cfr"))).strip().lower()
    target_fps = int(ov.get("target_fps", cfg.getint("encoding", "target_fps", fallback=60)))
    crf = str(ov.get("crf", cfg.get("encoding", "crf", fallback="18")))
    preset = str(ov.get("preset", cfg.get("encoding", "preset", fallback="fast"))).strip()
    pix_fmt = str(ov.get("pixel_format", cfg.get("encoding", "pixel_format", fallback="yuv420p"))).strip()
    out_name = str(ov.get("output_filename", cfg.get("encoding", "output_filename", fallback="output_synced.mp4"))).strip()

    mjpeg_file = target_path / video_fn
    ts_file = target_path / ts_fn
    output_path = target_path / out_name

    if not mjpeg_file.is_file() or not ts_file.is_file():
        raise EncodeError(f"Missing '{video_fn}' or '{ts_fn}' in directory: '{target_path}'")

    if not shutil.which("ffmpeg"):
        raise EncodeError("'ffmpeg' is required for encoding. Install ffmpeg first.")
    if not shutil.which("mkvmerge"):
        raise EncodeError("'mkvmerge' is required for bit-perfect hardware timing. Install mkvtoolnix.")

    timecodes_file = target_path / "temp_timecodes.txt"
    temp_raw_mkv = target_path / "temp_raw.mkv"
    timed_mkv = target_path / "temp_timed.mkv"

    try:
        # Step 1: Parse timestamps
        _check_cancel()
        _report(5, "Parsing hardware timestamps...")
        logger.info("Step 1/4: Parsing hardware timestamps from '%s'...", ts_file)
        norm_ts, duration_sec = parse_timestamps(ts_file)
        logger.info("Parsed %d timestamps | Wall-clock duration: %.3fs", len(norm_ts), duration_sec)

        # Step 2: Generate Matroska V2 timecodes
        _check_cancel()
        _report(15, "Generating Matroska V2 timecodes...")
        logger.info("Step 2/4: Generating Matroska V2 timecodes...")
        with open(timecodes_file, "w", encoding="utf-8") as f:
            f.write("# timecode format v2\n")
            for ms in norm_ts:
                f.write(f"{ms:.3f}\n")

        # Step 3: Lossless MJPEG -> MKV ingest
        _check_cancel()
        _report(20, "Demuxing raw MJPEG bitstream...")
        logger.info("Step 3/4: Demuxing raw MJPEG bitstream into temporary MKV...")
        pipe_cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "image2pipe", "-c:v", "mjpeg", "-i", "-",
            "-c:v", "copy", str(temp_raw_mkv),
        ]
        proc = subprocess.Popen(
            pipe_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        frames_written = 0
        total_expected = len(norm_ts)
        try:
            assert proc.stdin is not None
            for frame_data in extract_raw_mjpeg_frames(mjpeg_file):
                if frames_written >= total_expected:
                    break
                if frames_written % 30 == 0:
                    _check_cancel()
                proc.stdin.write(frame_data)
                frames_written += 1
                if frames_written % 150 == 0:
                    pct = 20 + int((frames_written / max(1, total_expected)) * 30)
                    _report(pct, f"Ingested {frames_written}/{total_expected} frames...")
            proc.stdin.close()
            _, demux_err = proc.communicate()
            if proc.returncode != 0:
                raise EncodeError(f"FFmpeg MJPEG demux failed: {demux_err.decode(errors='replace').strip()}")
        except EncodeCancelled:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise

        if frames_written == 0:
            raise EncodeError(f"No valid MJPEG frames found in '{mjpeg_file}'.")
        if frames_written != total_expected:
            logger.warning(
                "Frame count mismatch: extracted %d MJPEG frames vs %d timestamps.",
                frames_written,
                total_expected,
            )
        logger.info("Successfully mapped %d frames.", frames_written)

        # Step 4: Bind hardware timestamps via mkvmerge
        _check_cancel()
        _report(55, "Merging hardware timestamps (mkvmerge)...")
        logger.info("Step 4/4: Merging exact hardware PTS into container...")
        rc, mkv_err = _run_cancellable_process(
            [
                "mkvmerge", "-o", str(timed_mkv),
                "--timestamps", f"0:{timecodes_file}",
                str(temp_raw_mkv),
            ],
            cancel_event=cancel_event,
            stage_name="mkvmerge",
        )
        # mkvmerge returns 0 (ok), 1 (warnings), 2 (error)
        if rc >= 2:
            raise EncodeError(f"mkvmerge failed (exit {rc}): {mkv_err}")

        # Step 5: Final H.264 MP4 encode
        _check_cancel()
        _report(70, f"Encoding final MP4 ({encode_mode.upper()})...")
        logger.info("Finalizing output in mode [%s] -> '%s'...", encode_mode.upper(), output_path)

        if encode_mode == "cfr":
            final_cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(timed_mkv),
                "-vf", f"fps={target_fps}:round=near",
                "-c:v", "libx264", "-preset", preset, "-crf", crf,
                "-pix_fmt", pix_fmt,
                str(output_path),
            ]
        else:
            final_cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(timed_mkv),
                "-c:v", "libx264", "-preset", preset, "-crf", crf,
                "-fps_mode", "vfr",
                "-pix_fmt", pix_fmt,
                str(output_path),
            ]

        rc, enc_err = _run_cancellable_process(final_cmd, cancel_event=cancel_event, stage_name="ffmpeg encode")
        if rc != 0 or not output_path.is_file():
            raise EncodeError(f"Final FFmpeg encode failed (exit {rc}): {enc_err}")

        _report(100, f"Done: {output_path.name}")
        logger.info("Success! Synced video written to '%s' (duration %.3fs).", output_path, duration_sec)
        return output_path

    finally:
        for tmp_path in (timecodes_file, temp_raw_mkv, timed_mkv):
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser(description="Hardware Timestamp-Synchronized Video Encoder")
    parser.add_argument("capture_dir", help="Path to capture folder containing video.mjpeg and timestamps.txt")
    parser.add_argument("--mode", choices=["cfr", "vfr"], help="Override encoding mode (cfr or vfr)")
    parser.add_argument("--fps", type=int, help="Override target CFR frame rate")
    parser.add_argument("--crf", type=int, help="Override x264 CRF quality value")
    parser.add_argument("--preset", help="Override x264 encoding preset")
    args = parser.parse_args()

    overrides: Dict[str, Any] = {}
    if args.mode:
        overrides["mode"] = args.mode
    if args.fps:
        overrides["target_fps"] = args.fps
    if args.crf is not None:
        overrides["crf"] = args.crf
    if args.preset:
        overrides["preset"] = args.preset

    try:
        encode_capture(args.capture_dir, overrides=overrides)
    except (EncodeError, EncodeCancelled) as exc:
        logger.error("%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
