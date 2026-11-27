#!/usr/bin/env python3
"""
[DEPRECATED] Combined Audio + Video Streaming CLI (`deprecated/stream_cli.py`).
Superseded by the PyQt5 GUI (`app.py`), kept in `deprecated/` for legacy terminal workflows.
- Manages both PulseAudio/PipeWire Audio Bridge and V4L2 Delayed Video Monitor from one terminal.
- Supports setting a camera disconnect picture (`--disconnect-image` / `disconnect-img <path|clear>`).
- Encoding remains separate via `encode.py`.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional

# Ensure repository root is importable when invoked from deprecated/
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.config_manager import load_or_create_ini
from core.logging_setup import configure_logging, get_logger

logger = get_logger("cli")


def _prepare_qt_env() -> None:
    vcfg = load_or_create_ini("config/video.config", {"display": {"qt_logging_rules": "qt.qpa.wayland*=false;*.debug=false"}})
    os.environ.setdefault(
        "QT_LOGGING_RULES",
        vcfg.get("display", "qt_logging_rules", fallback="qt.qpa.wayland*=false;*.debug=false"),
    )
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "wayland"


def _select_camera_from_config(video_stream_mod: Any, vcfg: Any) -> Optional[Dict[str, Any]]:
    cameras = video_stream_mod.get_available_cameras()
    if not cameras:
        return None
    saved_name = vcfg.get("camera", "name", fallback="").strip().lower()
    if saved_name:
        for cam in cameras:
            if saved_name in cam["name"].lower():
                return cam
    return cameras[0]


def print_help() -> None:
    print("\nCombined Audio + Video CLI Commands (deprecated — prefer `app.py`):")
    print("  start                         : Start both Audio Bridge & Video Monitor (preview only)")
    print("  stop                          : Stop both Audio Bridge & Video Monitor")
    print("  audio start | stop            : Control Audio Bridge individually")
    print("  video start | stop            : Control Video Monitor individually (preview only)")
    print("  rec [all|audio|video] [fmt]   : Toggle recording (default 'rec' starts/stops BOTH A+V)")
    print("  restart [1|2|all|hard]        : Restart microphone/input slot (default: 1)")
    print("  cam [select|reconnect]        : Select V4L2 camera or force camera reconnect")
    print("  disconnect-img <path|clear>   : Set or clear picture shown when camera disconnects")
    print("  delay <seconds>               : Set live video monitor delay (e.g. delay 1.5)")
    print("  vol <1|2> <value>             : Set live audio slot volume (e.g. vol 1 1.2)")
    print("  set                           : Interactive audio input slot setup")
    print("  ls                            : List PulseAudio/PipeWire sources & V4L2 cameras")
    print("  status                        : Show combined Audio, Video & Recording status")
    print("  help                          : Show this command list")
    print("  q / qk                        : Exit (q = unload sink, qk = preserve sink)")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="[Deprecated] Combined Audio Bridge + V4L2 Delayed Video Monitor CLI (encoding is separate via encode.py)"
    )
    parser.add_argument("--no-audio", action="store_true", help="Do not auto-start Audio Bridge on launch")
    parser.add_argument("--no-video", action="store_true", help="Do not auto-start Video Monitor on launch")
    parser.add_argument("--audio-only", action="store_true", help="Run headless audio-only mode without initializing Qt")
    parser.add_argument("--record", action="store_true", help="Immediately start recording both audio and video on launch")
    parser.add_argument(
        "--disconnect-image",
        default=None,
        help="Path to image displayed when camera disconnects (e.g. technical_difficulties.png)",
    )
    args = parser.parse_args()

    configure_logging()

    use_qt = not args.audio_only
    QtCore = None
    QtWidgets = None
    qt_app = None

    if use_qt:
        _prepare_qt_env()
        try:
            from PyQt5 import QtCore as _QtCore, QtWidgets as _QtWidgets

            QtCore = _QtCore
            QtWidgets = _QtWidgets
            pyqt_plugins = QtCore.QLibraryInfo.location(QtCore.QLibraryInfo.PluginsPath)
            if pyqt_plugins and os.path.isdir(pyqt_plugins):
                os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = pyqt_plugins
            qt_app = QtWidgets.QApplication(sys.argv)
            qt_app.setQuitOnLastWindowClosed(False)
        except ImportError:
            logger.warning("PyQt5 not installed; running in audio-only CLI mode.")
            use_qt = False

    import audio_stream
    import video_stream

    audio_service = audio_stream.AudioBridgeService()
    video_config = video_stream.load_or_create_config()

    if args.disconnect_image is not None:
        video_config.set("display", "disconnect_image", args.disconnect_image.strip())
        video_stream.save_video_config(video_config)

    state: Dict[str, Any] = {
        "video_session": None,
        "video_window": None,
        "selected_cam": _select_camera_from_config(video_stream, video_config),
        "disconnect_image": video_config.get("display", "disconnect_image", fallback="").strip(),
        "unload_on_exit": True,
        "stop_event": threading.Event(),
    }

    # --- Video lifecycle (must run on Qt main thread when Qt is active) ---
    def _start_video_on_main(start_recording: bool = False) -> None:
        if not use_qt or qt_app is None:
            logger.warning("Video monitor unavailable in --audio-only / no-PyQt5 mode.")
            return
        sess = state["video_session"]
        if sess is not None and sess.is_running:
            if start_recording and not sess.is_recording:
                sess.start_recording()
            return

        cam = state["selected_cam"] or _select_camera_from_config(video_stream, video_config)
        if not cam:
            logger.error("No USB V4L2 cameras detected.")
            return
        state["selected_cam"] = cam

        def _on_win_close() -> None:
            _stop_video_on_main()

        win = video_stream.create_video_window(video_config, session=None, on_close=_on_win_close)
        sess = video_stream.VideoCaptureSession(
            target_bus=cam["bus"],
            target_dev=cam["dev"],
            config=video_config,
            record=start_recording,
            on_frame=win.push_frame,
            disconnect_image_path=state["disconnect_image"],
        )
        win.session = sess
        state["video_window"] = win
        state["video_session"] = sess

        win.show()
        if video_config.getboolean("display", "start_fullscreen", fallback=False):
            win.showFullScreen()
        sess.start()

    def _stop_video_on_main() -> None:
        sess = state["video_session"]
        state["video_session"] = None
        if sess is not None:
            sess.stop()
        win = state["video_window"]
        state["video_window"] = None
        if win is not None:
            win._on_close = None
            win.close()

    def _quit_on_main() -> None:
        _stop_video_on_main()
        audio_service.stop(unload_sink=state["unload_on_exit"])
        if qt_app is not None:
            qt_app.quit()

    dispatcher = None
    if use_qt and QtCore is not None:

        class _Dispatcher(QtCore.QObject):
            start_video_sig = QtCore.pyqtSignal(bool)
            stop_video_sig = QtCore.pyqtSignal()
            quit_sig = QtCore.pyqtSignal()

        dispatcher = _Dispatcher()
        dispatcher.start_video_sig.connect(_start_video_on_main)
        dispatcher.stop_video_sig.connect(_stop_video_on_main)
        dispatcher.quit_sig.connect(_quit_on_main)

    def start_video(start_recording: bool = False) -> None:
        if dispatcher is not None:
            dispatcher.start_video_sig.emit(start_recording)

    def stop_video() -> None:
        if dispatcher is not None:
            dispatcher.stop_video_sig.emit()

    def start_audio() -> None:
        if not audio_service.is_running:
            try:
                audio_service.start(auto_skip_invalid=True)
            except Exception as exc:
                logger.error("Failed to start Audio Bridge: %s", exc)

    def stop_audio() -> None:
        if audio_service.is_running:
            audio_service.stop(unload_sink=True)

    def toggle_record(target: str = "all", fmt: Optional[str] = None) -> None:
        sess = state["video_session"]
        a_rec = audio_service.recorder.active
        v_rec = sess is not None and sess.is_recording

        if target == "audio":
            if a_rec:
                audio_service.recorder.stop()
            else:
                start_audio()
                audio_service.recorder.start(override_format=fmt or audio_service.settings.rec_format)
            return

        if target == "video":
            if v_rec and sess is not None:
                sess.stop_recording()
            else:
                start_video(start_recording=True)
            return

        if a_rec or v_rec:
            if a_rec:
                audio_service.recorder.stop()
            if v_rec and sess is not None:
                sess.stop_recording()
        else:
            logger.info("Starting synchronized Audio + Video recording...")
            start_audio()
            audio_service.recorder.start(override_format=fmt or audio_service.settings.rec_format)
            if use_qt:
                start_video(start_recording=True)

    def show_status() -> None:
        ast = audio_service.get_status()
        print(f"\n[Audio] Running={ast['running']} | Sink={ast['sink_name']} | Recording={ast['recording']}")
        for s in ast["slots"]:
            print(
                f"  Slot {s['slot']}: {s['source_name']} | Active={s['active']} "
                f"| Vol={s['volume']:.2f}x | Delay={s['delay_ms']:.0f}ms | RMS={s['rms']:.4f}"
            )
        sess = state["video_session"]
        disc_img = state["disconnect_image"] or "(default placeholder)"
        if sess is not None and sess.is_running:
            vst = sess.stats
            print(
                f"[Video] Running=True | Connected={vst.connected} | {vst.width}x{vst.height} "
                f"| Delay={vst.effective_delay_sec:.1f}s (real {vst.actual_delay_sec:.2f}s) "
                f"| Recording={vst.recording} ({vst.file_size_mb:.1f}MB) | DisconnectImg={disc_img}"
            )
        else:
            cam_name = state["selected_cam"]["name"] if state["selected_cam"] else "None"
            print(f"[Video] Running=False | Selected Camera={cam_name} | DisconnectImg={disc_img}")

    def list_all_devices() -> None:
        audio_stream.print_pulse_sources_table(audio_service.list_sources())
        cams = video_stream.get_available_cameras()
        print("\nDetected USB V4L2 Cameras:")
        if not cams:
            print("  (none)")
        for idx, c in enumerate(cams):
            print(f"  [{idx}] '{c['name']}' (Bus {c['bus']:03d}, Dev {c['dev']:03d}, Port {c['devpath']}) -> {c['node']}")

    def select_camera_interactive() -> None:
        cams = video_stream.get_available_cameras()
        if not cams:
            print("[!] No USB V4L2 cameras detected.")
            return
        for idx, c in enumerate(cams):
            print(f"  [{idx}] '{c['name']}' (Bus {c['bus']:03d}, Dev {c['dev']:03d}) -> {c['node']}")
        sys.stdout.write(f"Select camera [0-{len(cams) - 1}] > ")
        sys.stdout.flush()
        val = sys.stdin.readline().strip()
        try:
            idx = int(val)
            if 0 <= idx < len(cams):
                cam = cams[idx]
                state["selected_cam"] = cam
                video_config.set("camera", "name", cam["name"])
                video_config.set("camera", "bus", str(cam["bus"]))
                video_config.set("camera", "device", str(cam["dev"]))
                video_stream.save_video_config(video_config)
                print(f"[+] Selected camera: '{cam['name']}'")
                return
        except ValueError:
            pass
        print("[!] Invalid selection.")

    def repl_loop() -> None:
        print_help()
        while not state["stop_event"].is_set():
            try:
                sys.stdout.write("\nAV Stream > ")
                sys.stdout.flush()
                line = sys.stdin.readline()
                if not line:
                    break
                cmd = line.strip()
                if not cmd:
                    continue

                parts = cmd.split()
                act = parts[0].lower()

                if act in ("q", "quit", "exit"):
                    state["unload_on_exit"] = True
                    break
                elif act == "qk":
                    state["unload_on_exit"] = False
                    break
                elif act == "help":
                    print_help()
                elif act == "start":
                    start_audio()
                    if use_qt:
                        start_video(start_recording=False)
                elif act == "stop":
                    stop_video()
                    stop_audio()
                elif act == "audio" and len(parts) >= 2:
                    if parts[1].lower() == "start":
                        start_audio()
                    elif parts[1].lower() == "stop":
                        stop_audio()
                    else:
                        print("Usage: audio start | stop")
                elif act == "video" and len(parts) >= 2:
                    if parts[1].lower() == "start":
                        start_video(start_recording=False)
                    elif parts[1].lower() == "stop":
                        stop_video()
                    else:
                        print("Usage: video start | stop")
                elif act == "rec":
                    target = "all"
                    fmt = None
                    if len(parts) >= 2:
                        if parts[1].lower() in ("all", "audio", "video"):
                            target = parts[1].lower()
                            if len(parts) >= 3:
                                fmt = parts[2].lower()
                        else:
                            fmt = parts[1].lower()
                    toggle_record(target=target, fmt=fmt)
                elif act == "restart":
                    target = parts[1].lower() if len(parts) > 1 else "1"
                    if target == "hard":
                        audio_service.hard_restart()
                    elif target == "all":
                        audio_service.restart_all_inputs()
                    elif target in ("1", "2"):
                        audio_service.restart_input(int(target) - 1)
                    else:
                        print("Usage: restart [1|2|all|hard]")
                elif act == "disconnect-img":
                    raw_arg = cmd[len(parts[0]) :].strip()
                    if not raw_arg:
                        print(f"Current disconnect picture: {state['disconnect_image'] or '(default placeholder)'}")
                    else:
                        new_path = "" if raw_arg.lower() in ("clear", "none") else raw_arg
                        state["disconnect_image"] = new_path
                        video_config.set("display", "disconnect_image", new_path)
                        video_stream.save_video_config(video_config)
                        sess = state["video_session"]
                        if sess is not None:
                            sess.set_disconnect_image(new_path)
                        print(f"[+] Disconnect picture set to: {new_path or '(default placeholder)'}")
                elif act == "cam":
                    sub = parts[1].lower() if len(parts) > 1 else "select"
                    if sub == "reconnect":
                        sess = state["video_session"]
                        if sess is not None:
                            sess.request_reconnect()
                        else:
                            print("[!] Video monitor is not running.")
                    else:
                        select_camera_interactive()
                elif act == "delay" and len(parts) == 2:
                    try:
                        val = float(parts[1])
                        sess = state["video_session"]
                        if sess is not None:
                            new_d = sess.set_delay(val)
                            print(f"[+] Video delay set to {new_d:.1f}s")
                        else:
                            print("[!] Video monitor is not running.")
                    except ValueError:
                        print("Usage: delay <seconds>")
                elif act == "vol" and len(parts) == 3:
                    try:
                        slot = int(parts[1]) - 1
                        vol = float(parts[2])
                        audio_service.configure_slot(slot, volume=vol, save=True)
                    except (ValueError, IndexError):
                        print("Usage: vol <1|2> <value>")
                elif act == "set":
                    audio_stream._prompt_for_devices(audio_service)
                elif act == "ls":
                    list_all_devices()
                elif act == "status":
                    show_status()
                else:
                    print("Unknown command. Type 'help' for a list of commands.")
            except (KeyboardInterrupt, EOFError):
                break

        state["stop_event"].set()
        if dispatcher is not None:
            dispatcher.quit_sig.emit()

    if not args.no_audio or args.record:
        start_audio()
    if use_qt and (not args.no_video or args.record):
        _start_video_on_main(start_recording=args.record)
    if args.record:
        audio_service.recorder.start(override_format=audio_service.settings.rec_format)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        state["stop_event"].set()
        if dispatcher is not None:
            dispatcher.quit_sig.emit()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    if use_qt and qt_app is not None and QtCore is not None:
        cli_thread = threading.Thread(target=repl_loop, name="CombinedCLILoop", daemon=True)
        cli_thread.start()
        sig_timer = QtCore.QTimer()
        sig_timer.timeout.connect(lambda: None)
        sig_timer.start(200)
        rc = qt_app.exec_()
        _stop_video_on_main()
        audio_service.stop(unload_sink=state["unload_on_exit"])
        return rc

    try:
        repl_loop()
    finally:
        audio_service.stop(unload_sink=state["unload_on_exit"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
