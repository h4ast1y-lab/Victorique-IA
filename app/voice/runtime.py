"""Resource ownership shared by local audio providers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
import audioop
from time import monotonic
import subprocess
from threading import Event, RLock
from typing import Protocol
import wave


class Metrics(dict):
    def __init__(self):
        super().__init__()
        self.guard = RLock()

    def __setitem__(self, key, value):
        with self.guard:
            super().__setitem__(key, value)

    def update(self, *args, **kwargs):
        with self.guard:
            super().update(*args, **kwargs)

    def pop(self, key, *default):
        with self.guard:
            return super().pop(key, *default)

    def snapshot(self):
        with self.guard:
            return dict(self)


class AudioError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def detail(self):
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class VoiceProfile:
    language: str = "pt"
    emotion: str = "normal"
    instructions: str | None = None
    registered_voice: str | None = None
    reference: str | None = None
    exaggeration: float = 0.5
    cfg_weight: float = 0.5
    provider: str | None = None
    use_default_voice: bool = False
    name: str | None = None
    identity_id: str | None = None
    model: str | None = None
    reference_transcript: str | None = None
    encoded_reference: str | None = None
    encoded_codec: str | None = None
    authorized_reference: bool = False
    seed: int | None = None
    refinement_steps: int | None = None
    pause_ms: int = 0


class TTSProvider(Protocol):
    name: str
    def status(self) -> dict: ...
    def audio(self, text: str, profile: VoiceProfile, cancel: Event) -> bytes: ...
    def close(self) -> None: ...


class STTProvider(Protocol):
    def status(self) -> dict: ...
    def transcribe(self, audio, language: str | None, cancel: Event) -> str | None: ...
    def close(self) -> None: ...


class TranslationProvider(Protocol):
    async def japanese(self, text: str) -> str: ...


def check_cancel(cancel: Event):
    if cancel.is_set():
        raise AudioError("cancelled", "Operação de áudio cancelada.")


class OwnedProcess:
    """A Windows Job kills its children if Victorique exits unexpectedly."""
    def __init__(self, args, **kwargs):
        import win32api
        import win32job

        self.job = win32job.CreateJobObject(None, "")
        try:
            limits = win32job.QueryInformationJobObject(
                self.job, win32job.JobObjectExtendedLimitInformation,
            )
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(
                self.job, win32job.JobObjectExtendedLimitInformation, limits,
            )
            self.process = subprocess.Popen(
                args, shell=False, creationflags=subprocess.CREATE_NO_WINDOW, **kwargs,
            )
            try:
                handle = win32api.OpenProcess(0x101, False, self.process.pid)
                try:
                    win32job.AssignProcessToJobObject(self.job, handle)
                finally:
                    handle.Close()
            except Exception:
                self.process.kill()
                self.process.wait()
                raise
        except Exception:
            self.job.Close()
            raise

    def close(self):
        if self.job is not None:
            self.job.Close()
            self.job = None
        self.process.wait(timeout=5)


class AudioResourceManager:
    def __init__(self):
        self.lock = RLock()
        self.active: TTSProvider | None = None
        self.last_used = monotonic()
        self.idle_seconds = 60

    @contextmanager
    def use(self, provider: TTSProvider, cancel: Event):
        with self.lock:
            check_cancel(cancel)
            if self.active is not provider:
                self.close()
                self.active = provider
            try:
                yield
            finally:
                self.last_used = monotonic()

    def unload_idle(self):
        if self.lock.acquire(blocking=False):
            try:
                if (self.active and self.active.name != "omnivoice.cpp"
                        and self.idle_seconds is not None and monotonic()-self.last_used >= self.idle_seconds):
                    self.close()
            finally:
                self.lock.release()

    def close(self):
        with self.lock:
            if self.active is not None:
                self.active.close()
                self.active = None


class PlaybackQueue:
    def __init__(self, event_bus=None):
        from app.voice.events import audio_events
        self.events = event_bus if event_bus is not None else audio_events
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-playback")
        self.playing = Event()
        self.cancel = Event()
        self.tokens = set()
        self.futures = {}
        self.closed = False
        self.lock = RLock()
        self.pending = 0
        self.paused = Event()
        self.last_audio = ()
        self.last_options = (1.0, None)
        self.last_error = None
        self.metrics = Metrics()
        self.job_ids = {}
        self.playback_counts = {}
        self.job_started = {}

    def submit(self, task, response_id=None):
        import uuid
        with self.lock:
            if self.closed:
                raise AudioError("closed", "Fila de áudio encerrada.")
            if self.pending >= 8:
                raise AudioError("queue_full", "Fila de voz cheia.")
            self.last_error = None
            token = Event()
            self.tokens.add(token)
            job = response_id or uuid.uuid4().hex
            self.job_ids[token] = job
            self.playback_counts[token] = 0
            self.job_started[token] = monotonic()
            self.events.emit("speech_queued", job)
            future = self.executor.submit(task, token)
            self.pending += 1
            self.futures[token] = future
            future.add_done_callback(lambda completed: self._finished(completed, token))
            return future

    def _finished(self, future, token):
        with self.lock:
            self.tokens.discard(token)
            self.futures.pop(token, None)
            job = self.job_ids.pop(token, None)
            self.playback_counts.pop(token, None)
            self.job_started.pop(token, None)
            self.pending -= 1
            exc = None if future.cancelled() else future.exception()
            cancelled = isinstance(exc, AudioError) and exc.code == "cancelled"
            if exc is not None and not cancelled:
                self.last_error = exc.detail() if isinstance(exc, AudioError) else {"code": "audio_failed", "message": str(exc)}
                kind = "speech_error"
            elif future.cancelled() or token.is_set() or cancelled:
                kind = "speech_cancelled"
            else:
                kind = "speech_finished"
            if job:
                self.events.emit(kind, job)

    def _write(self, packets, rate, channels, width, cancel, volume, output_device):
        import sounddevice as sd
        from app.voice.resources import scheduler
        from app.voice.events import audio_events, mouth_level
        import uuid

        check_cancel(cancel)
        with self.lock:
            job = self.job_ids.get(cancel, uuid.uuid4().hex)
            index = self.playback_counts.get(cancel, 0)
            self.playback_counts[cancel] = index+1
        segment = f"{job}:{index}"
        started = False
        was_paused = False
        progress_at = 0.0
        final_event = "speech_finished"
        with scheduler.output(cancel):
            try:
                dtype = {1: "uint8", 2: "int16", 3: "int24", 4: "int32"}[width]
                with sd.RawOutputStream(device=output_device, dtype=dtype, channels=channels,
                                        samplerate=rate, blocksize=max(1, rate//50)) as stream:
                    unit = width*channels
                    for packet in packets:
                        for i in range(0, len(packet), max(1, rate//50)*unit):
                            check_cancel(cancel)
                            while self.paused.is_set():
                                self.playing.clear()
                                if started and not was_paused:
                                    audio_events.emit("speech_paused", segment)
                                    was_paused = True
                                check_cancel(cancel)
                                cancel.wait(.05)
                            frames = packet[i:i+max(1, rate//50)*unit]
                            if volume != 1.0:
                                frames = audioop.mul(frames, width, volume)
                            if stream.write(frames):
                                self.metrics["playback_underruns"] = self.metrics.get("playback_underruns", 0)+1
                            if not started:
                                started = True
                                if index == 0 and cancel in self.job_started:
                                    self.metrics["first_playback_seconds"] = monotonic()-self.job_started[cancel]
                                audio_events.emit("speech_started", segment, actual=True)
                            if was_paused:
                                audio_events.emit("speech_resumed", segment, actual=True)
                                was_paused = False
                            self.playing.set()
                            now = monotonic()
                            if now-progress_at >= .075:
                                audio_events.emit("speech_progress", segment, actual=True,
                                                  mouth=mouth_level(audioop.rms(frames, width), width))
                                progress_at = now
            except (OSError, sd.PortAudioError) as exc:
                final_event = "speech_error"
                raise AudioError("playback_failed", "Falha na saída de áudio local.") from exc
            except Exception:
                final_event = "speech_cancelled" if cancel.is_set() else "speech_error"
                raise
            finally:
                self.playing.clear()
                audio_events.emit(final_event, segment, actual=started)

    def play(self, wav: bytes, cancel: Event, volume=1.0, output_device=None):
        with wave.open(BytesIO(wav)) as source:
            rate = source.getframerate()
            packets = iter(lambda: source.readframes(max(1, rate//50)), b"")
            self._write(packets, rate, source.getnchannels(), source.getsampwidth(), cancel, volume, output_device)

    def play_pcm(self, packets, cancel, volume=1.0, output_device=None, *, rate=24000, channels=1, width=2):
        self._write(packets, rate, channels, width, cancel, volume, output_device)

    def remember(self, audio, volume, output_device, cancel):
        check_cancel(cancel)
        with self.lock:
            if cancel not in self.tokens or cancel.is_set():
                return
            self.last_audio = tuple(audio) if sum(len(data) for _, data in audio) <= 8*1024**2 else ()
            self.last_options = (volume, output_device)

    def replay(self):
        with self.lock:
            audio, options = self.last_audio, self.last_options
            if not audio:
                raise AudioError("no_replay", "Nenhuma reprodução disponível.")
        def task(cancel):
            for kind, data in audio:
                if kind == "pcm":
                    self.play_pcm((data,), cancel, *options)
                else:
                    self.play(data, cancel, *options)
            return True
        return self.submit(task)

    def clear(self):
        self.stop()
        with self.lock:
            self.last_audio = ()

    def cancel_response(self, response_id):
        with self.lock:
            for token, job_id in list(self.job_ids.items()):
                if job_id == response_id:
                    token.set()
                    self.futures[token].cancel()

    def stop(self):
        with self.lock:
            self.cancel.set()
            self.cancel = Event()
            for token in list(self.tokens):
                token.set()
                future = self.futures.get(token)
                if future is not None:
                    future.cancel()
            self.paused.clear()

    def close(self):
        with self.lock:
            self.closed = True
            self.stop()
            self.executor.shutdown(wait=False, cancel_futures=True)
