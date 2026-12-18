"""
Voice-Type Mac Client
Правый Command -> запись -> транскрибация -> буфер и вставка в исходное поле.

Главный поток занят AppKit (overlay), клавиатура и распознавание — в фоновых потоках.
Запуск с флагом --demo прокручивает все состояния пилюли без микрофона.
"""

import array
import math
import os
import subprocess
import sys
import threading
import time
from local_whisper import Whisper, RecognitionError

try:
    import ApplicationServices as AX
    import Quartz
    import pyaudio
    from pynput import keyboard
    from pynput.keyboard import Key
    import overlay
except ImportError as e:
    print(f"Не хватает зависимости: {e}")
    print("pip install pyaudio pynput pyobjc-framework-Cocoa")
    sys.exit(1)

def _log(message):
    """print + дублирование в файл: applet-обёртка буферизует stdout."""
    print(message)
    try:
        with open("/tmp/voicetype.log", "a") as f:
            f.write(message + "\n")
    except OSError:
        pass


engine = Whisper(_log)
busy = False
attempt = 0


def preload():
    try:
        engine.recognize()
    except RecognitionError as error:
        _log(str(error))
        overlay.show_error(str(error))


TRIGGER_KEY = Key.cmd_r

RATE, CHANNELS, CHUNK = 16000, 1, 1024
FORMAT = pyaudio.paInt16
AUDIO_STOP_TIMEOUT = 2.0

# Нормализация громкости для волны: окно -60..0 dB -> 0..1 (как у VoiceInk)
DB_FLOOR = -60.0
LEVEL_SMOOTHING = 0.4  # EMA: чем меньше, тем плавнее волна

recording = False
recording_target = None
audio_frames = []
pa = None
stream = None
_smoothed_level = 0.0
_lock = threading.Lock()


def beep(sound_name="Tink"):
    subprocess.Popen(
        ["afplay", f"/System/Library/Sounds/{sound_name}.aiff"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )


def notify(title, text):
    subprocess.run([
        "osascript", "-e",
        f'display notification "{text}" with title "{title}"'
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _chunk_level(data):
    """RMS куска аудио -> 0..1 для высоты волны."""
    samples = array.array("h", data)
    if not samples:
        return 0.0
    rms = math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0
    if rms <= 0:
        return 0.0
    db = 20 * math.log10(rms)
    norm = max(0.0, min(1.0, (db - DB_FLOOR) / -DB_FLOOR))
    return norm ** 0.7  # растянуть тихие уровни, чтобы волна была живой


def _audio_callback(data, frame_count, time_info, status):
    global _smoothed_level
    if not recording:
        return (None, pyaudio.paContinue)
    audio_frames.append(data)
    level = _chunk_level(data)
    _smoothed_level += LEVEL_SMOOTHING * (level - _smoothed_level)
    overlay.set_level(_smoothed_level)
    return (None, pyaudio.paContinue)


def _attribute(element, name):
    status, value = AX.AXUIElementCopyAttributeValue(element, name, None)
    return value if status == 0 else None


def focused_target():
    """Keep only AX references, never the contents of the field."""
    try:
        if not AX.AXIsProcessTrusted():
            return None
        system = AX.AXUIElementCreateSystemWide()
        AX.AXUIElementSetMessagingTimeout(system, 0.15)
        front = overlay.front_application()
        if not front:
            return None
        pid, bundle = front
        if pid <= 0:
            return None
        app = AX.AXUIElementCreateApplication(pid)
        window = _attribute(app, "AXFocusedWindow")
        field = _attribute(app, "AXFocusedUIElement")
        if window is None:
            return None
        if field is not None and _attribute(field, "AXSubrole") == "AXSecureTextField":
            return None
        role = _attribute(field, "AXRole") if field is not None else None
        if bundle == "com.openai.codex" and role in (None, "AXGroup", "AXWebArea", "AXWindow"):
            # Codex sometimes exposes only the window. Any click or key press
            # invalidates this fallback. Right Cmd emits flagsChanged, not keyDown.
            counts = tuple(Quartz.CGEventSourceCounterForEventType(
                Quartz.kCGEventSourceStateCombinedSessionState, kind
            ) for kind in (Quartz.kCGEventKeyDown, Quartz.kCGEventLeftMouseDown,
                           Quartz.kCGEventRightMouseDown, Quartz.kCGEventOtherMouseDown))
            return pid, window, counts
        if not role:
            return None
        if role not in ("AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"):
            if _attribute(field, "AXSelectedTextRange") is None:
                return None
        return pid, window, field
    except Exception as error:
        _log(f"#{attempt} focus={type(error).__name__}")
        return None


def paste_if_unchanged(target):
    """Send only Cmd+V to the original process, never to the global event tap."""
    if target is None:
        return False
    try:
        if focused_target() != target:
            return False
        events = [Quartz.CGEventCreateKeyboardEvent(None, 9, down)
                  for down in (True, False)]  # kVK_ANSI_V
        for event in events:
            Quartz.CGEventSetFlags(event, Quartz.kCGEventFlagMaskCommand)
        for event in events:
            Quartz.CGEventPostToPid(target[0], event)
        return True
    except Exception as error:
        _log(f"#{attempt} paste={type(error).__name__}")
        return False


def _release_audio():
    global pa, stream
    backend, pa, stream = pa, None, None
    if backend is not None:
        try:
            backend.terminate()
        except Exception as error:
            _log(f"#{attempt} audio_cleanup={type(error).__name__}")


def _open_microphone():
    """PortAudio caches device IDs. Resolve the current macOS input per take."""
    global pa
    for retry in range(2):
        try:
            pa = pyaudio.PyAudio()
            device = pa.get_default_input_device_info()
            mic = pa.open(format=FORMAT, channels=CHANNELS, rate=RATE,
                          input=True, input_device_index=device["index"],
                          frames_per_buffer=CHUNK, stream_callback=_audio_callback)
            _log(f"#{attempt} input={device['index']} retry={retry}")
            return mic
        except Exception as error:
            _release_audio()
            audio_frames.clear()
            if retry or not isinstance(error, OSError):
                raise
            _log(f"#{attempt} mic_retry={error.errno}")
            time.sleep(0.12)


def start_recording():
    global recording, audio_frames, stream, _smoothed_level, attempt, recording_target
    with _lock:
        if recording or busy:
            return
        attempt += 1
        recording = True
    audio_frames = []
    _smoothed_level = 0.0
    try:
        stream = _open_microphone()
    except Exception as e:
        with _lock:
            recording = False
        _log(f"#{attempt} mic={type(e).__name__} code={getattr(e, 'errno', None)}")
        overlay.show_error("Микрофон недоступен")
        notify("Voice-Type", "Проверьте вход в настройках звука и доступ VoiceType к микрофону")
        return
    recording_target = focused_target()
    mode = "none" if not recording_target else (
        "window" if isinstance(recording_target[2], tuple) else "field")
    _log(f"#{attempt} target={mode}")
    overlay.show_recording()
    beep("Tink")
    print("\U0001f399 Запись...")


def _close_microphone():
    try:
        try:
            try:
                stream.stop_stream()
            finally:
                stream.close()
        finally:
            _release_audio()
    except Exception as error:
        _log(f"#{attempt} audio_cleanup={type(error).__name__}")


def restart_client():
    """Replace the process without changing the app bundle or permissions."""
    os.execv(sys.executable, [sys.executable, "-u", *sys.argv])


def cancel_recording():
    _log(f"#{attempt} cancelled from overlay")
    restart_client()


def stop_and_transcribe():
    global recording, stream, busy, audio_frames, recording_target
    with _lock:
        if not recording:
            return
        recording = False
        busy = True
    # CoreAudio can deadlock while stopping an input. Preserve the captured
    # audio first, then give cleanup a bounded time to finish.
    pcm = b"".join(audio_frames)
    audio_frames.clear()
    overlay.show_processing()
    cleanup = threading.Thread(target=_close_microphone, daemon=True)
    cleanup.start()
    cleanup.join(AUDIO_STOP_TIMEOUT)
    stalled = cleanup.is_alive()
    if stalled:
        _log(f"#{attempt} audio_stop_timeout")
    try:
        recognize_and_copy(pcm, recording_target)
    except Exception as error:
        _log(f"#{attempt} capture={type(error).__name__}")
        overlay.show_error("Ошибка записи")
    finally:
        if stalled and cleanup.is_alive():
            _log(f"#{attempt} restarting after audio_stop_timeout")
            # Replace this process after recognition, retaining the existing
            # applet, permissions and clipboard. A native deadlock cannot be
            # safely cancelled from another Python thread.
            restart_client()
        stream = None
        recording_target = None
        audio_frames.clear()
        with _lock:
            busy = False


def copy_text(text):
    # pyperclip uses AppKit from the worker thread on macOS. pbcopy avoids it.
    subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), check=True,
                   env={**os.environ, "LC_ALL": "en_US.UTF-8"}, timeout=5)


def recognize_and_copy(pcm, target=None):
    duration = len(pcm) / (RATE * 2)
    peak = max((_chunk_level(pcm[i:i + CHUNK * 2])
                for i in range(0, len(pcm), CHUNK * 2)), default=0)
    _log(f"#{attempt} audio={duration:.2f}s peak_level={peak:.2f}")
    if duration < 0.25 or not peak:
        overlay.show_error("Слишком коротко" if duration < 0.25 else "Не слышу голос")
        return
    if duration > 3600:
        overlay.show_error("Запись дольше часа")
        return

    overlay.show_processing()
    beep("Pop")
    start = time.monotonic()
    try:
        text = engine.recognize(pcm)
    except RecognitionError as error:
        _log(f"#{attempt} {error}")
        overlay.show_error(str(error))
        return
    _log(f"#{attempt} inference={time.monotonic() - start:.2f}s chars={len(text)}")
    if not text:
        overlay.show_error("Речь не найдена")
        return
    try:
        copy_text(text)
    except Exception as error:
        _log(f"#{attempt} clipboard={type(error).__name__}")
        overlay.show_error("Ошибка копирования")
        return
    sent = paste_if_unchanged(target)
    _log(f"#{attempt} paste={'sent' if sent else 'clipboard-only'}")
    message = "Готово" if sent else overlay.DONE_MESSAGE
    overlay.show_done("✓  " + message)
    beep("Glass")
    if not sent:
        notify("Voice-Type", message)


def on_press(key):
    if key == TRIGGER_KEY:
        start_recording()


def on_release(key):
    if key == TRIGGER_KEY:
        # обработка не должна блокировать поток клавиатуры
        threading.Thread(target=stop_and_transcribe, daemon=True).start()


def demo():
    """Прогон всех состояний пилюли без микрофона и клавиатуры."""
    overlay.show_recording()
    t0 = time.monotonic()
    while time.monotonic() - t0 < 4:
        # синтетический "голос": медленная огибающая поверх дрожания
        t = time.monotonic()
        level = 0.3 + 0.6 * abs(math.sin(t * 1.3)) * (0.7 + 0.3 * math.sin(t * 11))
        overlay.set_level(level)
        time.sleep(1 / 30)
    overlay.show_processing()
    time.sleep(3)
    overlay.show_done()
    time.sleep(2.5)
    overlay.show_error("Речь не найдена")
    time.sleep(3.5)
    print("Демо завершено")
    os._exit(0)


def main():
    print("Правый Cmd: зажми -> говори -> отпусти")
    print("Пилюля внизу экрана показывает запись и результат")
    print()

    # Диагностика и запрос разрешений: под launchd разрешения привязаны к
    # самому бинарю Python, поэтому просим их официальным системным диалогом.
    try:
        import Quartz
        from ApplicationServices import AXIsProcessTrustedWithOptions

        listen_ok = bool(Quartz.CGPreflightListenEventAccess())
        _log(f"Input Monitoring: {'OK' if listen_ok else 'НЕТ'}")
        if not listen_ok:
            Quartz.CGRequestListenEventAccess()  # системный диалог разрешения

        # pynput нужен ещё и Универсальный доступ; True в опциях = показать
        # системный диалог, если разрешения нет
        ax_ok = bool(AXIsProcessTrustedWithOptions({"AXTrustedCheckOptionPrompt": True}))
        _log(f"Универсальный доступ: {'OK' if ax_ok else 'НЕТ'}")
    except Exception as e:
        _log(f"Не удалось проверить разрешения: {e}")

    overlay.setup_app(cancel_recording)

    if "--demo" in sys.argv:
        threading.Thread(target=demo, daemon=True).start()
    else:
        threading.Thread(target=preload, daemon=True).start()
        keyboard.Listener(on_press=on_press, on_release=on_release).start()

    overlay.run_forever()


if __name__ == "__main__":
    main()
