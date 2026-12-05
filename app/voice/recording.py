"""Explicit, bounded microphone sessions; no background listening."""
from contextlib import nullcontext
from dataclasses import dataclass, field
from threading import Event, Lock, Thread, Timer
from time import monotonic
import uuid

from app.voice.runtime import AudioError
from app.voice.resources import scheduler
from app.voice.events import audio_events

RATE = 16000
MAX_SECONDS = 60


@dataclass
class Recording:
    id: str
    device: int | None
    language: str
    model: str | None
    stop: Event = field(default_factory=Event)
    cancel: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)
    ready: Event = field(default_factory=Event)
    data: bytearray = field(default_factory=bytearray)
    error: str | None = None
    rate: int = RATE


def devices():
    import sounddevice as sd
    try:
        return [dict(id=i, name=d["name"], input=d["max_input_channels"] > 0,
                     output=d["max_output_channels"] > 0) for i, d in enumerate(sd.query_devices())]
    except sd.PortAudioError as exc:
        raise AudioError("audio_device", "Não foi possível consultar os dispositivos de áudio.") from exc


def open_microphone(device=None):
    import sounddevice as sd
    try:
        sd.check_input_settings(device, channels=1, dtype="int16", samplerate=RATE)
        rate = RATE
    except sd.PortAudioError:
        rate = int(sd.query_devices(device, "input")["default_samplerate"])
    return sd.RawInputStream(device=device, samplerate=rate, channels=1, dtype="int16")


class RecordingManager:
    def __init__(self):
        self.lock = Lock()
        self.current = None

    def start(self, device, language, model):
        with self.lock:
            if self.current is not None:
                if self.current.done.is_set() and not self.current.data:
                    self.current = None
                else:
                    raise AudioError("audio_busy", "Já existe uma gravação. Pare ou cancele.")
            if device is not None and device not in {d["id"] for d in devices() if d["input"]}:
                raise AudioError("invalid_device", "Microfone indisponível.")
            session = Recording(uuid.uuid4().hex, device, language, model)
            self.current = session
            Thread(target=self._record, args=(session,), daemon=True, name="explicit-microphone").start()
        if not session.ready.wait(4) or session.error:
            self.cancel(session.id)
            raise AudioError("recording_failed", session.error or "O microfone não iniciou.")
        return session.id

    def _record(self, session):
        listening = False
        try:
            with scheduler.capture(), open_microphone(session.device) as stream:
                session.rate = int(stream.samplerate)
                audio_events.emit("listening_started", session.id)
                listening = True
                session.ready.set()
                deadline = monotonic() + MAX_SECONDS
                block = max(1, session.rate//50)
                remaining = MAX_SECONDS * session.rate
                while remaining and not session.stop.is_set() and not session.cancel.is_set() and monotonic() < deadline:
                    size = min(block, remaining)
                    samples, _ = stream.read(size)
                    session.data.extend(bytes(samples))
                    remaining -= size
        except Exception as exc:
            session.error = str(exc)
        finally:
            if listening:
                audio_events.emit("listening_finished", session.id)
            if session.cancel.is_set():
                session.data.clear()
            session.ready.set()
            session.done.set()
            if not session.cancel.is_set():
                expiration = Timer(60, self.cancel, args=(session.id,))
                expiration.daemon = True
                expiration.start()

    def take(self, session_id):
        with self.lock:
            session = self.current
            if session is None or session.id != session_id:
                raise AudioError("recording_missing", "Gravação não encontrada.")
            session.stop.set()
        if not session.done.wait(5):
            session.cancel.set()
            raise AudioError("recording_timeout", "O microfone não encerrou.")
        with self.lock:
            if self.current is not session or session.cancel.is_set():
                raise AudioError("cancelled", "Gravação cancelada.")
            if session.error:
                self.current = None
                raise AudioError("recording_failed", session.error)
            data = bytes(session.data)
            session.data.clear()
            self.current = None
        return data, session.rate, session.language, session.model

    def cancel(self, session_id):
        with self.lock:
            session = self.current
            if session is None or session.id != session_id:
                return False
            session.cancel.set()
            session.stop.set()
        if session.done.wait(2):
            with self.lock:
                session.data.clear()
                if self.current is session:
                    self.current = None
        return True


recordings = RecordingManager()
