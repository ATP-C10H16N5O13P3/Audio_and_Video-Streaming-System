#!/usr/bin/env python3
"""
Production-Ready PulseAudio / PipeWire Multi-Input Audio Bridge & Recorder.
- Non-blocking threaded audio recording (.wav / 320k .mp3 via FFmpeg).
- Lock-safe per-slot delayed ring buffers with live volume control & RMS metering.
- Reliable per-slot source routing (PULSE_SOURCE + source-output ID diffing).
- Soft per-slot microphone reconnect & hard PortAudio engine reset.
- Zero import-time side effects: cleanly controllable from CLI or GUI.
"""

from __future__ import annotations

import configparser
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore

try:
    import sounddevice as sd
except ImportError:  # pragma: no cover
    sd = None  # type: ignore

from core.config_manager import (
    atomic_save_ini,
    load_or_create_ini,
    parse_csv_floats,
    parse_csv_list,
)
from core.logging_setup import configure_logging, get_logger

logger = get_logger("audio")

CONFIG_FILE = Path("config/audio.config")
PACTL_TIMEOUT = 5.0
NUM_SLOTS = 2

DEFAULT_AUDIO_CONFIG: Dict[str, Dict[str, str]] = {
    "audio": {
        "sample_rate": "48000",
        "block_size": "1024",
        "channels": "2",
        "queue_maxsize": "20",
        "silence_timeout_sec": "0.0",
        "silence_threshold": "0.0001",
    },
    "pulse_sinks": {
        "output_sink_name": "Audio_Bridge_Output",
        "output_sink_description": "Audio_Bridge_Output",
    },
    "pulse_properties": {
        "app_name": "Audio_Bridge_Multi",
        "media_name": "Audio_Bridge_Multi",
    },
    "monitor": {
        "default_monitor_device": "none",
    },
    "input_devices": {
        "devices": "default, skip",
    },
    "input_mix": {
        "volumes": "1.0, 0.8",
        "delays_ms": "0, 0",
    },
    "recording": {
        "enabled": "false",
        "format": "mp3",
        "output_dir": "recordings",
    },
}

SKIP_TOKENS = {"none", "disabled", "skip", ""}

# Protects temporary PULSE_SOURCE / PULSE_SINK env mutations during stream creation
_PA_ENV_LOCK = threading.Lock()


class AudioBridgeError(RuntimeError):
    """Raised on recoverable audio bridge or PulseAudio errors."""


@dataclass
class AudioSettings:
    sample_rate: int = 48000
    block_size: int = 1024
    channels: int = 2
    queue_maxsize: int = 20
    silence_timeout_sec: float = 0.0
    silence_threshold: float = 0.0001
    out_sink_name: str = "Audio_Bridge_Output"
    out_sink_desc: str = "Audio_Bridge_Output"
    app_name: str = "Audio_Bridge_Multi"
    media_name: str = "Audio_Bridge_Multi"
    rec_enabled: bool = False
    rec_format: str = "mp3"
    rec_dir: Path = field(default_factory=lambda: Path("recordings"))
    devices: List[str] = field(default_factory=lambda: ["default", "skip"])
    volumes: List[float] = field(default_factory=lambda: [1.0, 0.8])
    delays_ms: List[float] = field(default_factory=lambda: [0.0, 0.0])

    @classmethod
    def from_config(cls, cfg: configparser.ConfigParser) -> "AudioSettings":
        return cls(
            sample_rate=max(8000, cfg.getint("audio", "sample_rate", fallback=48000)),
            block_size=max(64, cfg.getint("audio", "block_size", fallback=1024)),
            channels=max(1, min(8, cfg.getint("audio", "channels", fallback=2))),
            queue_maxsize=max(4, cfg.getint("audio", "queue_maxsize", fallback=20)),
            silence_timeout_sec=max(0.0, cfg.getfloat("audio", "silence_timeout_sec", fallback=0.0)),
            silence_threshold=max(0.0, cfg.getfloat("audio", "silence_threshold", fallback=0.0001)),
            out_sink_name=cfg.get("pulse_sinks", "output_sink_name", fallback="Audio_Bridge_Output").strip(),
            out_sink_desc=cfg.get("pulse_sinks", "output_sink_description", fallback="Audio_Bridge_Output").strip(),
            app_name=cfg.get("pulse_properties", "app_name", fallback="Audio_Bridge_Multi").strip(),
            media_name=cfg.get("pulse_properties", "media_name", fallback="Audio_Bridge_Multi").strip(),
            rec_enabled=cfg.getboolean("recording", "enabled", fallback=False),
            rec_format=cfg.get("recording", "format", fallback="mp3").strip().lower(),
            rec_dir=Path(cfg.get("recording", "output_dir", fallback="recordings").strip()),
            devices=parse_csv_list(cfg.get("input_devices", "devices", fallback="default, skip"), NUM_SLOTS, "skip"),
            volumes=parse_csv_floats(cfg.get("input_mix", "volumes", fallback="1.0, 0.8"), NUM_SLOTS, 1.0),
            delays_ms=parse_csv_floats(cfg.get("input_mix", "delays_ms", fallback="0, 0"), NUM_SLOTS, 0.0),
        )


def load_audio_config(config_path: Path | str = CONFIG_FILE) -> Tuple[configparser.ConfigParser, AudioSettings]:
    cfg = load_or_create_ini(config_path, DEFAULT_AUDIO_CONFIG)
    return cfg, AudioSettings.from_config(cfg)


def save_audio_config(cfg: configparser.ConfigParser, config_path: Path | str = CONFIG_FILE) -> None:
    atomic_save_ini(config_path, cfg)
    logger.info("Saved updated audio configuration to '%s'", config_path)


# ==========================================
# PulseAudio / PipeWire Discovery Helpers
# ==========================================
def run_pactl(args: List[str], check: bool = True, timeout: float = PACTL_TIMEOUT) -> str:
    if not shutil.which("pactl"):
        raise AudioBridgeError("'pactl' is not installed. Install pulseaudio-utils or pipewire-pulse.")
    try:
        res = subprocess.run(
            ["pactl", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=check,
            timeout=timeout,
        )
        return res.stdout.strip()
    except subprocess.TimeoutExpired as exc:
        raise AudioBridgeError(f"pactl {' '.join(args)} timed out after {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        err_msg = (exc.stderr or exc.stdout or str(exc)).strip()
        raise AudioBridgeError(f"pactl {' '.join(args)} failed: {err_msg}") from exc


def get_pulse_default_source() -> Optional[str]:
    try:
        out = run_pactl(["get-default-source"], check=False)
        return out or None
    except AudioBridgeError:
        return None


def parse_pactl_sources(raw: str, exclude_sink_name: str = "") -> List[Dict[str, str]]:
    """Parse `pactl list sources` text into structured source records."""
    sources: List[Dict[str, str]] = []
    current: Dict[str, str] = {}

    for line in raw.splitlines():
        line_str = line.strip()
        if line.startswith("Source #"):
            if current and "name" in current:
                sources.append(current)
            current = {"index": line.split("#", 1)[1].strip()}
        elif line_str.startswith("State: "):
            current["state"] = line_str.split("State: ", 1)[1].strip()
        elif line_str.startswith("Name: "):
            current["name"] = line_str.split("Name: ", 1)[1].strip()
        elif line_str.startswith("Description: "):
            current["desc"] = line_str.split("Description: ", 1)[1].strip()
        elif line_str.startswith("device.description = "):
            current["desc"] = line_str.split("=", 1)[1].strip().strip('"')
        elif line_str.startswith("device.product.name = "):
            current["product"] = line_str.split("=", 1)[1].strip().strip('"')
        elif line_str.startswith("alsa.card_name = "):
            current["card"] = line_str.split("=", 1)[1].strip().strip('"')

    if current and "name" in current:
        sources.append(current)

    parsed: List[Dict[str, str]] = []
    for s in sources:
        name = s.get("name", "")
        if exclude_sink_name and exclude_sink_name in name:
            continue
        label = s.get("desc") or s.get("product") or s.get("card") or name
        parsed.append(
            {
                "name": name,
                "label": label,
                "state": s.get("state", "UNKNOWN"),
            }
        )
    return parsed


def get_pulse_sources(exclude_sink_name: str = "") -> List[Dict[str, str]]:
    """Query PulseAudio/PipeWire sources safely."""
    try:
        raw = run_pactl(["list", "sources"], check=False)
        return parse_pactl_sources(raw, exclude_sink_name=exclude_sink_name)
    except AudioBridgeError as exc:
        logger.warning("Failed to scan pactl sources: %s", exc)
        return []


def resolve_valid_source_name(
    source_name: str,
    available_sources: List[Dict[str, str]],
    fallback_label: str = "",
) -> Optional[str]:
    """Strictly match and resolve input source names, with optional label fallback on reconnect."""
    s_clean = str(source_name).strip()

    if s_clean.lower() in SKIP_TOKENS:
        return "skip"

    if s_clean.lower() == "default":
        def_source = get_pulse_default_source()
        if def_source and any(s["name"] == def_source for s in available_sources):
            return def_source
        return None

    for s in available_sources:
        if s["name"] == s_clean:
            return s["name"]

    for s in available_sources:
        if s["label"].lower() == s_clean.lower():
            return s["name"]

    if fallback_label:
        for s in available_sources:
            if s["label"].lower() == fallback_label.lower():
                return s["name"]

    return None


def _list_source_output_ids() -> set[str]:
    try:
        out = run_pactl(["list", "short", "source-outputs"], check=False)
    except AudioBridgeError:
        return set()
    ids: set[str] = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if parts and parts[0].strip().isdigit():
            ids.add(parts[0].strip())
    return ids


def get_existing_sink_module_id(sink_name: str) -> Optional[str]:
    try:
        output = run_pactl(["list", "short", "modules"], check=False)
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[1] == "module-null-sink":
                if f"sink_name={sink_name}" in parts[2]:
                    return parts[0]
    except AudioBridgeError:
        pass
    return None


def get_default_pulse_device() -> Any:
    if sd is None:
        raise AudioBridgeError("sounddevice is not installed. Run: pip install sounddevice")
    devices = sd.query_devices()
    for idx, dev in enumerate(devices):
        name = str(dev["name"]).lower()
        if ("pulse" in name or "pipewire" in name) and dev["max_output_channels"] > 0:
            return idx
    return sd.default.device[1]


# ==========================================
# Non-Blocking Audio Recording Engine
# ==========================================
class StreamRecorder:
    """Thread-safe, non-blocking audio recorder writing PCM frames on a worker thread."""

    def __init__(
        self,
        sample_rate: int,
        channels: int,
        output_dir: Path | str,
        fmt: str = "mp3",
        max_queue_blocks: int = 256,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.output_dir = Path(output_dir)
        self.fmt = fmt.lower() if fmt.lower() in ("wav", "mp3") else "wav"
        self.max_queue_blocks = max_queue_blocks

        self._lock = threading.Lock()
        self._active = False
        self._queue: queue.Queue[Optional[bytes]] = queue.Queue(maxsize=max_queue_blocks)
        self._writer_thread: Optional[threading.Thread] = None
        self._process: Optional[subprocess.Popen[bytes]] = None
        self._wave_file: Optional[wave.Wave_write] = None
        self.current_filepath: Optional[Path] = None
        self.dropped_blocks: int = 0

    @property
    def active(self) -> bool:
        return self._active

    def start(self, override_format: Optional[str] = None) -> Path:
        with self._lock:
            if self._active and self.current_filepath:
                logger.info("Already recording: %s", self.current_filepath)
                return self.current_filepath

            fmt = (override_format or self.fmt).strip().lower()
            if fmt not in ("wav", "mp3"):
                fmt = "wav"
            self.fmt = fmt

            self.output_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.current_filepath = self.output_dir / f"session_{timestamp}.{self.fmt}"
            self.dropped_blocks = 0

            if self.fmt == "mp3":
                if not shutil.which("ffmpeg"):
                    logger.warning("ffmpeg not found; falling back to uncompressed .wav recording.")
                    self.fmt = "wav"
                    self.current_filepath = self.output_dir / f"session_{timestamp}.wav"
                else:
                    ffmpeg_cmd = [
                        "ffmpeg", "-y",
                        "-loglevel", "error",
                        "-f", "s16le",
                        "-ar", str(self.sample_rate),
                        "-ac", str(self.channels),
                        "-i", "pipe:0",
                        "-codec:a", "libmp3lame",
                        "-b:a", "320k",
                        str(self.current_filepath),
                    ]
                    self._process = subprocess.Popen(
                        ffmpeg_cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                    )

            if self.fmt == "wav":
                self._wave_file = wave.open(str(self.current_filepath), "wb")
                self._wave_file.setnchannels(self.channels)
                self._wave_file.setsampwidth(2)  # 16-bit PCM
                self._wave_file.setframerate(self.sample_rate)

            self._queue = queue.Queue(maxsize=self.max_queue_blocks)
            self._active = True
            self._writer_thread = threading.Thread(
                target=self._writer_loop,
                name="AudioRecorderWriter",
                daemon=True,
            )
            self._writer_thread.start()
            logger.info("Started audio recording (%s): '%s'", self.fmt.upper(), self.current_filepath)
            return self.current_filepath

    def enqueue_frames(self, float_data: Any) -> None:
        """Called from real-time PortAudio callback: never blocks."""
        if not self._active or np is None:
            return
        clipped = np.clip(float_data, -1.0, 1.0)
        pcm_bytes = (clipped * 32767.0).astype(np.int16).tobytes()
        try:
            self._queue.put_nowait(pcm_bytes)
        except queue.Full:
            self.dropped_blocks += 1

    # Backward-compatible alias
    write_frames = enqueue_frames

    def _writer_loop(self) -> None:
        while True:
            chunk = self._queue.get()
            if chunk is None:
                break
            try:
                if self.fmt == "wav" and self._wave_file is not None:
                    self._wave_file.writeframes(chunk)
                elif self.fmt == "mp3" and self._process is not None and self._process.stdin is not None:
                    self._process.stdin.write(chunk)
            except (BrokenPipeError, OSError) as exc:
                logger.error("Audio recorder write failed: %s", exc)
                self._active = False
                break

    def stop(self) -> Optional[Path]:
        with self._lock:
            if not self._active and self._writer_thread is None:
                return None

            self._active = False
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                # Drain one block to guarantee sentinel delivery
                try:
                    self._queue.get_nowait()
                    self._queue.put_nowait(None)
                except queue.Empty:
                    pass

            writer = self._writer_thread
            self._writer_thread = None

        if writer is not None and writer.is_alive():
            writer.join(timeout=5.0)

        with self._lock:
            saved_path = self.current_filepath
            if self._wave_file is not None:
                try:
                    self._wave_file.close()
                except Exception as exc:
                    logger.warning("Error closing wav file: %s", exc)
                self._wave_file = None

            if self._process is not None:
                proc = self._process
                self._process = None
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except OSError:
                    pass
                try:
                    _, stderr_bytes = proc.communicate(timeout=10.0)
                    if proc.returncode not in (0, None) and stderr_bytes:
                        logger.warning("ffmpeg recorder exited (%s): %s", proc.returncode, stderr_bytes.decode(errors="replace").strip())
                except subprocess.TimeoutExpired:
                    logger.warning("ffmpeg recorder did not exit in time; terminating.")
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()

            if self.dropped_blocks > 0:
                logger.warning("Audio recorder dropped %d block(s) due to slow disk/encoder.", self.dropped_blocks)
            logger.info("Stopped audio recording. Saved to '%s'", saved_path)
            return saved_path


# ==========================================
# Audio Buffers & Delay Lines
# ==========================================
class DelayedRingBuffer:
    def __init__(
        self,
        capacity_frames: int,
        channels: int = 2,
        delay_frames: int = 0,
        volume: float = 1.0,
        block_size: int = 1024,
    ) -> None:
        if np is None:
            raise AudioBridgeError("numpy is required for audio buffering.")
        self.capacity = max(capacity_frames, delay_frames + block_size * 4)
        self.channels = channels
        self.delay_frames = max(0, delay_frames)
        self.volume = np.float32(volume)
        self.buffer = np.zeros((self.capacity, channels), dtype=np.float32)
        self.write_idx = self.delay_frames % self.capacity
        self.read_idx = 0
        self.lock = threading.Lock()

    def set_volume(self, volume: float) -> None:
        with self.lock:
            self.volume = np.float32(max(0.0, volume))

    def reset(self) -> None:
        with self.lock:
            self.buffer.fill(0)
            self.read_idx = 0
            self.write_idx = self.delay_frames % self.capacity

    def write(self, data: Any) -> None:
        frames = len(data)
        if frames == 0:
            return

        with self.lock:
            in_chans = data.shape[1]
            if in_chans == self.channels:
                src = data
            elif in_chans > self.channels:
                src = data[:, : self.channels]
            elif in_chans == 1:
                src = np.repeat(data, self.channels, axis=1)
            else:
                # Pad remaining channels with zeros
                src = np.zeros((frames, self.channels), dtype=np.float32)
                src[:, :in_chans] = data

            # Prevent write pointer from lapping read pointer on overrun
            available = (self.write_idx - self.read_idx) % self.capacity
            if available + frames >= self.capacity:
                advance = (available + frames) - self.capacity + frames
                self.read_idx = (self.read_idx + advance) % self.capacity

            first = min(frames, self.capacity - self.write_idx)
            self.buffer[self.write_idx : self.write_idx + first] = src[:first]
            second = frames - first
            if second > 0:
                self.buffer[:second] = src[first:]
            self.write_idx = (self.write_idx + frames) % self.capacity

    def read_add(self, outdata: Any) -> None:
        frames = len(outdata)
        with self.lock:
            available = (self.write_idx - self.read_idx) % self.capacity
            if available < frames:
                return

            first = min(frames, self.capacity - self.read_idx)
            outdata[:first] += self.buffer[self.read_idx : self.read_idx + first] * self.volume
            second = frames - first
            if second > 0:
                outdata[first:] += self.buffer[:second] * self.volume

            self.read_idx = (self.read_idx + frames) % self.capacity


# ==========================================
# Input Stream & Mixer
# ==========================================
class PulseInputStream:
    """Manages a single PulseAudio/PipeWire input slot with live metering and reconnect."""

    def __init__(
        self,
        slot_index: int,
        settings: AudioSettings,
        source_name: str,
        volume: float = 1.0,
        delay_ms: float = 0.0,
        stream_delay_ms: float = 0.0,
    ) -> None:
        self.slot_index = slot_index
        self.settings = settings
        self.source_name = str(source_name).strip()
        self.source_label = self.source_name
        self.volume = float(volume)
        self.delay_ms = float(delay_ms)
        self.stream_delay_ms = max(0.0, float(stream_delay_ms))

        self.stream: Any = None
        self.buffer: Optional[DelayedRingBuffer] = None
        self.last_sound_time: float = time.time()
        self.current_rms: float = 0.0
        self.reconnect_count: int = 0
        self.last_error: str = ""
        self.pa_stream_id: Optional[str] = None
        self.lock = threading.RLock()

        self._build_buffer()

    @property
    def effective_delay_ms(self) -> float:
        return max(0.0, self.delay_ms) + max(0.0, self.stream_delay_ms)

    def _build_buffer(self) -> None:
        if np is None:
            self.buffer = None
            return
        delay_frames = int((self.effective_delay_ms / 1000.0) * self.settings.sample_rate)
        self.buffer = DelayedRingBuffer(
            capacity_frames=self.settings.block_size * self.settings.queue_maxsize,
            channels=self.settings.channels,
            delay_frames=delay_frames,
            volume=self.volume,
            block_size=self.settings.block_size,
        )

    def set_stream_delay_ms(self, stream_delay_ms: float) -> None:
        """Update global stream delay (added on top of slot delay) in-place without stopping PortAudio."""
        with self.lock:
            new_ms = max(0.0, float(stream_delay_ms))
            if abs(new_ms - self.stream_delay_ms) < 0.5:
                return
            self.stream_delay_ms = new_ms
            self._build_buffer()

    @property
    def is_active(self) -> bool:
        return self.stream is not None and getattr(self.stream, "active", False)

    def set_volume(self, volume: float) -> None:
        with self.lock:
            self.volume = max(0.0, float(volume))
            if self.buffer is not None:
                self.buffer.set_volume(self.volume)

    def reconfigure(
        self,
        source_name: Optional[str] = None,
        volume: Optional[float] = None,
        delay_ms: Optional[float] = None,
        source_label: Optional[str] = None,
    ) -> None:
        with self.lock:
            self.stop()
            if source_name is not None:
                self.source_name = str(source_name).strip()
            if source_label is not None:
                self.source_label = source_label
            elif source_name is not None:
                self.source_label = self.source_name
            if volume is not None:
                self.volume = max(0.0, float(volume))
            if delay_ms is not None:
                self.delay_ms = max(0.0, float(delay_ms))
            self._build_buffer()

    def _callback(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:
        if status:
            logger.debug("Slot %d input status: %s", self.slot_index + 1, status)
        rms = float(np.sqrt(np.mean(np.square(indata)))) if np is not None else 0.0
        self.current_rms = rms
        if rms > self.settings.silence_threshold:
            self.last_sound_time = time.time()
        if self.buffer is not None:
            self.buffer.write(indata)

    def start(self) -> bool:
        with self.lock:
            self.stop()
            self.last_error = ""
            self.current_rms = 0.0

            if self.source_name.lower() in SKIP_TOKENS:
                logger.info("[Slot %d] Standby ('skip'). Feeding silence.", self.slot_index + 1)
                return True

            if sd is None:
                self.last_error = "sounddevice is not installed"
                logger.error("[Slot %d] %s", self.slot_index + 1, self.last_error)
                return False

            if self.buffer is None:
                self._build_buffer()
            else:
                self.buffer.reset()

            try:
                pulse_idx = get_default_pulse_device()
                with _PA_ENV_LOCK:
                    prev_source = os.environ.get("PULSE_SOURCE")
                    if self.source_name.lower() == "default":
                        os.environ.pop("PULSE_SOURCE", None)
                    else:
                        os.environ["PULSE_SOURCE"] = self.source_name

                    before_ids = _list_source_output_ids()
                    try:
                        self.stream = sd.InputStream(
                            device=pulse_idx,
                            samplerate=self.settings.sample_rate,
                            blocksize=self.settings.block_size,
                            channels=self.settings.channels,
                            dtype="float32",
                            callback=self._callback,
                        )
                        self.stream.start()
                    finally:
                        if prev_source is None:
                            os.environ.pop("PULSE_SOURCE", None)
                        else:
                            os.environ["PULSE_SOURCE"] = prev_source

                    # Verify & force-bind newly created source-output if needed
                    if self.source_name.lower() != "default":
                        time.sleep(0.06)
                        after_ids = _list_source_output_ids()
                        new_ids = sorted(after_ids - before_ids)
                        if new_ids:
                            self.pa_stream_id = new_ids[-1]
                            try:
                                run_pactl(["move-source-output", self.pa_stream_id, self.source_name], check=False)
                            except AudioBridgeError as exc:
                                logger.warning("[Slot %d] move-source-output warning: %s", self.slot_index + 1, exc)

                self.last_sound_time = time.time()
                logger.info(
                    "[Slot %d] Active -> '%s' (Vol: %.2fx, Delay: %.0fms)",
                    self.slot_index + 1,
                    self.source_name,
                    self.volume,
                    self.delay_ms,
                )
                return True
            except Exception as exc:
                self.last_error = str(exc)
                logger.error("[Slot %d] Failed to open '%s': %s. Feeding silence.", self.slot_index + 1, self.source_name, exc)
                self.stop()
                return False

    def restart(self, re_resolve: bool = True) -> bool:
        """Restart this input slot cleanly (ideal for recovering a frozen/replugged microphone)."""
        with self.lock:
            logger.info("[Slot %d] Restarting input connection ('%s')...", self.slot_index + 1, self.source_name)
            self.stop()

            if re_resolve and self.source_name.lower() not in SKIP_TOKENS:
                sources = get_pulse_sources(exclude_sink_name=self.settings.out_sink_name)
                resolved = resolve_valid_source_name(
                    self.source_name,
                    sources,
                    fallback_label=self.source_label,
                )
                if resolved and resolved != "skip":
                    if resolved != self.source_name:
                        logger.info("[Slot %d] Re-resolved source '%s' -> '%s'", self.slot_index + 1, self.source_name, resolved)
                    self.source_name = resolved
                    for s in sources:
                        if s["name"] == resolved:
                            self.source_label = s["label"]
                            break
                elif resolved is None:
                    self.last_error = f"Source '{self.source_name}' not currently detected by PulseAudio/PipeWire"
                    logger.warning("[Slot %d] %s", self.slot_index + 1, self.last_error)
                    return False

            ok = self.start()
            if ok:
                self.reconnect_count += 1
            return ok

    def check_silence_and_recover(self) -> None:
        if self.settings.silence_timeout_sec <= 0 or self.stream is None:
            return
        if time.time() - self.last_sound_time > self.settings.silence_timeout_sec:
            logger.warning(
                "[Watchdog] Sustained silence (>%.1fs) on Slot %d ('%s'). Restarting stream...",
                self.settings.silence_timeout_sec,
                self.slot_index + 1,
                self.source_name,
            )
            self.restart(re_resolve=True)

    def stop(self) -> None:
        with self.lock:
            if self.stream is not None:
                try:
                    self.stream.stop()
                except Exception:
                    pass
                try:
                    self.stream.close()
                except Exception:
                    pass
                self.stream = None
            self.pa_stream_id = None
            self.current_rms = 0.0

    def status_dict(self) -> Dict[str, Any]:
        return {
            "slot": self.slot_index + 1,
            "source_name": self.source_name,
            "source_label": self.source_label,
            "active": self.is_active,
            "rms": self.current_rms,
            "volume": self.volume,
            "delay_ms": self.delay_ms,
            "reconnect_count": self.reconnect_count,
            "last_error": self.last_error,
        }


class StreamMixer:
    def __init__(
        self,
        input_managers: List[PulseInputStream],
        recorder: StreamRecorder,
        settings: AudioSettings,
        pulse_output_idx: Any,
    ) -> None:
        self.inputs = input_managers
        self.recorder = recorder
        self.settings = settings
        self.pulse_output_idx = pulse_output_idx
        self.out_stream: Any = None

    def _callback(self, outdata: Any, frames: int, time_info: Any, status: Any) -> None:
        if status:
            logger.debug("Mixer output status: %s", status)
        outdata.fill(0)
        for inp in self.inputs:
            if inp.stream is not None and inp.buffer is not None:
                inp.buffer.read_add(outdata)

        if self.recorder.active:
            self.recorder.enqueue_frames(outdata)

    def start(self) -> None:
        if sd is None:
            raise AudioBridgeError("sounddevice is not installed.")
        with _PA_ENV_LOCK:
            os.environ["PULSE_SINK"] = self.settings.out_sink_name
            os.environ["PULSE_PROP_application.name"] = self.settings.app_name
            os.environ["PULSE_PROP_media.name"] = self.settings.media_name
            self.out_stream = sd.OutputStream(
                device=self.pulse_output_idx,
                samplerate=self.settings.sample_rate,
                blocksize=self.settings.block_size,
                channels=self.settings.channels,
                dtype="float32",
                callback=self._callback,
            )
            self.out_stream.start()

    def stop(self) -> None:
        if self.out_stream is not None:
            try:
                self.out_stream.stop()
            except Exception:
                pass
            try:
                self.out_stream.close()
            except Exception:
                pass
            self.out_stream = None


# ==========================================
# High-Level Audio Bridge Service (CLI + GUI)
# ==========================================
class AudioBridgeService:
    """Lifecycle controller for the virtual sink, input slots, mixer, recorder, and watchdog."""

    def __init__(self, config_path: Path | str = CONFIG_FILE) -> None:
        self.config_path = Path(config_path)
        self.cfg, self.settings = load_audio_config(self.config_path)
        self.recorder = StreamRecorder(
            sample_rate=self.settings.sample_rate,
            channels=self.settings.channels,
            output_dir=self.settings.rec_dir,
            fmt=self.settings.rec_format,
        )
        self.input_managers: List[PulseInputStream] = [
            PulseInputStream(
                slot_index=i,
                settings=self.settings,
                source_name=self.settings.devices[i],
                volume=self.settings.volumes[i],
                delay_ms=self.settings.delays_ms[i],
            )
            for i in range(NUM_SLOTS)
        ]
        self.mixer: Optional[StreamMixer] = None
        self.output_module_id: Optional[str] = None
        self.stream_delay_sec: float = 0.0
        self._running = False
        self._stop_event = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

    def set_stream_delay(self, delay_sec: float) -> float:
        """Apply global stream delay (seconds) on top of each slot's individual delay."""
        with self._lock:
            self.stream_delay_sec = max(0.0, min(30.0, float(delay_sec)))
            ms = self.stream_delay_sec * 1000.0
            for mgr in self.input_managers:
                mgr.set_stream_delay_ms(ms)
            logger.info("Audio stream delay set to %.2fs (+slot delays)", self.stream_delay_sec)
            return self.stream_delay_sec

    @property
    def is_running(self) -> bool:
        return self._running

    def list_sources(self) -> List[Dict[str, str]]:
        return get_pulse_sources(exclude_sink_name=self.settings.out_sink_name)

    def _setup_pulse_sink(self) -> None:
        sink = self.settings.out_sink_name
        desc = self.settings.out_sink_desc
        logger.info("Configuring PulseAudio/PipeWire null-sink '%s'...", sink)
        old_id = get_existing_sink_module_id(sink)
        if old_id:
            try:
                run_pactl(["unload-module", old_id], check=False)
            except AudioBridgeError:
                pass

        self.output_module_id = run_pactl(
            [
                "load-module",
                "module-null-sink",
                f"sink_name={sink}",
                f'sink_properties=device.description="{desc}"',
            ],
            check=True,
        )
        logger.info("Null-sink '%s' ready (Module ID: %s)", sink, self.output_module_id)

    def _cleanup_pulse_sink(self) -> None:
        if self.output_module_id:
            logger.info("Unloading null-sink '%s' (Module ID: %s)...", self.settings.out_sink_name, self.output_module_id)
            try:
                run_pactl(["unload-module", self.output_module_id], check=False)
            except AudioBridgeError as exc:
                logger.warning("Failed to unload sink module: %s", exc)
            self.output_module_id = None

    def resolve_configured_devices(self) -> List[Tuple[int, str]]:
        """Resolve configured input names against live sources; returns list of invalid (idx, name)."""
        available = self.list_sources()
        invalid: List[Tuple[int, str]] = []
        for idx, mgr in enumerate(self.input_managers):
            resolved = resolve_valid_source_name(mgr.source_name, available, fallback_label=mgr.source_label)
            if resolved is None:
                invalid.append((idx, mgr.source_name))
            else:
                mgr.source_name = resolved
                for s in available:
                    if s["name"] == resolved:
                        mgr.source_label = s["label"]
                        break
        return invalid

    def start(self, auto_skip_invalid: bool = True) -> None:
        with self._lock:
            if self._running:
                logger.info("Audio bridge is already running.")
                return

            self._setup_pulse_sink()
            pulse_out_idx = get_default_pulse_device()

            invalid = self.resolve_configured_devices()
            if invalid and auto_skip_invalid:
                for idx, bad_name in invalid:
                    logger.warning(
                        "Configured Slot %d device '%s' not found; feeding silence (use Restart Mic once reconnected).",
                        idx + 1,
                        bad_name,
                    )

            for mgr in self.input_managers:
                if any(idx == mgr.slot_index for idx, _ in invalid) and auto_skip_invalid:
                    mgr.last_error = f"Device '{mgr.source_name}' not found at startup"
                else:
                    mgr.start()

            self.mixer = StreamMixer(self.input_managers, self.recorder, self.settings, pulse_out_idx)
            self.mixer.start()

            self._stop_event.clear()
            self._running = True
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                name="AudioWatchdog",
                daemon=True,
            )
            self._watchdog_thread.start()

            logger.info("Audio bridge running -> Null Sink: '%s'", self.settings.out_sink_name)
            if self.settings.rec_enabled:
                self.recorder.start()

    def _watchdog_loop(self) -> None:
        while not self._stop_event.wait(1.0):
            for mgr in self.input_managers:
                try:
                    mgr.check_silence_and_recover()
                except Exception as exc:
                    logger.debug("Watchdog check error on slot %d: %s", mgr.slot_index + 1, exc)

    def stop(self, unload_sink: bool = True) -> None:
        with self._lock:
            if not self._running and self.output_module_id is None:
                return
            logger.info("Stopping audio bridge...")
            self._stop_event.set()
            self._running = False

            self.recorder.stop()

            if self.mixer is not None:
                self.mixer.stop()
                self.mixer = None

            for mgr in self.input_managers:
                mgr.stop()

            if unload_sink:
                self._cleanup_pulse_sink()

            logger.info("Audio bridge stopped.")

    def restart_input(self, slot_index: int) -> bool:
        """Soft-restart a single input slot (e.g. Slot 0 = Microphone) without dropping the bridge."""
        if not (0 <= slot_index < len(self.input_managers)):
            raise ValueError(f"Invalid slot index: {slot_index}")
        return self.input_managers[slot_index].restart(re_resolve=True)

    def restart_all_inputs(self) -> List[bool]:
        """Soft-restart all configured input slots."""
        return [mgr.restart(re_resolve=True) for mgr in self.input_managers]

    def hard_restart(self) -> None:
        """
        Full PortAudio + PulseAudio sink + stream reset.
        Recovers from USB mic replugs or PipeWire/PulseAudio daemon restarts.
        """
        with self._lock:
            was_recording = self.recorder.active
            rec_fmt = self.recorder.fmt
            logger.warning("Performing hard audio engine reset (re-initializing PortAudio & PulseAudio sink)...")

            self.stop(unload_sink=False)

            if sd is not None:
                try:
                    sd._terminate()
                    time.sleep(0.15)
                    sd._initialize()
                    logger.info("PortAudio backend re-initialized.")
                except Exception as exc:
                    logger.warning("PortAudio re-init warning: %s", exc)

            self.start(auto_skip_invalid=True)
            if was_recording:
                self.recorder.start(override_format=rec_fmt)

    def configure_slot(
        self,
        slot_index: int,
        source_name: Optional[str] = None,
        volume: Optional[float] = None,
        delay_ms: Optional[float] = None,
        save: bool = True,
    ) -> None:
        with self._lock:
            mgr = self.input_managers[slot_index]
            need_restart = source_name is not None or (delay_ms is not None and delay_ms != mgr.delay_ms)

            if need_restart:
                mgr.reconfigure(source_name=source_name, volume=volume, delay_ms=delay_ms)
                if self._running:
                    mgr.start()
            elif volume is not None:
                mgr.set_volume(volume)

            if save:
                self.persist_config()

    def persist_config(self) -> None:
        self.cfg.set("input_devices", "devices", ", ".join(m.source_name for m in self.input_managers))
        self.cfg.set("input_mix", "volumes", ", ".join(f"{m.volume:.2f}" for m in self.input_managers))
        self.cfg.set("input_mix", "delays_ms", ", ".join(f"{int(round(m.delay_ms))}" for m in self.input_managers))
        self.cfg.set("recording", "format", self.recorder.fmt)
        save_audio_config(self.cfg, self.config_path)

    def toggle_recording(self, fmt: Optional[str] = None) -> bool:
        if self.recorder.active:
            self.recorder.stop()
            return False
        self.recorder.start(override_format=fmt or self.settings.rec_format)
        return True

    def get_status(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "sink_name": self.settings.out_sink_name,
            "stream_delay_sec": self.stream_delay_sec,
            "recording": self.recorder.active,
            "recording_format": self.recorder.fmt,
            "recording_path": str(self.recorder.current_filepath) if self.recorder.current_filepath else "",
            "slots": [m.status_dict() for m in self.input_managers],
        }


# ==========================================
# Interactive CLI Interface
# ==========================================
def print_pulse_sources_table(sources: List[Dict[str, str]]) -> None:
    print("\n" + "=" * 80)
    print("Available Microphones & Input Sources (PulseAudio / PipeWire):")
    print("=" * 80)
    for idx, src in enumerate(sources):
        print(f" [{idx:2d}] {src['label']}  ({src.get('state', '')})")
        print(f"      Source ID: {src['name']}")
    print("=" * 80)


def _prompt_for_devices(service: AudioBridgeService) -> None:
    sources = service.list_sources()
    print_pulse_sources_table(sources)

    def get_selection(prompt_text: str) -> str:
        while True:
            sys.stdout.write(f"{prompt_text} (ID | Enter to skip/none) > ")
            sys.stdout.flush()
            val = sys.stdin.readline().strip()

            if not val or val.lower() in SKIP_TOKENS:
                return "skip"

            try:
                idx = int(val)
                if 0 <= idx < len(sources):
                    return sources[idx]["name"]
                print(f"[!] Invalid ID {idx}. Choose an ID between 0 and {len(sources) - 1}.")
            except ValueError:
                matched = resolve_valid_source_name(val, sources)
                if matched and matched != "skip":
                    return matched
                print(f"[!] Device '{val}' not found. Enter an ID from the table, or press Enter to skip.")

    print("\nConfigure your audio sources (press Enter on any slot to skip):")
    dev1 = get_selection("Select Device 1 (e.g. Mic)")
    dev2 = get_selection("Select Device 2 (e.g. Desktop / Loopback)")

    service.configure_slot(0, source_name=dev1, save=False)
    service.configure_slot(1, source_name=dev2, save=True)
    active_count = sum(1 for d in (dev1, dev2) if d != "skip")
    print(f"\n[Bridge] Configuration saved! ({active_count} active device(s))")


def main() -> None:
    configure_logging()
    service = AudioBridgeService()

    unload_on_exit = True
    stop_flag = threading.Event()

    def _handle_sig(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down...", signum)
        stop_flag.set()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    invalid = service.resolve_configured_devices()
    if invalid:
        print("\n" + "!" * 75)
        print("[Alert] The following configured audio device(s) are NOT found:")
        for idx, name in invalid:
            print(f"  - Device {idx + 1}: '{name}'")
        print("!" * 75)
        sys.stdout.write("\nOptions: [s]etup devices now | [k]eep & skip invalid [default: k] > ")
        sys.stdout.flush()
        choice = sys.stdin.readline().strip().lower()
        if choice in ("s", "setup", "set"):
            _prompt_for_devices(service)

    try:
        service.start(auto_skip_invalid=True)
    except AudioBridgeError as exc:
        logger.error("Failed to start audio bridge: %s", exc)
        sys.exit(1)

    print("\nCommands:")
    print("  'rec [wav|mp3]'        : Start/stop audio recording")
    print("  'set'                  : Reconfigure inputs")
    print("  'restart [1|2|all|hard]': Restart microphone/input connection (default: 1)")
    print("  'vol <1|2> <value>'    : Set live slot volume (e.g. vol 1 1.2)")
    print("  'ls'                   : Show detected microphones & audio sources")
    print("  'status'               : Show current bridge & slot status")
    print("  'q' / 'qk'             : Exit (q = unload sink, qk = keep sink)")

    try:
        while not stop_flag.is_set():
            sys.stdout.write("\nBridge Control > ")
            sys.stdout.flush()
            line = sys.stdin.readline()
            if not line:
                break
            cmd = line.strip()
            if not cmd:
                continue

            parts = cmd.split()
            action = parts[0].lower()

            if action == "q":
                unload_on_exit = True
                break
            elif action == "qk":
                unload_on_exit = False
                break
            elif action == "rec":
                target_fmt = parts[1] if len(parts) > 1 else None
                service.toggle_recording(fmt=target_fmt)
            elif action == "set":
                _prompt_for_devices(service)
            elif action == "ls":
                print_pulse_sources_table(service.list_sources())
            elif action == "restart":
                target = parts[1].lower() if len(parts) > 1 else "1"
                if target == "hard":
                    service.hard_restart()
                elif target == "all":
                    service.restart_all_inputs()
                elif target in ("1", "2"):
                    service.restart_input(int(target) - 1)
                else:
                    print("Usage: restart [1|2|all|hard]")
            elif action == "vol" and len(parts) == 3:
                try:
                    slot = int(parts[1]) - 1
                    vol = float(parts[2])
                    service.configure_slot(slot, volume=vol, save=True)
                except (ValueError, IndexError):
                    print("Usage: vol <1|2> <value>")
            elif action == "status":
                st = service.get_status()
                print(f"Running: {st['running']} | Sink: {st['sink_name']} | Recording: {st['recording']}")
                for s in st["slots"]:
                    print(
                        f"  Slot {s['slot']}: {s['source_name']} | Active={s['active']} "
                        f"| Vol={s['volume']:.2f}x | Delay={s['delay_ms']:.0f}ms | RMS={s['rms']:.4f}"
                    )
            else:
                print("Unknown command. Type 'rec', 'set', 'restart', 'vol', 'ls', 'status', 'q', or 'qk'.")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        service.stop(unload_sink=unload_on_exit)


if __name__ == "__main__":
    main()
