"""Faster Whisper em um processo local com ambiente Python independente."""
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

from app.config import BASE_DIR, DATA_DIR
from app.voice.runtime import AudioError, OwnedProcess, check_cancel

RUNTIMES = {"faster-whisper": "1.2.1", "ctranslate2": "4.9.1"}
MODEL_FILES = ("model.bin", "config.json", "tokenizer.json")


@lru_cache(maxsize=8)
def _multilingual_tokenizer(path, modified):
    try:
        tokens = json.loads(path.read_text(encoding="utf-8"))["added_tokens"]
        return {"<|pt|>", "<|ja|>"} <= {token["content"] for token in tokens}
    except (OSError, ValueError, TypeError, KeyError):
        return False


@dataclass(frozen=True)
class FileAudio:
    path: str


class WhisperProvider:
    def __init__(self):
        self.path = Path(os.environ.get("ASSISTANT_WHISPER_MODEL") or DATA_DIR / "audio/whisper")
        self.language = os.environ.get("ASSISTANT_WHISPER_LANGUAGE", "pt")
        self.device = os.environ.get("ASSISTANT_WHISPER_DEVICE", "cpu")
        isolated = BASE_DIR / ".venv-stt/Scripts/python.exe"
        self.python = Path(os.environ.get("ASSISTANT_WHISPER_PYTHON") or (
            isolated if isolated.is_file() else sys.executable
        ))

    def models(self):
        candidates = {"configured": self.path}
        for root in {self.path.parent, self.path.parent.parent.parent}:
            for item in sorted(root.glob("models--Systran--faster-whisper-*")):
                snapshots = sorted((item / "snapshots").glob("*"))
                for snapshot in snapshots:
                    if all((snapshot / name).is_file() for name in MODEL_FILES):
                        candidates[item.name.removeprefix("models--Systran--faster-whisper-")] = snapshot
        return candidates

    def _runtime_missing(self):
        if not self.python.is_file():
            return ["Ambiente Python do Whisper"]
        if self.python.resolve() != Path(sys.executable).resolve():
            site = self.python.parent.parent / "Lib/site-packages"
            return [f"{name}=={expected}" for name, expected in RUNTIMES.items()
                    if not (site / f"{name.replace('-', '_')}-{expected}.dist-info").is_dir()]
        missing = []
        for name, expected in RUNTIMES.items():
            try:
                installed = version(name)
            except PackageNotFoundError:
                installed = None
            if installed != expected:
                missing.append(f"{name}=={expected}")
        return missing

    def status(self, path=None):
        path = path or self.path
        missing = self._runtime_missing()
        missing.extend(name for name in MODEL_FILES if not (path / name).is_file())
        error = None
        if self.language not in {"auto", "pt", "ja", "en"} or self.device not in {"cpu", "cuda"}:
            error = "Idioma ou dispositivo Whisper inválido."
        if "tokenizer.json" not in missing:
            tokenizer = path / "tokenizer.json"
            try:
                if not _multilingual_tokenizer(tokenizer, tokenizer.stat().st_mtime_ns):
                    error = "O modelo Whisper precisa oferecer português e japonês."
            except OSError:
                error = "Não foi possível validar o tokenizer Whisper."
        return {"engine": "faster-whisper", "available": not missing and not error,
                "missing": missing, "error": error, "device": self.device,
                "language": self.language, "loaded": False,
                "capabilities": {"languages": ["auto", "pt", "ja", "en"], "cancel": True}}

    def transcribe(self, audio, language: str | None, cancel: Event, model_id=None):
        path = self.models().get(model_id or "configured")
        if path is None:
            raise AudioError("unknown_model", "Modelo Whisper não instalado.")
        status = self.status(path)
        if not status["available"]:
            raise AudioError("whisper_unavailable", status["error"] or ", ".join(status["missing"]))
        lang = language or self.language
        if lang not in {"auto", "pt", "ja", "en"}:
            raise AudioError("language", "Idioma Whisper inválido.")
        check_cancel(cancel)
        if isinstance(audio, FileAudio):
            return self._run(path, audio.path, lang, cancel)
        with TemporaryDirectory(prefix="victorique-stt-") as directory:
            wav = Path(directory) / "audio.wav"
            wav.write_bytes(audio.get_wav_data(convert_rate=16000, convert_width=2))
            return self._run(path, wav, lang, cancel)

    def _run(self, model, audio, language, cancel):
        env = dict(os.environ, PYTHONUTF8="1", HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
        try:
            worker = OwnedProcess(
                [str(self.python), str(Path(__file__).with_name("whisper_worker.py")),
                 str(model), str(audio), language, self.device],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except (OSError, ImportError) as exc:
            raise AudioError("whisper_unavailable", "Não foi possível iniciar o ambiente Whisper.") from exc
        try:
            deadline = monotonic() + 120
            while True:
                check_cancel(cancel)
                if monotonic() >= deadline:
                    raise AudioError("timeout", "Tempo de transcrição excedido.")
                try:
                    output, _ = worker.process.communicate(timeout=.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
            check_cancel(cancel)
            try:
                if worker.process.returncode != 0:
                    raise ValueError("Worker encerrou com erro.")
                result = json.loads(output)
            except ValueError as exc:
                raise AudioError("inference_failed", "Falha na transcrição local pelo Whisper.") from exc
            if "error" in result:
                raise AudioError(result["error"], result["message"])
            return result["text"]
        finally:
            worker.close()
