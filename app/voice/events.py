"""A content-free event bridge for speech, listening, and character expression."""
from collections import deque
from contextlib import contextmanager
from threading import RLock
from time import monotonic
import uuid


class AudioEvents:
    def __init__(self, sink=None):
        self.lock = RLock()
        self.sink = sink
        self.seq = 0
        self.recent = deque(maxlen=128)
        self.listening = set()
        self.transcribing = set()
        self.translating = set()
        self.queued = set()
        self.generating = set()
        self.playing = set()
        self.paused = set()
        self.mouth = 0
        self.last_frame = 0.0

    def snapshot(self, after=None):
        with self.lock:
            active = bool(self.playing-self.paused) and monotonic()-self.last_frame < .25
            return {"sequence": self.seq, "listening": bool(self.listening),
                    "transcribing": bool(self.transcribing), "translating": bool(self.translating),
                    "queued": bool(self.queued), "generating": bool(self.generating),
                    "playing": active, "paused": bool(self.paused),
                    "mouth": self.mouth if active else 0,
                    "events": [x for x in self.recent if after is not None and x["sequence"] > after]}

    def emit(self, kind, identifier, *, actual=False, mouth=0):
        if kind in {"speech_started", "speech_progress", "speech_resumed"} and not actual:
            return
        with self.lock:
            pairs = {"listening": self.listening, "transcription": self.transcribing, "translation": self.translating}
            prefix, _, phase = kind.rpartition("_")
            if prefix in pairs:
                if phase == "started":
                    pairs[prefix].add(identifier)
                elif phase == "finished":
                    pairs[prefix].discard(identifier)
            elif kind == "speech_queued":
                self.queued.add(identifier)
            elif kind == "synthesis_started":
                self.generating.add(identifier)
            elif kind == "synthesis_finished":
                self.generating.discard(identifier)
            elif kind == "speech_started":
                self.playing.add(identifier)
                self.paused.discard(identifier)
                self.mouth = 0
                self.last_frame = monotonic()
            elif kind == "speech_progress":
                if identifier not in self.playing or identifier in self.paused:
                    return
                self.mouth = max(0, min(2, int(mouth)))
                self.last_frame = monotonic()
            elif kind == "speech_paused":
                if identifier in self.playing:
                    self.paused.add(identifier)
                    self.mouth = 0
            elif kind == "speech_resumed":
                if identifier not in self.playing or identifier not in self.paused:
                    return
                self.paused.discard(identifier)
                self.last_frame = monotonic()
            elif kind in {"speech_finished", "speech_cancelled", "speech_error"}:
                self.playing.discard(identifier)
                self.paused.discard(identifier)
                self.queued.discard(identifier)
                self.generating.discard(identifier)
                if not self.playing:
                    self.mouth = 0
            else:
                return
            self.seq += 1
            self.recent.append({"sequence": self.seq, "event": kind, "id": identifier, "actual": actual})
            state = self.snapshot()
        if self.sink:
            try:
                self.sink(state)
            except Exception:
                # Rendering is optional; it must not affect recording or audio output.
                pass

    @contextmanager
    def activity(self, kind, identifier=None):
        identifier = identifier or uuid.uuid4().hex
        self.emit(kind+"_started", identifier)
        try:
            yield
        finally:
            self.emit(kind+"_finished", identifier)


def mouth_level(rms, width):
    """Quantize a measured PCM envelope, independent of synthesis engine."""
    maximum = (1 << (width*8-1)) - 1
    level = rms / max(1, maximum)
    return 0 if level < .012 else 1 if level < .075 else 2


def mascot_sink(state):
    from app.mascot.bus import mascot_bus
    mascot_bus.audio(state)


audio_events = AudioEvents(mascot_sink)
