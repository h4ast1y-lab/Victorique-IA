"""Provider selection, shared playback, and the existing Chatterbox worker."""
import atexit
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
from threading import Event, RLock, Thread
from time import monotonic
import wave
from io import BytesIO
import hashlib

import httpx

from app.config import BASE_DIR, DATA_DIR, settings
from app.voice.omnivoice import OmniVoiceProvider
from app.voice.runtime import (
    AudioError, AudioResourceManager, Metrics, OwnedProcess, PlaybackQueue, VoiceProfile, check_cancel,
)

CHATTERBOX_VERSION = "0.1.7"
CHATTERBOX_FILES = (
    "ve.pt", "t3_mtl23ls_v2.safetensors", "s3gen.pt",
    "grapheme_mtl_merged_expanded_v1.json", "Cangjie5_TC.json",
    "pkuseg/spacy_ontonotes.zip", "pkuseg/spacy_ontonotes/features.msgpack",
    "pkuseg/spacy_ontonotes/weights.npz",
)


class ChatterboxProvider:
    name = "Chatterbox Multilingual"

    def __init__(self):
        self.python = Path(os.environ.get("ASSISTANT_CHATTERBOX_PYTHON", str(BASE_DIR / ".venv-voice/Scripts/python.exe")))
        self.models = Path(os.environ.get("ASSISTANT_CHATTERBOX_MODELS", str(DATA_DIR / "voice/models")))
        self.device = os.environ.get("ASSISTANT_CHATTERBOX_DEVICE", "cpu")
        self.worker = None
        self.port = None
        self.token = secrets.token_hex(32)
        self.initialization_seconds = None
        self.runtime_notice = None

    def status(self):
        missing = [] if self.python.is_file() else ["python_environment"]
        missing.extend(name for name in CHATTERBOX_FILES if not (self.models / name).is_file())
        site = self.python.parent.parent/"Lib"/"site-packages"
        if self.python.is_file() and not (site/f"chatterbox_tts-{CHATTERBOX_VERSION}.dist-info").is_dir():
            missing.append(f"chatterbox-tts=={CHATTERBOX_VERSION}")
        error = None if self.device in {"cpu", "cuda", "auto"} else "Dispositivo Chatterbox inválido."
        if self.device == "cuda" and any(site.glob("torch-*+cpu.dist-info")):
            error = "PyTorch CPU instalado; CUDA não está disponível."
        return {"engine": self.name, "available": not missing and not error,
                "missing": missing, "error": error, "device": self.device,
                "version_required": CHATTERBOX_VERSION,
                "running": self.worker is not None and self.worker.process.poll() is None,
                "capabilities": {"streaming": False, "languages": ["pt", "ja", "en"], "watermark": True}}

    def _client(self, timeout):
        return httpx.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False, timeout=timeout,
                            headers={"X-Voice-Key": self.token})

    def _start(self, cancel):
        if self.worker is not None and self.worker.process.poll() is None:
            return
        self.close()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
            reservation.bind(("127.0.0.1", 0))
            self.port = reservation.getsockname()[1]
        log_path = DATA_DIR / "voice/service.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with log_path.open("ab") as log:
                self.worker = OwnedProcess(
                    [str(self.python), str(BASE_DIR / "app/voice/service.py")],
                    cwd=BASE_DIR, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    env=dict(os.environ, PYTHONUTF8="1", VICTORIQUE_VOICE_TOKEN=self.token,
                             VICTORIQUE_CHATTERBOX_PORT=str(self.port),
                             VICTORIQUE_CHATTERBOX_MODELS=str(self.models),
                             VICTORIQUE_CHATTERBOX_REFERENCE_DIR=str(DATA_DIR / "voice/references"),
                             VICTORIQUE_CHATTERBOX_DEVICE=self.device,
                             VICTORIQUE_CHATTERBOX_VERSION=CHATTERBOX_VERSION),
                )
            deadline = monotonic() + 20
            with self._client(0.5) as client:
                worker = self.worker
                while worker.process.poll() is None and monotonic() < deadline:
                    check_cancel(cancel)
                    try:
                        result = client.get("/ready")
                        if result.is_success and result.json().get("ready"):
                            return
                    except (httpx.RequestError, ValueError):
                        pass
                    cancel.wait(0.2)
        except Exception:
            self.close()
            raise
        self.close()
        raise AudioError("startup_failed", "O Chatterbox não iniciou. Consulte data/voice/service.log.")

    def audio(self, text, profile, cancel):
        self._start(cancel)
        try:
            with self._client(300) as client:
                with client.stream("POST", "/audio", json={
                    "text": text, "language": profile.language, "reference": profile.reference,
                    "use_default_voice": profile.use_default_voice,
                    "exaggeration": profile.exaggeration, "cfg_weight": profile.cfg_weight,
                }) as response:
                    response.raise_for_status()
                    init = response.headers.get("X-Voice-Init-Seconds")
                    if init:
                        self.initialization_seconds = float(init)
                    if response.headers.get("X-Voice-Device") == "cpu" and self.device == "cuda":
                        self.runtime_notice = "Chatterbox continuou na CPU após pressão de memória da GPU."
                    wav = bytearray()
                    for chunk in response.iter_bytes():
                        check_cancel(cancel)
                        wav.extend(chunk)
                        if len(wav) > 12*1024**2:
                            raise AudioError("buffer_limit", "Resposta WAV acima do limite.")
                    return bytes(wav)
        except (httpx.HTTPError, AudioError) as exc:
            if isinstance(exc, AudioError):
                if exc.code != "cancelled":
                    self.close()
                raise
            if cancel.is_set():
                check_cancel(cancel)
            self.close()
            raise AudioError("inference_failed", "Falha no Chatterbox local.") from exc

    def close(self):
        worker, self.worker = self.worker, None
        if worker is not None:
            worker.close()



from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from queue import Empty, Full, Queue
import asyncio
import uuid
from typing import Callable
from app.voice.resources import scheduler
from app.voice.speech_text import normalize, sentences, is_japanese
from app.voice.profiles import (
    LEGACY_PROFILE_ID, LEGACY_REFERENCES, OMNIVOICE_PROFILE_ID, ProfileStore, canonical_emotion,
    reference_path, resolve_identity,
)

@dataclass(frozen=True)
class SpeechOptions:
    language: str = "pt"
    route: str = "auto"
    allow_fallback: bool = False
    emotion: str = "normal"
    volume: float = 1.0
    output_device: int | None = None
    timeout: float = 120.0
    interrupt: bool = True
    backend: str = "llama-cpp-server"
    model: str | None = None
    profile_id: str | None = None
    fallback_profile_id: str | None = None
    intensity: float = 1.0
    refinement_steps: int | None = None
    exaggeration: float | None = None
    cfg_weight: float | None = None
    ollama_released: Event | None = None
    on_first_audio: Callable[[], None] | None = None


@dataclass(frozen=True)
class SpeechJob:
    response_id: str
    sentence_index: int
    provider: str
    voice: VoiceProfile
    options: SpeechOptions
    cancel: Event


class SpeechStream:
    def __init__(self, manager, response_id):
        self.manager = manager
        self.response_id = response_id
        self.pending = Queue()

    def append(self, text):
        self.pending.put_nowait(text)

    def finish(self):
        self.pending.put_nowait(None)

    def cancel(self):
        self.manager.queue.cancel_response(self.response_id)

    def parts(self, cancel):
        while not cancel.is_set():
            try:
                text = self.pending.get(timeout=.1)
            except Empty:
                continue
            if text is None:
                return
            yield text
        check_cancel(cancel)


class TTSProviderManager:
    def __init__(self):
        self.providers = (OmniVoiceProvider(), ChatterboxProvider())
        self.resources = AudioResourceManager()
        self.queue = PlaybackQueue()
        self.profiles = {}
        self.identity_store = ProfileStore()
        self.profile_error = None
        self.active_job = None
        self.notice = None
        self.seen = deque(maxlen=128)
        self.guard = RLock()
        self.metrics = Metrics()
        self.stop_idle = Event()
        self.warmup_cancel = Event()
        try:
            self.resources.idle_seconds = max(5, min(3600, int(os.environ.get("ASSISTANT_AUDIO_IDLE_SECONDS", "60"))))
        except ValueError:
            self.resources.idle_seconds = 60
        scheduler.register_reclaimer("tts", self._reclaim_inactive)
        try:
            for item in json.loads(os.environ.get("ASSISTANT_VOICE_PROFILES", "[]")):
                profile = VoiceProfile(**item)
                if profile.language not in {"pt", "ja", "en"} or not profile.emotion:
                    raise ValueError("Idioma ou emoção inválidos.")
                if profile.provider not in {None, "omnivoice", "chatterbox"}:
                    raise ValueError("Motor do perfil inválido.")
                if not 0 <= profile.exaggeration <= 2 or not 0 <= profile.cfg_weight <= 1:
                    raise ValueError("Exagero ou CFG fora do intervalo.")
                self.profiles[(profile.language, profile.emotion, profile.provider)] = profile
        except (TypeError, ValueError) as exc:
            self.profile_error = str(exc)
            self.profiles.clear()
        Thread(target=self._idle, daemon=True, name="voice-idle").start()

    def _idle(self):
        while not self.stop_idle.wait(5):
            if self.resources.idle_seconds is not None:
                self.resources.unload_idle()

    def _reclaim_inactive(self):
        active = self.resources.active
        if active and (active.name != "omnivoice.cpp" or
                       (getattr(active, "active_device", None) or "").startswith("Vulkan")):
            self.resources.close()

    def cancel_warmup(self):
        self.warmup_cancel.set()

    def preload_omnivoice(self):
        """Warm the voice in the background until the first interactive request."""
        from app.voice.settings import audio_settings
        current = audio_settings.current
        if self.warmup_cancel.is_set() or not current.enabled or current.route not in {"auto", "omnivoice"}:
            return
        try:
            candidates = self._candidates(current.options(), require_enabled=False)
            if not candidates or candidates[0][0] != "omnivoice":
                return
            _, provider, profile = candidates[0]
            if not provider.supports_streaming:
                return
            with self._inference(provider, self.warmup_cancel, min(current.timeout, 40), warmup=True) as inference_cancel:
                provider._start(inference_cancel, profile.refinement_steps)
                check_cancel(inference_cancel)
                if ((provider.active_device or "").startswith("Vulkan") and not self.queue.pending
                        and not scheduler.omni_gpu_pressure(provider, fresh_gpu=True)):
                    provider.warm(profile, inference_cancel)
        except (AudioError, OSError, subprocess.SubprocessError) as exc:
            if not self.warmup_cancel.is_set():
                logging.getLogger("voice").warning("Não foi possível aquecer o OmniVoice: %s", exc)

    @property
    def available(self):
        if not settings.tts_enabled:
            return False
        if getattr(settings, "_audio_settings_managed", False):
            from app.voice.settings import audio_settings
            return audio_settings.configured(audio_settings.current)
        try:
            identities = self.identity_store.all().values()
            if any(self._identity_compatible(identity, identity.provider) for identity in identities):
                return True
        except AudioError:
            pass
        return any(
            provider.status()["available"] and any(self._profile(SpeechOptions(language=lang, emotion=emotion), route)
                                                     for lang, emotion, _ in self.profiles)
            for route, provider in zip(("omnivoice", "chatterbox"), self.providers)
        )

    def status(self):
        from app.voice.events import audio_events
        providers = [provider.status() for provider in self.providers]
        job = self.active_job
        try:
            identity_count = len(self.identity_store.all())
        except AudioError:
            identity_count = 0
        return {"enabled": settings.tts_enabled, "available": self.available,
                "spontaneous_enabled": settings.tts_enabled and settings.tts_spontaneous_enabled,
                "engine": next((item["engine"] for item in providers if item["running"]), None),
                "providers": providers, "playing": audio_events.snapshot()["playing"],
                "pending": self.queue.pending, "profile_error": self.profile_error,
                "configured_profiles": len(self.profiles)+identity_count,
                "paused": self.queue.paused.is_set(), "can_replay": bool(self.queue.last_audio),
                "notice": self.notice, "last_error": self.queue.last_error,
                "job": None if job is None else {"response_id": job.response_id, "sentence_index": job.sentence_index,
                                                  "provider": job.provider, "language": job.options.language},
                "metrics": {**self.metrics.snapshot(), **self.queue.metrics.snapshot()},
                "error": None if settings.tts_enabled else "TTS está desativado."}

    def _identity_compatible(self, identity, route):
        if identity.provider != route:
            return False
        provider = self.providers[0 if route == "omnivoice" else 1]
        if not provider.status()["available"]:
            return False
        if route == "omnivoice":
            return identity.id == OMNIVOICE_PROFILE_ID or identity.model == provider.model.name
        return identity.model == "t3_mtl23ls_v2.safetensors"

    def _profile(self, options, route):
        selected = options.fallback_profile_id if route == "chatterbox" and options.route == "auto" else options.profile_id
        if selected:
            identity = self.identity_store.all().get(selected)
            if not identity or not self._identity_compatible(identity, route):
                return None
            provider = self.providers[0 if route == "omnivoice" else 1]
            references = DATA_DIR / "voice/references"
            profile = resolve_identity(identity, options.language, options.emotion, options.intensity,
                                       reference_root=references)
            if profile is None:
                return None
            if selected == LEGACY_PROFILE_ID and options.intensity > .5:
                name = options.emotion.strip().casefold()
                legacy = name if name in {
                    "brava", "depois de acordar", "empolgação", "explicação",
                    "leve desprezo", "medo", "risadas", "séria", "tédio",
                } else LEGACY_REFERENCES.get(canonical_emotion(name))
                if legacy:
                    filename = legacy + ".wav"
                    try:
                        reference_path(references, filename, {".wav"})
                        profile = replace(profile, reference=filename)
                    except AudioError:
                        pass
            if identity.mode == "reference":
                try:
                    if profile.encoded_reference and route == "omnivoice" and profile.encoded_codec == provider.codec.name:
                        try:
                            reference_path(references, profile.encoded_reference, {".rvq"})
                        except AudioError:
                            if not profile.reference:
                                return None
                            reference_path(references, profile.reference, {".wav"})
                    elif profile.reference:
                        reference_path(references, profile.reference, {".wav"})
                    else:
                        return None
                except AudioError:
                    return None
            return profile
        if options.profile_id or options.fallback_profile_id:
            return None
        key = (options.language, options.emotion)
        profile = self.profiles.get((*key, route))
        if profile is None and route == "omnivoice":
            profile = self.profiles.get((*key, None))
        if profile is None:
            return None
        if route == "omnivoice" and not (profile.instructions or profile.registered_voice):
            return None
        if route == "chatterbox" and not (profile.reference or profile.use_default_voice):
            return None
        return profile

    def _candidates(self, options, *, require_enabled=True):
        if (require_enabled and not settings.tts_enabled) or options.route == "disabled":
            raise AudioError("disabled", "TTS está desativado.")
        if options.route not in {"auto", "omnivoice", "chatterbox"} or options.language not in {"pt", "ja"}:
            raise AudioError("invalid_config", "Idioma ou motor da voz inválido.")
        routes = ("omnivoice", "chatterbox") if options.route == "auto" and options.allow_fallback else (
            "omnivoice" if options.route == "auto" else options.route,)
        candidates = []
        for route in routes:
            provider = self.providers[0 if route == "omnivoice" else 1]
            status = provider.status()
            profile = self._profile(options, route)
            if status["available"] and options.language in status["capabilities"]["languages"] and profile:
                if route == "omnivoice":
                    steps = options.refinement_steps if options.refinement_steps is not None else provider.steps
                    if steps not in (4, 8, 16, 32):
                        raise AudioError("invalid_config", "Refinamento: use 4, 8, 16 ou 32.")
                    profile = replace(profile, refinement_steps=steps)
                else:
                    profile = replace(profile, refinement_steps=None,
                        exaggeration=profile.exaggeration if options.exaggeration is None else options.exaggeration,
                        cfg_weight=profile.cfg_weight if options.cfg_weight is None else options.cfg_weight)
                candidates.append((route, provider, profile))
        if not candidates:
            raise AudioError("unconfigured_voice", "Nenhuma voz compatível configurada para o motor selecionado.")
        if require_enabled and options.route == "auto" and candidates[0][0] != "omnivoice":
            self.notice = "OmniVoice indisponível ou sem perfil. Chatterbox autorizado."
        return candidates

    def _prepare(self, text, options, cancel):
        check_cancel(cancel)
        src = normalize(text)
        if not src:
            raise AudioError("invalid_text", "Não há texto para leitura.")
        if any(char.isalpha() for char in src) and (options.language == "ja") != is_japanese(src):
            started = monotonic()
            from app.voice.translation import LocalTranslationProvider
            async def translate():
                task = asyncio.create_task(LocalTranslationProvider(options.backend, options.model).translate(src, options.language))
                try:
                    async with asyncio.timeout(options.timeout):
                        while not task.done():
                            check_cancel(cancel)
                            await asyncio.wait({task}, timeout=.1)
                        return task.result()
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            src = asyncio.run(translate())
            self.metrics["translation_seconds"] = monotonic()-started
        check_cancel(cancel)
        return sentences(src)

    def can_share_ollama_gpu(self, options):
        provider = self.providers[0]
        return (options.route in {"auto", "omnivoice"} and provider.device == "Auto"
                and provider.vulkan_server.is_file() and monotonic() >= provider.gpu_retry_at
                and (options.route == "omnivoice" or self._profile(options, "omnivoice") is not None))

    def ollama_gpu_pressure(self):
        return scheduler.omni_gpu_pressure(self.providers[0], fresh_gpu=True)

    @contextmanager
    def _inference(self, provider, cancel, timeout, *, overlap=False, ollama_released=None, warmup=False):
        kind = "tts_overlap" if overlap else "tts"
        with scheduler.inference(kind, cancel), self.resources.use(provider, cancel):
            omni = isinstance(provider, OmniVoiceProvider)
            handoff = omni and ollama_released is not None and monotonic() >= provider.gpu_retry_at
            device = scheduler.reserve_tts_model(provider, keep_llm=overlap, fresh_gpu=handoff)
            if handoff and device == "CPU" and not ollama_released.is_set() and scheduler.omni_gpu_pressure(provider):
                logger = logging.getLogger("voice.omnivoice")
                logger.info("Aguardando VRAM do Ollama para a primeira fala.")
                deadline = monotonic() + 10
                while not ollama_released.wait(.1) and monotonic() < deadline:
                    check_cancel(cancel)
                check_cancel(cancel)
                device = scheduler.reserve_tts_model(provider, keep_llm=overlap, fresh_gpu=True)
                logger.info("Dispositivo da primeira fala após aguardar VRAM: %s", device)
            original = getattr(provider, "device", None)
            if omni:
                provider.compute_device = device
            elif device and device != original:
                provider.close()
                provider.device = device
            deadline = monotonic()+timeout
            expired = Event()
            complete = Event()
            inference_cancel = Event()
            def watchdog():
                while not complete.wait(.1):
                    if monotonic() >= deadline:
                        expired.set()
                    if expired.is_set() or cancel.is_set():
                        inference_cancel.set()
                        if expired.is_set() or (warmup and provider.warming):
                            try:
                                provider.close()
                            except Exception:
                                logging.getLogger("voice").warning("Não foi possível encerrar o processo de voz.")
                        return
            watcher = Thread(target=watchdog, daemon=True)
            watcher.start()
            try:
                yield inference_cancel
                if expired.is_set():
                    raise AudioError("timeout", "Tempo de síntese excedido.")
                check_cancel(cancel)
            except Exception as exc:
                if expired.is_set():
                    raise AudioError("timeout", "Tempo de síntese excedido.") from exc
                check_cancel(cancel)
                raise
            finally:
                complete.set()
                watcher.join(timeout=2)
                if expired.is_set():
                    self.resources.close()
                if omni:
                    provider.compute_device = None
                elif device and device != original:
                    try:
                        provider.close()
                    finally:
                        provider.device = original

    def audio(self, text, language="pt", emotion="normal", cancel=None, options=None, *, preview=False):
        """Existing voice-laboratory WAV API, prepared through the same policy."""
        if options is None:
            from app.voice.settings import audio_settings
            options = replace(audio_settings.current.options(), language=language, emotion=emotion)
        cancel = cancel or Event()
        candidates = self._candidates(options, require_enabled=not preview)
        parts = self._prepare(text, options, cancel)
        if len(parts) != 1 or len(parts[0]) > 1200:
            joined = " ".join(parts)
            if len(joined) > 1200:
                raise AudioError("invalid_text", "A prévia admite até 1200 caracteres faláveis.")
        else:
            joined = parts[0]
        for index, (route, provider, profile) in enumerate(candidates):
            try:
                cache = None
                cache_key = None
                if preview and route == "omnivoice" and profile.seed is not None:
                    from app.voice.settings import audio_settings
                    if audio_settings.current.cache_previews:
                        from app.voice.cache import AudioCache
                        cache = AudioCache(DATA_DIR / "audio/cache")
                        try:
                            model_stat, codec_stat = provider.model.stat(), provider.codec.stat()
                            reference = profile.encoded_reference or profile.reference
                            ref_hash = ""
                            if reference:
                                path = reference_path(DATA_DIR / "voice/references", reference, {".wav", ".rvq"})
                                with path.open("rb") as source:
                                    ref_hash = hashlib.file_digest(source, "sha256").hexdigest()
                            cache_key = cache.key(
                                text=joined, language=options.language, provider=route,
                                model=str(provider.model), version=str(model_stat.st_mtime_ns),
                                quantization=provider.quant, voice_hash=ref_hash,
                                refinement=profile.refinement_steps, emotion=options.emotion,
                                parameters={"profile": asdict(profile), "codec": str(provider.codec),
                                            "codec_mtime": codec_stat.st_mtime_ns},
                            )
                            cached = cache.lookup(cache_key, approved_recurring=True)
                            if cached:
                                data = cached.read_bytes()
                                self._validate_wav(data)
                                return data
                        except (OSError, AudioError, ValueError):
                            cache_key = None
                with self._inference(provider, cancel, options.timeout) as inference_cancel:
                    wav = provider.audio(joined, profile, inference_cancel)
                    self._validate_wav(wav)
                    if cache and cache_key:
                        try:
                            cache.store(cache_key, wav, approved_recurring=True)
                        except OSError:
                            logging.getLogger("voice").warning("Não foi possível salvar a prévia no cache.")
                    return wav
            except AudioError as exc:
                if cancel.is_set() or index+1 == len(candidates) or exc.code not in {
                    "startup_failed", "unsupported_runtime", "server_steps_unsupported", "inference_failed", "resource_busy"
                }:
                    raise
                self.notice = "OmniVoice indisponível. Usando o Chatterbox autorizado."

    @staticmethod
    def _validate_wav(wav):
        if len(wav) > 12*1024**2:
            raise AudioError("buffer_limit", "Áudio acima do limite local.")
        try:
            with wave.open(BytesIO(wav)) as audio:
                if not audio.getnframes():
                    raise AudioError("invalid_audio", "Resposta de áudio vazia.")
                return audio.getnframes()/audio.getframerate()
        except (wave.Error, EOFError) as exc:
            raise AudioError("invalid_audio", "Resposta WAV inválida.") from exc

    def _play_response(self, text, options, response_id, candidates, cancel, *, source=None):
        check_cancel(cancel)
        self.metrics = Metrics()
        self.queue.metrics.pop("first_playback_seconds", None)
        self.queue.metrics.pop("playback_underruns", None)
        started = monotonic()
        if source is None:
            prepared = self._prepare(text, options, cancel)
            parts = iter(prepared)
        else:
            prepared = None
            parts = (part for segment in source.parts(cancel)
                     if normalize(segment)
                     for part in self._prepare(segment, options, cancel))
        channel = Queue(maxsize=4)
        replay = []
        replay_size = 0
        buffer_wait = 0.0
        def put(value):
            nonlocal buffer_wait
            waiting = monotonic()
            while True:
                check_cancel(cancel)
                try:
                    channel.put(value, timeout=.1)
                    buffer_wait += monotonic()-waiting
                    return
                except Full:
                    continue
        def get():
            while True:
                check_cancel(cancel)
                try:
                    return channel.get(timeout=.1)
                except Empty:
                    if not producer.is_alive():
                        raise AudioError("audio_failed", "A produção de áudio encerrou.")
        def produce():
            index, candidate_index = 0, 0
            any_output = False
            total_generation = total_audio = 0.0
            try:
                for part in parts:
                    while True:
                        route, provider, profile = candidates[candidate_index]
                        job = SpeechJob(response_id, index, route, profile, options, cancel)
                        self.active_job = job
                        began = monotonic()
                        previous_wait = buffer_wait
                        streaming = route == "omnivoice" and provider.supports_streaming
                        try:
                            with (
                                self._inference(
                                    provider, cancel, options.timeout, overlap=source is not None,
                                    ollama_released=options.ollama_released if index == 0 else None,
                                ) as inference_cancel,
                                self.queue.events.activity("synthesis", response_id),
                            ):
                                if streaming:
                                    first = True
                                    leftover = b""
                                    length = 0
                                    for chunk in provider.stream_pcm(part, profile, inference_cancel):
                                        check_cancel(inference_cancel)
                                        chunk = leftover + chunk
                                        frame_size = provider.pcm_width * provider.pcm_channels
                                        aligned = len(chunk)//frame_size*frame_size
                                        leftover, chunk = chunk[aligned:], chunk[:aligned]
                                        if not chunk:
                                            continue
                                        if first:
                                            self.metrics["first_audio_seconds"] = monotonic()-started if index == 0 else self.metrics["first_audio_seconds"]
                                            put(("start", job, provider.pcm_rate, provider.pcm_channels, provider.pcm_width))
                                            if index == 0 and options.on_first_audio:
                                                options.on_first_audio()
                                            first = False
                                            any_output = True
                                        length += len(chunk)
                                        if length > 12*1024**2:
                                            raise AudioError("buffer_limit", "Trecho PCM excede o limite.")
                                        chunk_size = (16384 // frame_size) * frame_size
                                        for j in range(0, len(chunk), chunk_size):
                                            put(("pcm", chunk[j:j+chunk_size]))
                                    if first or leftover:
                                        raise AudioError("invalid_audio", "Fluxo PCM inválido.")
                                    duration = length / (provider.pcm_rate * provider.pcm_channels * provider.pcm_width)
                                else:
                                    wav = provider.audio(part, profile, inference_cancel)
                                    duration = self._validate_wav(wav)
                                    if index == 0:
                                        self.metrics["first_audio_seconds"] = monotonic()-started
                                    put(("wav", job, wav))
                                    if index == 0 and options.on_first_audio:
                                        options.on_first_audio()
                                    any_output = True
                                elapsed = max(0, monotonic()-began-(buffer_wait-previous_wait))
                                if index == 0 and streaming:
                                    logging.getLogger("voice.omnivoice").info(
                                        "Primeiro trecho em %s: %.2fs até o primeiro áudio.", provider.active_device,
                                        self.metrics["first_audio_seconds"],
                                    )
                                total_generation += elapsed
                                total_audio += duration
                                self.metrics.update(generation_seconds=total_generation, audio_seconds=total_audio,
                                                    rtf=total_generation/total_audio)
                                if getattr(provider, "initialization_seconds", None) is not None:
                                    self.metrics["initialization_seconds"] = provider.initialization_seconds
                                if getattr(provider, "runtime_notice", None):
                                    self.notice = provider.runtime_notice
                            if streaming:
                                put(("end_pcm",))
                            index += 1
                            break
                        except (AudioError, OSError, subprocess.SubprocessError) as exc:
                            recoverable = isinstance(exc, (OSError, subprocess.SubprocessError)) or getattr(exc, "code", "") in {
                                "startup_failed", "unsupported_runtime", "server_steps_unsupported", "inference_failed", "resource_busy"
                            }
                            if index == 0 and not any_output and recoverable and candidate_index+1 < len(candidates) and not cancel.is_set():
                                candidate_index += 1
                                self.notice = "OmniVoice indisponível. Usando o Chatterbox autorizado."
                                continue
                            raise
                put(("done",))
            except Exception as exc:
                if not cancel.is_set():
                    put(("error", exc))
            finally:
                self.active_job = None
        producer = Thread(target=produce, daemon=True, name="speech-synthesis")
        producer.start()
        complete = False
        try:
            while True:
                item = get()
                if item[0] == "done":
                    self.queue.remember(replay if replay_size <= 8*1024**2 else [], options.volume, options.output_device, cancel)
                    complete = True
                    return True
                if item[0] == "error":
                    raise item[1]
                if item[0] == "wav":
                    data = item[2]
                    self.queue.play(data, cancel, options.volume, options.output_device)
                    replay_size += len(data)
                    if replay_size <= 8*1024**2:
                        replay.append(("wav", data))
                    if item[1].voice.pause_ms and (prepared is None or item[1].sentence_index+1 < len(prepared)):
                        cancel.wait(item[1].voice.pause_ms/1000)
                elif item[0] == "start":
                    captured = bytearray()
                    def packets():
                        nonlocal replay_size
                        while True:
                            next_item = get()
                            if next_item[0] == "end_pcm":
                                return
                            if next_item[0] == "error":
                                raise next_item[1]
                            if next_item[0] != "pcm":
                                raise AudioError("audio_order", "Ordem de áudio inválida.")
                            data = next_item[1]
                            replay_size += len(data)
                            if replay_size <= 8*1024**2:
                                captured.extend(data)
                            yield data
                    self.queue.play_pcm(packets(), cancel, options.volume, options.output_device,
                                        rate=item[2], channels=item[3], width=item[4])
                    if replay_size <= 8*1024**2:
                        replay.append(("pcm", bytes(captured)))
                    if item[1].voice.pause_ms and (prepared is None or item[1].sentence_index+1 < len(prepared)):
                        cancel.wait(item[1].voice.pause_ms/1000)
        finally:
            if producer.is_alive():
                if not complete:
                    cancel.set()
                producer.join(timeout=2)

    def speak_async(self, text, options=None, response_id=None):
        if options is None:
            from app.voice.settings import audio_settings
            options = audio_settings.current.options()
        response_id = response_id or uuid.uuid4().hex
        return self._submit_response(text, options, response_id)

    def speak_stream(self, first, options, response_id):
        stream = SpeechStream(self, response_id)
        stream.append(first)
        stream.future = self._submit_response(None, options, response_id, source=stream)
        return stream

    def _submit_response(self, text, options, response_id, *, source=None):
        self.cancel_warmup()
        self.notice = None
        candidates = self._candidates(options)
        with self.guard:
            if response_id in self.seen:
                raise AudioError("duplicate", "Esta resposta já foi enviada para fala.")
            future = self.queue.submit(
                lambda cancel: self._play_response(text, options, response_id, candidates, cancel, source=source),
                response_id=response_id,
            )
            self.seen.append(response_id)
            return future

    def speak(self, text, options=None):
        return self.speak_async(text, options).result()

    def close(self):
        self.stop_idle.set()
        self.cancel_warmup()
        self.queue.close()
        self.resources.close()


tts_engine = TTSProviderManager()
atexit.register(tts_engine.close)
