"""Persistent, validated local audio settings and non-inference diagnostics."""
import json
import hashlib
import httpx
import logging
import os
from pathlib import Path
import shutil
import subprocess
from threading import RLock, Lock
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.config import DATA_DIR, settings
from app.voice import tts_engine, stt_engine
from app.voice.provider import SpeechOptions, CHATTERBOX_FILES, CHATTERBOX_VERSION
from app.voice.profiles import LEGACY_PROFILE_ID
from app.voice.omnivoice import PUBLISHED_ASSETS
from app.voice.runtime import AudioError, PlaybackQueue
from app.voice.resources import scheduler


class VoiceSettings(BaseModel):
    enabled: bool = False
    microphone: bool = True
    spontaneous: bool = False
    auto_play: bool = True
    language: Literal["pt", "ja"] = "pt"
    route: Literal["auto", "omnivoice", "chatterbox", "disabled"] = "auto"
    profile_id: str | None = Field(default=None, max_length=64)
    fallback_profile_id: str | None = Field(default=None, max_length=64)
    allow_fallback: bool = False
    conversation_language: Literal["pt", "ja"] = "pt"
    recognition_language: Literal["pt", "ja", "auto"] = "pt"
    recognition_model: str = Field(default="configured", max_length=128)
    input_device: int | None = Field(default=None, ge=0)
    output_device: int | None = Field(default=None, ge=0)
    volume: float = Field(default=1, ge=0, le=1)
    interrupt: bool = True
    push_to_talk: bool = True
    auto_submit: bool = False
    timeout: float = Field(default=120, ge=5, le=300)
    intensity: float = Field(default=1, ge=0, le=1)
    exaggeration: float | None = Field(default=None, ge=0, le=2)
    cfg_weight: float | None = Field(default=None, ge=0, le=1)
    refinement: Literal[4, 8, 16, 32] = 8
    quantization: Literal["Q8_0", "Q4_K_M"] = "Q8_0"
    omni_device: str = Field(default="Auto", pattern=r"^(Auto|CPU|Vulkan[0-9]+)$")
    chatter_device: Literal["cpu", "cuda", "auto"] = "cpu"
    idle_unload: bool = True
    cache_previews: bool = False
    omni_runtime: str
    omni_model_dir: str
    omni_codec: str
    chatter_python: str
    chatter_models: str
    whisper_model: str

    @field_validator("omni_runtime", "omni_model_dir", "omni_codec", "chatter_python", "chatter_models", "whisper_model")
    @classmethod
    def local_path(cls, value):
        path = Path(value)
        if not path.is_absolute() or not path.drive or str(path).startswith(("\\\\", "//")):
            raise ValueError("Use um caminho absoluto local do Windows.")
        if any(x in value for x in ("\x00", "\n", "\r")):
            raise ValueError("Caminho inválido.")
        return str(path)

    def options(self, **kwargs):
        return SpeechOptions(language=self.language, route=self.route, profile_id=self.profile_id,
            fallback_profile_id=self.fallback_profile_id, allow_fallback=self.allow_fallback,
            refinement_steps=self.refinement, volume=self.volume, output_device=self.output_device,
            interrupt=self.interrupt, timeout=self.timeout, intensity=self.intensity,
            exaggeration=self.exaggeration, cfg_weight=self.cfg_weight, **kwargs)


class AudioSettingsStore:
    def __init__(self):
        omni, chatter = tts_engine.providers
        self.path = DATA_DIR / "voice" / "settings.json"
        self.lock = RLock()
        self.download_lock = Lock()
        try:
            legacy = LEGACY_PROFILE_ID in tts_engine.identity_store.all()
        except AudioError:
            legacy = False
        try:
            refinement = omni.steps
        except AudioError:
            refinement = 8
        self.current = VoiceSettings(
            enabled=False, microphone=settings.stt_enabled, auto_play=settings.tts_speak_responses,
            route="chatterbox" if legacy else "auto",
            profile_id=LEGACY_PROFILE_ID if legacy else None,
            timeout=240 if legacy else 120,
            refinement=refinement if refinement in (4, 8, 16, 32) else 8,
            quantization=omni.quant if omni.quant in {"Q8_0", "Q4_K_M"} else "Q8_0",
            omni_device=omni.device if omni.device in {"Auto", "CPU"} or (
                omni.device.startswith("Vulkan") and omni.device[6:].isascii() and omni.device[6:].isdigit()
            ) else "Auto",
            chatter_device=chatter.device if chatter.device in {"cpu", "cuda", "auto"} else "cpu",
            omni_runtime=str(omni.server.parent.resolve()),
            omni_model_dir=str(omni.model.parent.resolve()), omni_codec=str(omni.codec.resolve()),
            chatter_python=str(chatter.python.resolve()), chatter_models=str(chatter.models.resolve()),
            whisper_model=str(stt_engine.whisper.path.resolve() if stt_engine.whisper.path else DATA_DIR/"audio/whisper"))
        if self.path.is_file():
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                stored = VoiceSettings.model_validate(payload)
                self.current = stored
            except (OSError, ValueError):
                logging.getLogger("voice").warning("Configurações de áudio inválidas; usando padrões seguros.")
        self.apply_paths(self.current)
        if self.current.enabled and not self.configured(self.current):
            self.current = self.current.model_copy(update={"enabled": False, "spontaneous": False})
        self.apply_flags(self.current)

    def apply_paths(self, value):
        omni, chatter = tts_engine.providers
        runtime = Path(value.omni_runtime)
        resident = runtime/"resident"/"tts-server.exe"
        has_resident = resident.is_file() or resident.with_name("tts-server-vulkan.exe").is_file()
        omni.server = resident if has_resident else runtime/"tts-server.exe"
        omni.cli = Path(value.omni_runtime)/"omnivoice-tts.exe"
        omni.quant = value.quantization
        omni.model = Path(value.omni_model_dir)/f"omnivoice-base-{omni.quant}.gguf"
        omni.codec = Path(value.omni_codec)
        omni.device = value.omni_device
        chatter.python = Path(value.chatter_python)
        chatter.models = Path(value.chatter_models)
        chatter.device = value.chatter_device
        stt_engine.whisper.path = Path(value.whisper_model)
        tts_engine.resources.idle_seconds = 60 if value.idle_unload else None

    def _write(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        payload = value.model_dump(mode="json")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    @staticmethod
    def apply_flags(value):
        settings._audio_settings_managed = True
        settings.tts_enabled = value.enabled
        settings.tts_spontaneous_enabled = value.enabled and value.spontaneous
        settings.stt_enabled = value.microphone
        settings.tts_speak_responses = value.auto_play

    @staticmethod
    def configured(value):
        if not (value.profile_id or value.fallback_profile_id):
            return False
        try:
            return bool(tts_engine._candidates(value.options(), require_enabled=False))
        except (AudioError, OSError, ValueError):
            return False

    def update(self, value, *, activate=False):
        with self.lock:
            old = self.current
            if value.enabled and not old.enabled and not activate:
                raise AudioError("activation_required", "Confirme explicitamente a ativação de voz.")
            paths = ("quantization", "omni_device", "chatter_device", "omni_runtime",
                     "omni_model_dir", "omni_codec", "chatter_python", "chatter_models", "whisper_model")
            changed = any(getattr(old, key) != getattr(value, key) for key in paths)
            # Engine/model changes are only allowed between requests; queued snapshots remain valid.
            if changed and (tts_engine.queue.pending or not scheduler.try_acquire("audio_config")):
                raise AudioError("audio_busy", "Aguarde o término da atividade de áudio ou modelo.")
            try:
                if changed:
                    if scheduler.recording:
                        raise AudioError("audio_busy", "Finalize a gravação antes de trocar modelos.")
                    tts_engine.resources.close()
                    self.apply_paths(value)
                if value.recognition_model != "configured" and value.recognition_model not in stt_engine.whisper.models():
                    raise AudioError("unknown_model", "O modelo de reconhecimento selecionado não está instalado.")
                if value.enabled and not self.configured(value):
                    raise AudioError("unconfigured_voice", "Voz ainda não configurada. Escolha um perfil compatível e verifique o motor.")
                if value.spontaneous and not value.enabled:
                    raise AudioError("disabled", "Ative a síntese antes da fala espontânea.")
                self._write(value)
                self.current = value
                self.apply_paths(value)
                self.apply_flags(value)
                if not value.enabled:
                    tts_engine.queue.clear()
                if not value.microphone:
                    from app.voice.recording import recordings
                    if recordings.current:
                        recordings.cancel(recordings.current.id)
            except Exception:
                if changed:
                    self.apply_paths(old)
                raise
            finally:
                if changed:
                    scheduler.release("audio_config")
            return self.get()

    def get(self):
        return {"settings": self.current.model_dump(), "configured": self.configured(self.current),
                "refinement_values": [4, 8, 16, 32], "saved": self.path.is_file()}


audio_settings = AudioSettingsStore()


def diagnostics():
    """No model loading, no audio, no downloads. Probe native help/devices."""
    omni, chatter = tts_engine.providers
    info = omni.status()
    components = []
    def row(name, ok, detail):
        components.append({"name": name, "ok": bool(ok), "detail": str(detail)})
    help_text = ""
    device_text = ""
    runtime_ok = False
    runtime = omni.vulkan_server if omni.vulkan_server.is_file() else omni.server
    if runtime.is_file():
        try:
            def invoke(flag):
                result = subprocess.run([str(runtime), flag], cwd=runtime.parent,
                    capture_output=True, encoding="utf-8", errors="replace", timeout=12,
                    shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                return result.returncode, result.stdout+result.stderr
            _, help_text = invoke("--help")
            runtime_ok = all(flag in help_text for flag in ("--model", "--codec", "--local-auth"))
            if "--list-devices" in help_text:
                _, device_text = invoke("--list-devices")
        except (OSError, subprocess.SubprocessError):
            pass
    cli_ok = omni.cli_ready
    row("Motor OmniVoice", runtime_ok or cli_ok, "Servidor local autenticado" if runtime_ok else (
        "Motor portátil disponível" if cli_ok else "Motor ausente ou incompatível"))
    row("Vulkan", bool((omni.active_device or "").startswith("Vulkan") or
                       "Vulkan" in device_text or (runtime == omni.vulkan_server and runtime_ok)),
        device_text.strip()[-2200:] or (f"Dispositivo ativo: {omni.active_device}" if omni.active_device else
        ("Servidor Vulkan instalado" if runtime == omni.vulkan_server and runtime_ok else
         "Servidor Vulkan não instalado")))
    row("Pesos OmniVoice " + omni.quant, "model" not in info["missing"] and not (info["error"] and "model:" in info["error"]), omni.model)
    row("Codec/tokenizer", "codec" not in info["missing"] and not (info["error"] and "codec:" in info["error"]), omni.codec)
    row("Refinamento por trabalho", cli_ok or "HTTP refinement_steps:" in help_text,
        "4, 8, 16 ou 32 passos" if cli_ok or "HTTP refinement_steps:" in help_text else "Motor ainda indisponível")
    whisper = stt_engine.whisper.status()
    row("Whisper runtime (Faster Whisper)", not stt_engine.whisper._runtime_missing(),
        f"1.2.1 / CTranslate2 4.9.1: {stt_engine.whisper.python}")
    row("Whisper modelo multilíngue", not whisper["error"] and all(
        (stt_engine.whisper.path / name).is_file() for name in ("model.bin", "tokenizer.json", "config.json")),
        whisper["error"] or stt_engine.whisper.path)
    chatter_status = chatter.status()
    site = chatter.python.parent.parent / "Lib" / "site-packages"
    installed = (site/f"chatterbox_tts-{CHATTERBOX_VERSION}.dist-info").is_dir()
    row("Chatterbox ambiente isolado", chatter.python.is_file() and installed, f"Chatterbox {CHATTERBOX_VERSION}: {chatter.python}")
    missing = [p for p in CHATTERBOX_FILES if not (chatter.models/p).is_file()]
    row("Chatterbox pesos", not missing, ", ".join(missing) if missing else chatter.models)
    alternate = "Q4_K_M" if omni.quant == "Q8_0" else "Q8_0"
    plans = [
        {"asset": "omnivoice", "component": "OmniVoice", "ok": info["available"],
         "download_mb": sum(size for missing, size in (
             ("runtime", 236), ("model", PUBLISHED_ASSETS[omni.quant][0]), ("codec", 734)
         ) if missing in info["missing"]),
         "note": f"Motor de síntese, pesos {omni.quant} e tokenizer F32.",
         "source": "https://github.com/ServeurpersoCom/omnivoice.cpp"},
        {"asset": "whisper", "component": "Faster Whisper", "ok": whisper["available"],
         "download_mb": None, "note": "Ditado e transcrição com modelo multilíngue.",
         "source": "https://huggingface.co/Systran/faster-whisper-base"},
        {"asset": "chatterbox", "component": "Chatterbox", "ok": chatter_status["available"],
         "download_mb": None, "note": "Motor alternativo. A instalação completa usa vários GB.",
         "source": "https://github.com/resemble-ai/chatterbox"},
        {"asset": alternate, "component": f"Pesos OmniVoice {alternate}",
         "ok": (omni.model.parent / f"omnivoice-base-{alternate}.gguf").is_file(),
         "download_mb": PUBLISHED_ASSETS[alternate][0], "note": "Disponíveis como opção de quantização.",
         "source": "https://huggingface.co/Serveurperso/OmniVoice-GGUF"},
    ]
    free = shutil.disk_usage(DATA_DIR).free
    return {"components": components, "plans": plans, "free_mb": free//1000000,
            "providers": [info, chatter_status], "whisper": whisper}


def simulate_queue():
    """Run ordered jobs and cancellation on an isolated queue, no actual playback."""
    from threading import Event
    from app.voice.events import AudioEvents
    order = []
    # Isolated stand-in for the playback consumer. Do not send simulated events
    # to the live mascot or mark actual audio as playing.
    events = AudioEvents()
    queue = PlaybackQueue(event_bus=events)
    gate = Event()
    try:
        first = queue.submit(lambda token: (gate.wait(2), order.append(0)), "sim-0")
        second = queue.submit(lambda token: order.append(1), "sim-1")
        third = queue.submit(lambda token: order.append(2), "sim-2")
        third.cancel()
        gate.set()
        for result in (first, second):
            result.result(timeout=3)
        state = events.snapshot(after=0)
        ok = order == [0, 1] and third.cancelled() and not state["playing"]
        return {"simulation": True, "actual_playback": False, "order": order, "cancelled": 2, "ok": ok}
    finally:
        gate.set()
        queue.close()


def download_official_omni_asset(asset, *, authorized):
    """Opt-in, fixed upstream asset only, hash verified before publication."""
    if not authorized:
        raise AudioError("authorization_required", "Confirme a autorização antes do download.")
    if asset not in PUBLISHED_ASSETS:
        raise AudioError("invalid_asset", "Componente não reconhecido.")
    if not audio_settings.download_lock.acquire(blocking=False):
        raise AudioError("download_busy", "Já existe um download em andamento.")
    part = None
    try:
        cfg = audio_settings.current
        size_mb, digest = PUBLISHED_ASSETS[asset]
        name = "omnivoice-tokenizer-F32.gguf" if asset == "F32" else f"omnivoice-base-{asset}.gguf"
        target = Path(cfg.omni_codec) if asset == "F32" else Path(cfg.omni_model_dir)/name
        if target.name != name:
            raise AudioError("invalid_path", "Use o nome oficial para o componente.")
        if target.exists():
            raise AudioError("already_exists", "O arquivo já existe. Verifique-o em vez de sobrescrever.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(target.parent).free < (size_mb+64)*1000000:
            raise AudioError("disk_space", "Espaço livre insuficiente para o download.")
        import tempfile
        url = "https://huggingface.co/Serveurperso/OmniVoice-GGUF/resolve/main/" + name
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=name+".", suffix=".part", delete=False) as file:
            part = Path(file.name)
            hash_value = hashlib.sha256()
            total = 0
            with httpx.Client(follow_redirects=True, timeout=60, trust_env=False) as client:
                with client.stream("GET", url) as response:
                    response.raise_for_status()
                    for chunk in response.iter_bytes(1024*1024):
                        total += len(chunk)
                        if total > (size_mb+32)*1000000:
                            raise AudioError("invalid_download", "Arquivo maior que o limite publicado.")
                        file.write(chunk)
                        hash_value.update(chunk)
            if hash_value.hexdigest() != digest:
                raise AudioError("checksum", "O SHA-256 não corresponde ao publicado. Arquivo descartado.")
        # Windows rename will not overwrite an existing file.
        os.rename(part, target)
        part = None
        return {"installed": True, "asset": asset, "bytes": total}
    except (OSError, httpx.HTTPError) as exc:
        raise AudioError("download_failed", "Download não concluído; nenhum arquivo definitivo foi instalado.") from exc
    finally:
        if part:
            part.unlink(missing_ok=True)
        audio_settings.download_lock.release()
