import os
import sys
import threading
import subprocess
import atexit
import time
import configparser
import wave
from datetime import datetime
from pathlib import Path
import numpy as np
import sounddevice as sd

# ==========================================
# Configuration Loader & Initializer
# ==========================================
CONFIG_FILE = Path("config/audio.config")

DEFAULT_CONFIG = """[audio]
sample_rate = 48000
block_size = 1024
channels = 2
queue_maxsize = 20
silence_timeout_sec = 0.0
silence_threshold = 0.0001

[pulse_sinks]
output_sink_name = Audio_Bridge_Output
output_sink_description = Audio_Bridge_Output

[pulse_properties]
app_name = Audio_Bridge_Multi
media_name = Audio_Bridge_Multi

[input_devices]
devices = default, skip

[input_mix]
volumes = 1.0, 0.8
delays_ms = 0, 0

[recording]
enabled = false
format = mp3
output_dir = recordings
"""


def ensure_config_exists():
    """Generates the default config/audio.config if absent."""
    if not CONFIG_FILE.is_file():
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write(DEFAULT_CONFIG)
        print(f"[Config] Initialized default configuration at '{CONFIG_FILE}'")


ensure_config_exists()

config = configparser.ConfigParser()
config.read(CONFIG_FILE)


def save_config():
    """Writes in-memory configuration back to disk."""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        config.write(f)
    print(f"[Config] Saved updated settings to '{CONFIG_FILE}'")


SAMPLE_RATE = config.getint("audio", "sample_rate", fallback=48000)
BLOCK_SIZE = config.getint("audio", "block_size", fallback=1024)
CHANNELS = config.getint("audio", "channels", fallback=2)
QUEUE_MAXSIZE = config.getint("audio", "queue_maxsize", fallback=20)
SILENCE_TIMEOUT = config.getfloat("audio", "silence_timeout_sec", fallback=0.0)
SILENCE_THRESHOLD = config.getfloat("audio", "silence_threshold", fallback=0.0001)

OUT_SINK_NAME = config.get("pulse_sinks", "output_sink_name", fallback="Audio_Bridge_Output")
OUT_SINK_DESC = config.get("pulse_sinks", "output_sink_description", fallback="Audio_Bridge_Output")

APP_NAME = config.get("pulse_properties", "app_name", fallback="Audio_Bridge_Multi")
MEDIA_NAME = config.get("pulse_properties", "media_name", fallback="Audio_Bridge_Multi")

REC_ENABLED = config.getboolean("recording", "enabled", fallback=False)
REC_FORMAT = config.get("recording", "format", fallback="mp3").strip().lower()
REC_DIR = Path(config.get("recording", "output_dir", fallback="recordings"))

# Set pulse environment globals
os.environ["PULSE_SINK"] = OUT_SINK_NAME
os.environ["PULSE_PROP_application.name"] = APP_NAME
os.environ["PULSE_PROP_media.name"] = MEDIA_NAME

OUTPUT_MODULE_ID = None


# ==========================================
# Audio Recording Engine (.wav / 320k .mp3)
# ==========================================
class StreamRecorder:
    def __init__(self, sample_rate, channels, output_dir, fmt="mp3"):
        self.sample_rate = sample_rate
        self.channels = channels
        self.output_dir = Path(output_dir)
        self.fmt = fmt.lower() if fmt.lower() in ("wav", "mp3") else "wav"
        self.active = False
        self.lock = threading.Lock()
        self.process = None
        self.wave_file = None
        self.current_filepath = None

    def start(self, override_format=None):
        with self.lock:
            if self.active:
                print(f"[Recorder] Already recording: {self.current_filepath}")
                return

            if override_format:
                self.fmt = override_format.lower()

            self.output_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.current_filepath = self.output_dir / f"session_{timestamp}.{self.fmt}"

            if self.fmt == "mp3":
                ffmpeg_cmd = [
                    "ffmpeg", "-y",
                    "-f", "s16le",
                    "-ar", str(self.sample_rate),
                    "-ac", str(self.channels),
                    "-i", "pipe:0",
                    "-codec:a", "libmp3lame",
                    "-b:a", "320k",
                    str(self.current_filepath)
                ]
                try:
                    self.process = subprocess.Popen(
                        ffmpeg_cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
                except FileNotFoundError:
                    print("[Recorder Warning] ffmpeg is not installed. Falling back to uncompressed .wav.")
                    self.fmt = "wav"
                    self.current_filepath = self.output_dir / f"session_{timestamp}.wav"

            if self.fmt == "wav":
                self.wave_file = wave.open(str(self.current_filepath), "wb")
                self.wave_file.setnchannels(self.channels)
                self.wave_file.setsampwidth(2)  # 16-bit PCM
                self.wave_file.setframerate(self.sample_rate)

            self.active = True
            print(f"\n[Recorder] Started recording ({self.fmt.upper()}): '{self.current_filepath}'")

    def write_frames(self, float_data):
        if not self.active:
            return

        with self.lock:
            clipped = np.clip(float_data, -1.0, 1.0)
            pcm_bytes = (clipped * 32767.0).astype(np.int16).tobytes()

            if self.fmt == "wav" and self.wave_file:
                self.wave_file.writeframes(pcm_bytes)
            elif self.fmt == "mp3" and self.process and self.process.stdin:
                try:
                    self.process.stdin.write(pcm_bytes)
                except (BrokenPipeError, OSError):
                    pass

    def stop(self):
        with self.lock:
            if not self.active:
                return

            self.active = False
            if self.fmt == "wav" and self.wave_file:
                self.wave_file.close()
                self.wave_file = None
            elif self.fmt == "mp3" and self.process:
                if self.process.stdin:
                    self.process.stdin.close()
                self.process.wait()
                self.process = None

            print(f"\n[Recorder] Stopped. Saved to '{self.current_filepath}'")


recorder = StreamRecorder(SAMPLE_RATE, CHANNELS, REC_DIR, fmt=REC_FORMAT)


# ==========================================
# PulseAudio / PipeWire Discovery Helpers
# ==========================================
def run_cmd(cmd, check=True):
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=check)
    return result.stdout.strip()


def get_pulse_default_source():
    try:
        res = subprocess.run(["pactl", "get-default-source"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        return res.stdout.strip()
    except Exception:
        return None


def get_pulse_sources():
    """Scans pactl directly to extract real microphones, headsets, and loopbacks."""
    sources = []
    try:
        raw = subprocess.run(["pactl", "list", "sources"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False).stdout
        current = {}
        for line in raw.splitlines():
            line_str = line.strip()
            if line.startswith("Source #"):
                if current and "name" in current:
                    sources.append(current)
                current = {"index": line.split("#")[1].strip()}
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
    except Exception as e:
        print(f"[Warning] Failed to scan pactl sources: {e}")

    parsed = []
    for s in sources:
        if OUT_SINK_NAME in s.get("name", ""):
            continue
        label = s.get("desc") or s.get("product") or s.get("card") or s.get("name")
        parsed.append({
            "name": s["name"],
            "label": label
        })
    return parsed


def print_pulse_sources_table():
    sources = get_pulse_sources()
    print("\n" + "=" * 80)
    print("Available Microphones & Input Sources (PulseAudio / PipeWire):")
    print("=" * 80)
    for idx, src in enumerate(sources):
        print(f" [{idx:2d}] {src['label']}")
        print(f"      Source ID: {src['name']}")
    print("=" * 80)
    return sources


def resolve_valid_source_name(source_name, available_sources):
    """Strictly matches and resolves input source names."""
    s_clean = str(source_name).strip()

    if s_clean.lower() in ("none", "disabled", "skip", ""):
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

    return None


def get_existing_sink_module_id(sink_name):
    try:
        output = run_cmd(["pactl", "list", "short", "modules"], check=False)
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[1] == "module-null-sink":
                if f"sink_name={sink_name}" in parts[2]:
                    return parts[0]
    except Exception:
        pass
    return None


def setup_pulse_sink():
    global OUTPUT_MODULE_ID
    print(f"\n[PulseAudio] Configuring output null-sink '{OUT_SINK_NAME}'...")
    old_id = get_existing_sink_module_id(OUT_SINK_NAME)
    if old_id:
        subprocess.run(["pactl", "unload-module", old_id], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)

    try:
        OUTPUT_MODULE_ID = run_cmd([
            "pactl", "load-module", "module-null-sink",
            f"sink_name={OUT_SINK_NAME}",
            f'sink_properties=device.description="{OUT_SINK_DESC}"'
        ])
        print(f"[PulseAudio] Sink ready (Module ID: {OUTPUT_MODULE_ID})")
    except subprocess.CalledProcessError as e:
        print(f"[PulseAudio Error] Failed to create output sink: {e.stderr}", file=sys.stderr)
        sys.exit(1)


def cleanup_pulse_sink():
    global OUTPUT_MODULE_ID
    recorder.stop()
    if OUTPUT_MODULE_ID:
        print("\n[PulseAudio] Unloading output sink...")
        subprocess.run(["pactl", "unload-module", OUTPUT_MODULE_ID], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        OUTPUT_MODULE_ID = None


atexit.register(cleanup_pulse_sink)


# ==========================================
# Audio Buffers & Delay Lines
# ==========================================
class DelayedRingBuffer:
    def __init__(self, capacity_frames, channels=2, delay_frames=0, volume=1.0):
        self.capacity = max(capacity_frames, delay_frames + BLOCK_SIZE * 4)
        self.channels = channels
        self.delay_frames = delay_frames
        self.volume = np.float32(volume)
        self.buffer = np.zeros((self.capacity, channels), dtype=np.float32)
        self.write_idx = delay_frames % self.capacity
        self.read_idx = 0
        self.lock = threading.Lock()

    def write(self, data):
        frames = len(data)
        if frames == 0:
            return

        with self.lock:
            in_chans = data.shape[1]
            if in_chans == self.channels:
                src = data
            elif in_chans > self.channels:
                src = data[:, :self.channels]
            else:
                src = np.repeat(data, self.channels, axis=1)

            first = min(frames, self.capacity - self.write_idx)
            self.buffer[self.write_idx:self.write_idx + first] = src[:first]
            second = frames - first
            if second > 0:
                self.buffer[:second] = src[first:]
            self.write_idx = (self.write_idx + frames) % self.capacity

    def read_add(self, outdata):
        frames = len(outdata)
        with self.lock:
            available = (self.write_idx - self.read_idx) % self.capacity
            if available < frames:
                return

            first = min(frames, self.capacity - self.read_idx)
            outdata[:first] += self.buffer[self.read_idx:self.read_idx + first] * self.volume
            second = frames - first
            if second > 0:
                outdata[first:] += self.buffer[:second] * self.volume

            self.read_idx = (self.read_idx + frames) % self.capacity


def get_default_pulse_device():
    devices = sd.query_devices()
    for idx, dev in enumerate(devices):
        name = dev["name"].lower()
        if ("pulse" in name or "pipewire" in name) and dev["max_output_channels"] > 0:
            return idx
    return sd.default.device[1]


# ==========================================
# Input Management
# ==========================================
class PulseInputStream:
    def __init__(self, source_name, volume=1.0, delay_ms=0):
        self.source_name = str(source_name).strip()
        self.volume = float(volume)
        self.delay_ms = float(delay_ms)
        self.stream = None
        self.buffer = None
        self.last_sound_time = time.time()
        self.lock = threading.Lock()
        self.reconfigure(source_name, volume, delay_ms)

    def reconfigure(self, source_name, volume=None, delay_ms=None):
        with self.lock:
            self.stop()
            self.source_name = str(source_name).strip()
            if volume is not None:
                self.volume = float(volume)
            if delay_ms is not None:
                self.delay_ms = float(delay_ms)

            delay_frames = int((self.delay_ms / 1000.0) * SAMPLE_RATE)
            self.buffer = DelayedRingBuffer(
                capacity_frames=BLOCK_SIZE * QUEUE_MAXSIZE,
                channels=CHANNELS,
                delay_frames=delay_frames,
                volume=self.volume
            )

    def _callback(self, indata, frames, time_info, status):
        rms = np.sqrt(np.mean(np.square(indata)))
        if rms > SILENCE_THRESHOLD:
            self.last_sound_time = time.time()

        if self.buffer:
            self.buffer.write(indata)

    def start(self):
        with self.lock:
            self.stop()
            if self.source_name.lower() in ("none", "disabled", "skip", ""):
                print(f"[Input Standby] Device slot set to 'skip'. Feeding silence.")
                return

            pulse_idx = get_default_pulse_device()

            try:
                self.stream = sd.InputStream(
                    device=pulse_idx,
                    samplerate=SAMPLE_RATE,
                    blocksize=BLOCK_SIZE,
                    channels=CHANNELS,
                    dtype="float32",
                    callback=self._callback
                )
                self.stream.start()
                self.last_sound_time = time.time()

                if self.source_name.lower() != "default":
                    time.sleep(0.05)
                    out = subprocess.run(
                        ["pactl", "list", "short", "source-outputs"],
                        stdout=subprocess.PIPE,
                        text=True,
                        check=False
                    ).stdout

                    for line in out.splitlines():
                        parts = line.split("\t")
                        if len(parts) >= 3 and APP_NAME in parts[2]:
                            stream_id = parts[0]
                            subprocess.run(["pactl", "move-source-output", stream_id, self.source_name], check=False)
                            break

                print(f"[Input Active] Bound to '{self.source_name}' (Vol: {self.volume}x, Delay: {self.delay_ms}ms)")
            except Exception as e:
                print(f"[Error] Failed to open source '{self.source_name}': {e}. Feeding silence.")
                self.stop()

    def check_silence_and_recover(self):
        if SILENCE_TIMEOUT <= 0 or self.stream is None:
            return
        if time.time() - self.last_sound_time > SILENCE_TIMEOUT:
            print(f"[Watchdog] Sustained silence on '{self.source_name}'. Resetting stream...")
            self.start()

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None


class StreamMixer:
    def __init__(self, input_managers, pulse_output_idx):
        self.inputs = input_managers
        self.pulse_output_idx = pulse_output_idx
        self.out_stream = None

    def _callback(self, outdata, frames, time_info, status):
        outdata.fill(0)
        for inp in self.inputs:
            if inp.stream is not None and inp.buffer:
                inp.buffer.read_add(outdata)

        if recorder.active:
            recorder.write_frames(outdata)

    def start(self):
        self.out_stream = sd.OutputStream(
            device=self.pulse_output_idx,
            samplerate=SAMPLE_RATE,
            blocksize=BLOCK_SIZE,
            channels=CHANNELS,
            dtype="float32",
            callback=self._callback
        )
        self.out_stream.start()

    def stop(self):
        if self.out_stream:
            self.out_stream.stop()
            self.out_stream.close()


# ==========================================
# Device Pairing & Startup Validation
# ==========================================
def prompt_for_devices(input_managers, allow_skip=True):
    sources = print_pulse_sources_table()

    def get_selection(prompt_text, current_name):
        while True:
            sys.stdout.write(f"{prompt_text} (ID | Enter to skip/none) > ")
            sys.stdout.flush()
            val = sys.stdin.readline().strip()

            if not val or val.lower() in ("skip", "none"):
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

    curr1 = input_managers[0].source_name
    curr2 = input_managers[1].source_name

    print("\nConfigure your audio sources:")
    print("  - Choose a device ID to activate it.")
    print("  - Press Enter on any slot to skip it (supports running only 1 device).\n")

    dev1 = get_selection("Select Device 1 (e.g. Mic)", curr1)
    dev2 = get_selection("Select Device 2 (e.g. Desktop / Loopback)", curr2)

    input_managers[0].reconfigure(dev1)
    input_managers[1].reconfigure(dev2)
    input_managers[0].start()
    input_managers[1].start()

    config.set("input_devices", "devices", f"{dev1}, {dev2}")
    save_config()

    active_count = sum(1 for d in (dev1, dev2) if d != "skip")
    print(f"\n[Bridge] Configuration saved! ({active_count} active device(s))")
    print(f"  - Device 1: {dev1}")
    print(f"  - Device 2: {dev2}")


def validate_devices_on_start(input_managers):
    available_sources = get_pulse_sources()
    invalid_indices = []

    for idx, mgr in enumerate(input_managers):
        resolved = resolve_valid_source_name(mgr.source_name, available_sources)
        if resolved is None:
            invalid_indices.append((idx, mgr.source_name))
        else:
            mgr.source_name = resolved

    if not invalid_indices:
        return

    print("\n" + "!" * 75)
    print("[Alert] The following configured audio device(s) are NOT found:")
    for idx, name in invalid_indices:
        print(f"  - Device {idx + 1}: '{name}'")
    print("!" * 75)

    while True:
        sys.stdout.write("\nOptions:\n  [s]etup devices now\n  [k]eep working ones & skip invalid (feed silence)\nChoice (s/k) [default: k] > ")
        sys.stdout.flush()
        choice = sys.stdin.readline().strip().lower()

        if choice in ("", "k", "skip", "silence"):
            print("[Bridge] Setting invalid device(s) to 'skip'. Feeding silence for those slots.")
            for idx, _ in invalid_indices:
                input_managers[idx].reconfigure("skip")
            break
        elif choice in ("s", "setup", "set"):
            prompt_for_devices(input_managers, allow_skip=True)
            break
        else:
            print("Invalid command. Enter 's' to configure or 'k' to skip and feed silence.")


# ==========================================
# Main Execution Loop
# ==========================================
def main():
    setup_pulse_sink()
    pulse_out_idx = get_default_pulse_device()

    raw_devices = [d.strip() for d in config.get("input_devices", "devices", fallback="default, skip").split(",")]
    while len(raw_devices) < 2:
        raw_devices.append("skip")

    raw_vols = [float(v.strip()) for v in config.get("input_mix", "volumes", fallback="1.0, 0.8").split(",")]
    while len(raw_vols) < 2:
        raw_vols.append(1.0)

    raw_delays = [float(d.strip()) for d in config.get("input_mix", "delays_ms", fallback="0, 0").split(",")]
    while len(raw_delays) < 2:
        raw_delays.append(0.0)

    input_managers = [
        PulseInputStream(raw_devices[0], volume=raw_vols[0], delay_ms=raw_delays[0]),
        PulseInputStream(raw_devices[1], volume=raw_vols[1], delay_ms=raw_delays[1])
    ]

    validate_devices_on_start(input_managers)

    for m in input_managers:
        m.start()

    mixer = StreamMixer(input_managers, pulse_out_idx)
    mixer.start()
    print(f"\n[Bridge] Running -> Null Sink: '{OUT_SINK_NAME}'")

    if REC_ENABLED:
        recorder.start()

    stop_event = threading.Event()

    def watchdog_loop():
        while not stop_event.is_set():
            for m in input_managers:
                m.check_silence_and_recover()
            time.sleep(1.0)

    threading.Thread(target=watchdog_loop, daemon=True).start()

    print("\nCommands:")
    print("  'rec [wav|mp3]' : Start/stop audio recording (toggle with 'rec')")
    print("  'set'           : Reconfigure inputs (press Enter on a slot to skip)")
    print("  'ls'            : Show detected microphones & audio sources")
    print("  'q'             : Exit and clean up")

    while not stop_event.is_set():
        try:
            sys.stdout.write("\nBridge Control > ")
            sys.stdout.flush()
            cmd = sys.stdin.readline().strip()
            if not cmd:
                continue

            if cmd == "q":
                break
            elif cmd.startswith("rec"):
                parts = cmd.split()
                if recorder.active:
                    recorder.stop()
                else:
                    target_fmt = parts[1] if len(parts) > 1 else REC_FORMAT
                    recorder.start(override_format=target_fmt)
            elif cmd == "set":
                prompt_for_devices(input_managers, allow_skip=True)
            elif cmd == "ls":
                print_pulse_sources_table()
            else:
                print("Unknown command. Type 'rec', 'set', 'ls', or 'q'.")
        except (KeyboardInterrupt, EOFError):
            break

    stop_event.set()
    print("\nShutting down bridge...")
    recorder.stop()
    mixer.stop()
    for m in input_managers:
        m.stop()
    cleanup_pulse_sink()
    print("Shutdown complete.")


if __name__ == "__main__":
    main()