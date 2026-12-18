"""Private, persistent whisper.cpp process. No network or audio files."""
from pathlib import Path
import struct
import subprocess
import threading
import time


class RecognitionError(Exception):
    pass


class Whisper:
    def __init__(self, log, directory=Path(__file__).resolve().parent):
        self.log = log
        self.directory = directory
        self.process = None
        self.lock = threading.Lock()

    def _exchange(self, pcm=None):
        proc = self.process
        # The deadline also covers a stalled write to a hung child.
        timeout = 120 if pcm is None else 45 + len(pcm) / 32000
        watchdog = threading.Timer(timeout, proc.terminate)
        watchdog.daemon = True
        watchdog.start()
        try:
            if pcm is not None:
                proc.stdin.write(struct.pack("<I", len(pcm)))
                proc.stdin.write(pcm)
                proc.stdin.flush()
            size, = struct.unpack("<I", proc.stdout.read(4))
            if size > 4_000_000:
                raise ValueError("invalid reply size")
            data = proc.stdout.read(size)
            if len(data) != size:
                raise EOFError
            return data.decode().strip()
        finally:
            watchdog.cancel()

    def recognize(self, pcm=None):
        """Pass None to preload. Serialize startup and dictation."""
        with self.lock:
            try:
                if not self.process or self.process.poll() is not None:
                    self._close()
                    model = self.directory / "ggml-large-v3-turbo.bin"
                    if not model.is_file():
                        raise RecognitionError("Нет модели Whisper")
                    start = time.monotonic()
                    self.process = subprocess.Popen(
                        [self.directory / "whisper-worker", model],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                    backend = self._exchange()
                    if not backend.startswith(("MTL", "Metal")):
                        raise ValueError("unexpected backend")
                    self.log(f"Whisper large-v3-turbo Metal {backend} ready "
                             f"{time.monotonic() - start:.2f}s")
                if pcm is not None:
                    return self._exchange(pcm)
            except (OSError, EOFError, ValueError, struct.error) as error:
                status = self._close()
                self.log(f"Whisper {type(error).__name__} exit={status}")
                raise RecognitionError({
                    2: "GPU недоступен", 3: "Ошибка модели",
                }.get(status, "Ошибка Whisper")) from error

    def _close(self):
        proc, self.process = self.process, None
        if proc:
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            proc.stdout.close()
            try:
                return proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.terminate()
                return proc.wait()
