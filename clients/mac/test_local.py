"""Run with python3 -m unittest discover -s clients/mac. No hardware required."""
import importlib.util
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from local_whisper import RecognitionError, Whisper


def load_client():
    spec = importlib.util.spec_from_file_location("client", Path(__file__).with_name("voice_type.py"))
    client = importlib.util.module_from_spec(spec)
    with patch.dict("sys.modules", {name: Mock() for name in
                                    ("overlay", "pyaudio", "pynput", "pynput.keyboard",
                                     "ApplicationServices", "Quartz")}):
        spec.loader.exec_module(client)
    client._log = Mock()
    client.pyaudio.PyAudio.return_value.get_default_input_device_info.return_value = {"index": 1}
    client.overlay.DONE_MESSAGE = "Готово, вставляй текст"
    client.copy_text = Mock()
    client.notify = Mock()
    client.beep = Mock()
    client.engine = Mock()
    return client


class DictationTests(unittest.TestCase):
    def setUp(self):
        self.client = load_client()
        self.audio = b"\x00\x10" * 16000

    def test_silence_and_short_press(self):
        c = self.client
        for data in (b"", self.audio[:200], bytes(32000)):
            c.recognize_and_copy(data)
        c.engine.recognize.assert_not_called()
        c.copy_text.assert_not_called()

    def test_copy_only_text_without_logging_it(self):
        c = self.client
        c.engine.recognize.return_value = "Секретная фраза"
        c.recognize_and_copy(self.audio)
        c.engine.recognize.assert_called_once_with(self.audio)
        c.copy_text.assert_called_once_with("Секретная фраза")
        self.assertNotIn("Секретная", str(c._log.call_args_list))

    def test_errors_leave_clipboard_alone(self):
        c = self.client
        c.engine.recognize.side_effect = ["", RecognitionError("Ошибка Whisper")]
        for _ in range(2):
            c.recognize_and_copy(self.audio)
        c.copy_text.assert_not_called()
        self.assertEqual(c.overlay.show_error.call_count, 2)

    def test_clipboard_failure(self):
        c = self.client
        c.engine.recognize.return_value = "Текст"
        c.copy_text.side_effect = RuntimeError
        c.recognize_and_copy(self.audio)
        c.overlay.show_done.assert_not_called()
        c.overlay.show_error.assert_called_with("Ошибка копирования")

    def test_paste_only_into_original_field(self):
        c = self.client
        target = (42, "window", "field")
        c.focused_target = Mock(return_value=target)
        c.engine.recognize.return_value = "Текст"
        c.recognize_and_copy(self.audio, target)
        c.copy_text.assert_called_once_with("Текст")
        self.assertEqual([x.args for x in c.Quartz.CGEventCreateKeyboardEvent.call_args_list],
                         [(None, 9, True), (None, 9, False)])
        self.assertEqual([x.args[0] for x in c.Quartz.CGEventPostToPid.call_args_list], [42, 42])
        c.overlay.show_done.assert_called_with("✓  Готово")

    def test_changed_focus_only_copies(self):
        c = self.client
        c.overlay.DONE_MESSAGE = "Готово, вставляй текст"
        c.engine.recognize.return_value = "Текст"
        for current in (None, (43, 1, 2), (42, 3, 2), (42, 1, 4)):
            c.focused_target = Mock(return_value=current)
            c.recognize_and_copy(self.audio, (42, 1, 2))
        c.Quartz.CGEventPostToPid.assert_not_called()
        self.assertEqual(c.copy_text.call_count, 4)
        c.overlay.show_done.assert_called_with("✓  Готово, вставляй текст")

    def test_password_field_is_skipped(self):
        c = self.client
        c.overlay.front_application.return_value = (42, "com.openai.codex")
        c._attribute = Mock(side_effect=["window", "field", "AXSecureTextField"])
        self.assertIsNone(c.focused_target())

    def test_codex_window_fallback_cancelled_by_input(self):
        c = self.client
        c.overlay.front_application.return_value = (42, "com.openai.codex")
        c._attribute = Mock(side_effect=["window", None] * 4)
        c.Quartz.CGEventSourceCounterForEventType.side_effect = [1, 2, 3, 4] * 2 + [1, 3, 3, 4]
        target = c.focused_target()
        self.assertTrue(c.paste_if_unchanged(target))
        self.assertFalse(c.paste_if_unchanged(target))
        c.overlay.front_application.return_value = (42, "other")
        self.assertIsNone(c.focused_target())

    def test_reentry_during_recognition(self):
        c = self.client
        c.start_recording()
        c.audio_frames.append(self.audio)
        def recognize(pcm):
            c.start_recording()
            self.assertFalse(c.recording)
            return "Да"
        c.engine.recognize.side_effect = recognize
        c.stop_and_transcribe()
        self.assertFalse(c.busy)
        self.assertFalse(c.audio_frames)
        c.pyaudio.PyAudio.return_value.open.assert_called_once()

    def test_microphone_recovers_from_portaudio_internal_error(self):
        c = self.client
        stale, fresh = Mock(), Mock()
        stale.get_default_input_device_info.return_value = {"index": 1}
        stale.open.side_effect = OSError(-9986, "Internal PortAudio error")
        fresh.get_default_input_device_info.return_value = {"index": 3}
        c.pyaudio.PyAudio.side_effect = [stale, fresh]
        c.start_recording()
        stale.terminate.assert_called_once()
        self.assertTrue(c.recording)
        self.assertEqual(fresh.open.call_args.kwargs["input_device_index"], 3)
        c.stop_and_transcribe()
        fresh.terminate.assert_called_once()
        c.overlay.show_error.assert_called_once_with("Слишком коротко")

    def test_default_microphone_is_refreshed_each_time(self):
        c = self.client
        first, second = Mock(), Mock()
        c.pyaudio.PyAudio.side_effect = [first, second]
        for index, backend in [(1, first), (3, second)]:
            backend.get_default_input_device_info.return_value = {"index": index}
            c.start_recording()
            self.assertEqual(backend.open.call_args.kwargs["input_device_index"], index)
            c.stop_and_transcribe()
            backend.terminate.assert_called_once()

    def test_stalled_microphone_stop_still_recognizes_and_restarts(self):
        c = self.client
        c.start_recording()
        c.audio_frames.append(self.audio)
        c.engine.recognize.return_value = "Текст"
        release = threading.Event()
        closed = threading.Event()
        c.stream.stop_stream.side_effect = lambda: release.wait(5)
        c.stream.close.side_effect = closed.set
        c.AUDIO_STOP_TIMEOUT = 0.01
        with patch.object(c.os, "execv", side_effect=SystemExit) as restart:
            try:
                with self.assertRaises(SystemExit):
                    c.stop_and_transcribe()
                c.engine.recognize.assert_called_once_with(self.audio)
                c.copy_text.assert_called_once_with("Текст")
                restart.assert_called_once()
            finally:
                release.set()
                self.assertTrue(closed.wait(1))

    def test_cancel_restarts_without_recognition(self):
        c = self.client
        c.start_recording()
        with patch.object(c, "restart_client") as restart:
            c.cancel_recording()
            restart.assert_called_once()
        c.engine.recognize.assert_not_called()
        c.copy_text.assert_not_called()

    def test_unavailable_input_stops_after_one_retry(self):
        c = self.client
        backend = c.pyaudio.PyAudio.return_value
        backend.get_default_input_device_info.side_effect = OSError(-9996, "No input")
        c.start_recording()
        self.assertEqual(backend.terminate.call_count, 2)
        self.assertFalse(c.recording)
        self.assertIsNone(c.pa)
        c.overlay.show_error.assert_called_once_with("Микрофон недоступен")
        c.copy_text.assert_not_called()

    def test_missing_model(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RecognitionError, "Нет модели"):
                Whisper(Mock(), Path(directory)).recognize(self.audio)

    def test_worker_failure_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ggml-large-v3-turbo.bin").touch()
            worker = root / "whisper-worker"
            worker.write_text("#!/bin/sh\nexit 2\n")
            worker.chmod(0o700)
            engine = Whisper(Mock(), root)
            with self.assertRaisesRegex(RecognitionError, "GPU"):
                engine.recognize()
            worker.write_text("#!/bin/sh\nexit 3\n")
            with self.assertRaisesRegex(RecognitionError, "модели"):
                engine.recognize()
