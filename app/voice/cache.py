"""Opt-in cache policy. Phase 2 prepares keys and cleanup, writes no audio."""
import hashlib
import json
import os
from pathlib import Path
from time import time
from tempfile import NamedTemporaryFile


class AudioCache:
    def __init__(self, directory: Path, max_bytes=None, ttl_seconds=None):
        self.directory = directory
        self.max_bytes = max_bytes if max_bytes is not None else int(os.environ.get("ASSISTANT_AUDIO_CACHE_MB", "64"))*1024**2
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else int(os.environ.get("ASSISTANT_AUDIO_CACHE_DAYS", "7"))*86400

    def lookup(self, key, approved_recurring=False):
        if not approved_recurring or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            return None
        path = self.directory/(key+".wav")
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            if time()-stat.st_mtime <= self.ttl_seconds and stat.st_size <= self.max_bytes:
                return path
        return None

    def store(self, key, audio, approved_recurring=False):
        if not approved_recurring or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            return
        if len(audio) > self.max_bytes or not audio.startswith(b"RIFF"):
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.directory, prefix=".voice-", suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
                file.write(audio)
            os.replace(temporary, self.directory / (key + ".wav"))
            self.cleanup()
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def key(*, text, language, provider, model, version, quantization, voice_hash, refinement, emotion, parameters):
        metadata = dict(text=text, language=language, provider=provider, model=model, version=version,
                        quantization=quantization, voice_hash=voice_hash, refinement=refinement,
                        emotion=emotion, parameters=parameters)
        return hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def cleanup(self, clear=False):
        if not self.directory.is_dir():
            return {"removed": 0, "bytes": 0}
        entries = sorted((p for p in self.directory.glob("*.wav")
                          if p.is_file() and not p.is_symlink() and len(p.stem) == 64
                          and all(c in "0123456789abcdef" for c in p.stem)),
                         key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in entries)
        removed = 0
        for path in entries:
            stat = path.stat()
            if clear or time()-stat.st_mtime > self.ttl_seconds or total > self.max_bytes:
                path.unlink()
                total -= stat.st_size
                removed += 1
        return {"removed": removed, "bytes": total}
