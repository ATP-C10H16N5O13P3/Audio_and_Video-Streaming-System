"""Unit tests for core config, logging, audio parsing, and encoder helpers."""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

import audio_stream
import encode
from core.config_manager import atomic_save_ini, load_or_create_ini, parse_csv_floats, parse_csv_list
from core.logging_setup import CallbackLogHandler, configure_logging, get_logger


class TestConfigManager(unittest.TestCase):
    def test_load_or_create_and_atomic_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "sub" / "test.config"
            defaults = {"section": {"a": "1", "b": "hello"}}
            cfg = load_or_create_ini(cfg_path, defaults)
            self.assertTrue(cfg_path.is_file())
            self.assertEqual(cfg.get("section", "a"), "1")

            cfg.set("section", "a", "42")
            atomic_save_ini(cfg_path, cfg)

            reloaded = load_or_create_ini(cfg_path, {"section": {"a": "1", "b": "hello", "c": "new"}})
            self.assertEqual(reloaded.get("section", "a"), "42")
            self.assertEqual(reloaded.get("section", "c"), "new")

    def test_csv_parsers(self) -> None:
        self.assertEqual(parse_csv_list("mic1", 2, "skip"), ["mic1", "skip"])
        self.assertEqual(parse_csv_floats("1.5, bad", 3, 1.0), [1.5, 1.0, 1.0])


class TestLoggingBus(unittest.TestCase):
    def test_callback_handler_dispatch_and_replay(self) -> None:
        handler = CallbackLogHandler(max_entries=10)
        test_logger = logging.getLogger("test.avstream.unit")
        test_logger.handlers.clear()
        test_logger.addHandler(handler)
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False

        test_logger.info("first message")
        received = []
        handler.subscribe(received.append, replay=True)
        test_logger.warning("second message")

        self.assertEqual(len(received), 2)
        self.assertEqual(received[0].message, "first message")
        self.assertEqual(received[1].level, "WARNING")


class TestAudioHelpers(unittest.TestCase):
    def test_parse_pactl_sources_and_resolve(self) -> None:
        sample = """
Source #42
\tState: RUNNING
\tName: alsa_input.usb-Test_Mic-00.analog-mono
\tDescription: USB Test Microphone
\tProperties:
\t\tdevice.product.name = "USB Test Microphone"

Source #99
\tState: IDLE
\tName: Audio_Bridge_Output.monitor
\tDescription: Monitor of Audio_Bridge_Output
"""
        sources = audio_stream.parse_pactl_sources(sample, exclude_sink_name="Audio_Bridge_Output")
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["name"], "alsa_input.usb-Test_Mic-00.analog-mono")
        self.assertEqual(sources[0]["label"], "USB Test Microphone")

        # Exact match
        self.assertEqual(
            audio_stream.resolve_valid_source_name("alsa_input.usb-Test_Mic-00.analog-mono", sources),
            "alsa_input.usb-Test_Mic-00.analog-mono",
        )
        # Fallback by label (e.g., USB mic replugged with a new ALSA suffix)
        self.assertEqual(
            audio_stream.resolve_valid_source_name(
                "alsa_input.usb-Old_ID-00.analog-mono",
                sources,
                fallback_label="USB Test Microphone",
            ),
            "alsa_input.usb-Test_Mic-00.analog-mono",
        )
        # Skip token
        self.assertEqual(audio_stream.resolve_valid_source_name("skip", sources), "skip")

    @unittest.skipUnless(audio_stream.np is not None, "numpy not installed")
    def test_delayed_ring_buffer_and_volume(self) -> None:
        np = audio_stream.np
        buf = audio_stream.DelayedRingBuffer(capacity_frames=4096, channels=2, delay_frames=0, volume=0.5, block_size=256)
        mono_in = np.ones((256, 1), dtype=np.float32) * 0.4
        buf.write(mono_in)
        out = np.zeros((256, 2), dtype=np.float32)
        buf.read_add(out)
        self.assertTrue(np.allclose(out, 0.2, atol=1e-5))

        # Live volume update + reset
        buf.set_volume(2.0)
        buf.reset()
        buf.write(mono_in)
        out2 = np.zeros((256, 2), dtype=np.float32)
        buf.read_add(out2)
        self.assertTrue(np.allclose(out2, 0.8, atol=1e-5))

    @unittest.skipUnless(audio_stream.np is not None, "numpy not installed")
    def test_stream_recorder_wav_nonblocking(self) -> None:
        np = audio_stream.np
        with tempfile.TemporaryDirectory() as tmp:
            rec = audio_stream.StreamRecorder(sample_rate=48000, channels=2, output_dir=tmp, fmt="wav")
            path = rec.start()
            rec.enqueue_frames(np.zeros((1024, 2), dtype=np.float32))
            saved = rec.stop()
            self.assertEqual(saved, path)
            self.assertTrue(path.is_file())
            self.assertGreater(path.stat().st_size, 44)


class TestEncodeHelpers(unittest.TestCase):
    def test_parse_timestamps_monotonic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ts_path = Path(tmp) / "timestamps.txt"
            ts_path.write_text("100.000\n100.016\n100.016\n100.050\n", encoding="utf-8")
            norm, dur = encode.parse_timestamps(ts_path)
            self.assertEqual(len(norm), 4)
            self.assertAlmostEqual(dur, 0.050, places=4)
            # Ensure strictly increasing timestamps
            for i in range(1, len(norm)):
                self.assertGreater(norm[i], norm[i - 1])

    def test_extract_raw_mjpeg_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mjpeg = Path(tmp) / "video.mjpeg"
            frame1 = b"\xff\xd8FRAME_ONE\xff\xd9"
            frame2 = b"\xff\xd8FRAME_TWO\xff\xd9"
            mjpeg.write_bytes(b"junk" + frame1 + b"mid" + frame2 + b"\xff\xd8incomplete")
            extracted = list(encode.extract_raw_mjpeg_frames(mjpeg))
            self.assertEqual(extracted, [frame1, frame2])

    def test_list_capture_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid = root / "capture_20261126_000001"
            valid.mkdir()
            (valid / "video.mjpeg").write_bytes(b"")
            (valid / "timestamps.txt").write_text("", encoding="utf-8")

            invalid = root / "not_a_capture"
            invalid.mkdir()

            found = encode.list_capture_directories(root)
            self.assertEqual(found, [valid])


class TestVideoSessionRecording(unittest.TestCase):
    def test_video_recording_off_by_default_and_toggleable(self) -> None:
        import configparser
        import video_stream

        with tempfile.TemporaryDirectory() as tmp:
            cfg = configparser.ConfigParser()
            cfg.read_dict(video_stream.DEFAULT_VIDEO_CONFIG)
            cfg.set("recording", "output_base_dir", tmp)

            sess = video_stream.VideoCaptureSession(target_bus=0, target_dev=0, config=cfg)
            self.assertFalse(sess.is_recording)
            self.assertFalse(sess.stats.recording)

            rec_dir = sess.start_recording()
            self.assertTrue(sess.is_recording)
            self.assertTrue(Path(rec_dir).is_dir())
            self.assertTrue((Path(rec_dir) / "video.mjpeg").is_file())
            self.assertTrue((Path(rec_dir) / "timestamps.txt").is_file())

            stopped_dir = sess.stop_recording()
            self.assertEqual(stopped_dir, rec_dir)
            self.assertFalse(sess.is_recording)

    def test_stream_delay_stacks_on_audio_and_video(self) -> None:
        import configparser
        import video_stream

        with tempfile.TemporaryDirectory() as tmp:
            # Audio: slot delay + stream delay
            acfg = Path(tmp) / "audio.config"
            svc = audio_stream.AudioBridgeService(config_path=acfg)
            svc.input_managers[0].reconfigure(delay_ms=250.0)
            svc.set_stream_delay(2.5)
            self.assertAlmostEqual(svc.input_managers[0].effective_delay_ms, 2750.0, places=2)

            # Video: video delay + stream delay + standby toggle
            vcfg = configparser.ConfigParser()
            vcfg.read_dict(video_stream.DEFAULT_VIDEO_CONFIG)
            sess = video_stream.VideoCaptureSession(target_bus=0, target_dev=0, config=vcfg)
            sess.set_delay(1.5)
            sess.set_stream_delay(3.0)
            self.assertAlmostEqual(sess.effective_delay_sec, 4.5, places=2)
            self.assertTrue(sess.set_show_standby(True))
            self.assertTrue(sess.stats.showing_standby)
            if video_stream.cv2 is not None:
                ph = video_stream.make_placeholder_frame("Technical Difficulties")
                self.assertIsNotNone(ph)
                self.assertEqual(ph.shape, (720, 1280, 3))


if __name__ == "__main__":
    unittest.main()
