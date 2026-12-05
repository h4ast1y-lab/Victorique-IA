import asyncio
import atexit
from contextlib import aclosing
from dataclasses import replace
import json
import logging
import os
import re
import uuid
from pathlib import Path
from threading import Event
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from app.config import settings, DATA_DIR, DOCS_DIR, BASE_DIR, VALID_BACKENDS
from app.memory.database import init_db, get_connection, get_setting, saved_backend
from app.memory.conversation_store import conversation_store
from app.memory.memory_store import memory_store
from app.memory.project_store import project_store
from app.core.personality import personality_manager
from app.core import preferences
from app.core.avatar_protocol import EXPRESSIONS, avatar_manifest
from app.core import avatar_photo
from app.core import attachments as chat_attachments
from app.core.sse import sse_event
from app.core.assistant import assistant_engine
from app.core.backup import create_backup, list_backups, backup_path, restore_backup
from app.models.ollama_client import ollama_client
from app.models.llama_vision import OLLAMA_VISION_MODEL
from app.models.api_client import ApiConfiguration, api_client
from app.models.llama_cpp_client import llama_cpp_client
from app.models.llama_cpp_server_client import llama_cpp_server
from app.rag.vector_store import vector_store
from app.rag.document_loader import document_loader
from app.security.permissions import security_manager
from app.tools.registry import tool_registry
from app.tools import organizer
from app.life.service import life_service
from app.mascot.bus import mascot_bus
from app.spotify.bridge import MAX_BYTES as SPOTIFY_MAX_BYTES, SPOTIFY_ORIGINS, bridge as spotify_bridge
from app.spotify.watcher import spotify_watcher
from app.library import activity as library_activity, sections as library_sections
from app.library import presence as library_presence_mod
from app.library import editing as library_editing
from app.voice import tts_engine, stt_engine
from app.voice.runtime import AudioError
from app.voice.translation import LocalTranslationProvider
from app.voice.provider import SpeechOptions
from app.voice.resources import scheduler
from app.voice.recording import recordings, devices
from app.voice.cache import AudioCache
from app.voice.events import audio_events
from app.voice.speech_text import strip_private_blocks, streaming_boundary
from app.voice.chat_lead import ChatLead
from app.core.deep_thinking import THOUGHT_ONLY_NOTE
from app.voice.profiles import (
    Identity, ENGINES, EMOTIONS, CHATTERBOX_PRESETS,
    prepare_import, import_authorized_reference, reference_path,
)
from app.voice.profiles import OMNIVOICE_PROFILE_ID
from app.voice.install import COMPONENTS, voice_installation

# Initialize database schema on startup
init_db()
preferences.apply_to_settings()
from app.voice.settings import audio_settings, VoiceSettings, diagnostics as audio_diagnostics, simulate_queue, download_official_omni_asset
try:
    library_sections.apply_authorization()  # each Biblioteca section is an authorized folder
except Exception:
    logging.getLogger(__name__).exception("Biblioteca: seções não autorizadas")


app = FastAPI(title=settings.app_name, version=settings.version)

@app.on_event("startup")
async def preload_voice():
    from threading import Thread
    def warm_voice():
        # Let llama-server finish reserving VRAM before choosing the voice device.
        while llama_cpp_server.status()["starting"]:
            if tts_engine.stop_idle.wait(.25):
                return
        tts_engine.preload_omnivoice()

    Thread(target=warm_voice, daemon=True, name="omnivoice-preload").start()

CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _local_hosts() -> set:
    import os
    hosts = {"127.0.0.1", "localhost", "::1"}
    if os.environ.get("ASSISTANT_TESTING") == "1":
        hosts.add("testserver")
    return hosts


def _local_origins() -> set:
    origins = set(settings.allowed_origins)
    origins.add(f"http://127.0.0.1:{settings.port}")
    origins.add(f"http://localhost:{settings.port}")
    return origins


SPOTIFY_BRIDGE_PATH = "/api/spotify/bridge"


def _spotify_cors(origin: str, preflight: bool = False) -> Dict[str, str]:
    """Spotify's page may post to the bridge (and only there); see app/spotify/bridge.py."""
    headers = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
    if preflight:
        headers.update({
            "Access-Control-Allow-Methods": "POST",
            "Access-Control-Allow-Headers": "content-type",
            "Access-Control-Allow-Private-Network": "true",
            "Access-Control-Max-Age": "600",
        })
    return headers


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    """
    Blocks DNS-rebinding (unexpected Host) and cross-site browser requests
    (unexpected Origin) before any endpoint runs. No external CORS is allowed,
    except Spotify's own page on the Spicetify bridge (token-checked there).
    """
    raw_host = request.headers.get("host", "")
    host = raw_host.split(":")[0].strip("[]").lower()
    if host and host not in _local_hosts():
        return JSONResponse({"detail": "Host não permitido."}, status_code=400)

    origin = request.headers.get("origin")
    spotify = bool(origin) and origin in SPOTIFY_ORIGINS and request.url.path == SPOTIFY_BRIDGE_PATH
    if origin and origin not in _local_origins() and not spotify:
        return JSONResponse({"detail": "Origem não permitida."}, status_code=403)
    if spotify and request.method == "OPTIONS":
        return Response(status_code=204, headers=_spotify_cors(origin, preflight=True))

    response = await call_next(request)
    if spotify:
        response.headers.update(_spotify_cors(origin))
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = CSP
    if request.url.path == "/" or request.url.path.startswith("/ui"):
        # The page and its scripts change together; a cached index.html with a
        # newer script would reference elements that do not exist yet.
        response.headers["Cache-Control"] = "no-store"
    return response


# ----------------- Models & Schemas -----------------
class ChatRequest(BaseModel):
    conversation_id: Optional[str] = ""
    # May be empty when the message carries only attachments.
    message: str = ""
    # Ids from POST /api/chat/attachments (images/documents that stay in the chat).
    attachments: List[str] = Field(default_factory=list, max_length=10)
    model: Optional[str] = None
    backend: Optional[str] = None  # "ollama", "llama-cpp", "llama-cpp-server", "claude-code", "codex"
    project_id: Optional[str] = None
    personality_id: Optional[str] = None
    enable_rag: bool = True
    deep_thinking: bool = False
    reasoning_level: Literal["light", "medium", "high", "maximum"] = "medium"
    conversation_language: Literal["pt", "ja"] | None = None
    voice: Optional[dict] = None
    auto_web: bool | None = None

class ConversationCreate(BaseModel):
    title: Optional[str] = "Nova Conversa"
    project_id: Optional[str] = None
    personality_id: Optional[str] = None

class ConversationUpdate(BaseModel):
    title: str

class PersonalityCreate(BaseModel):
    id: Optional[str] = None
    name: str
    system_instructions: str
    description: Optional[str] = ""
    tone: Optional[str] = "prestativo"
    formality: Optional[int] = 3
    objectivity: Optional[int] = 4
    detail_level: Optional[int] = 3
    is_default: Optional[bool] = False
    avatar: Optional[str] = ""
    emoji_level: Optional[int] = 2

class MemoryCreate(BaseModel):
    category: str
    content: str
    project_id: Optional[str] = None

class MemoryUpdate(BaseModel):
    content: str
    category: Optional[str] = None
    is_active: Optional[bool] = None

class ProjectCreate(BaseModel):
    name: str
    description: Optional[str] = ""
    instructions: Optional[str] = ""

class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    instructions: Optional[str] = None

class ProjectArchive(BaseModel):
    archived: bool = True

class AuthorizeActionRequest(BaseModel):
    action_id: str
    approved: bool

class ToolExecuteRequest(BaseModel):
    tool_name: str
    parameters: Dict[str, Any]
    # Kept for API compatibility. It is NEVER trusted by the backend.
    authorized: Optional[bool] = False

class BackupCreate(BaseModel):
    label: Optional[str] = "manual"

class BackupRestoreRequest(BaseModel):
    name: str
    confirm: bool = False

class SettingsUpdate(BaseModel):
    default_model: Optional[str] = None
    default_backend: Optional[str] = None


class SpeechSelection(BaseModel):
    language: Literal["pt", "ja"] = "pt"
    route: Literal["auto", "omnivoice", "chatterbox", "disabled"] = "auto"
    allow_fallback: bool = False
    emotion: str = "auto"
    volume: float = Field(default=1, ge=0, le=1)
    output_device: int | None = Field(default=None, ge=0)
    timeout: float = Field(default=120, ge=5, le=300)
    interrupt: bool = True
    profile_id: str | None = Field(default=None, max_length=64)
    fallback_profile_id: str | None = Field(default=None, max_length=64)
    intensity: float = Field(default=1, ge=0, le=1)
    refinement_steps: Literal[4, 8, 16, 32] | None = None
    exaggeration: float | None = Field(default=None, ge=0, le=2)
    cfg_weight: float | None = Field(default=None, ge=0, le=1)

    def snapshot(self, backend, model):
        values = self.model_dump()
        persisted = audio_settings.current
        for name in ("language", "route", "profile_id", "fallback_profile_id", "allow_fallback",
                     "volume", "output_device", "interrupt", "timeout", "intensity", "exaggeration", "cfg_weight"):
            if name not in self.model_fields_set:
                values[name] = getattr(persisted, name)
        if values["refinement_steps"] is None:
            values["refinement_steps"] = audio_settings.current.refinement
        return SpeechOptions(**values, backend=backend, model=model)


class TTSSpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=24000)
    async_: Optional[bool] = False
    voice: SpeechSelection = Field(default_factory=SpeechSelection)
    response_id: str | None = None
    spontaneous: bool = False


class STTListenRequest(BaseModel):
    timeout: Optional[float] = 5.0
    phrase_time_limit: Optional[float] = 15.0
    language: Literal["auto", "pt", "ja", "en"] | None = None


class STTTranscribeRequest(BaseModel):
    file_path: str
    language: Literal["auto", "pt", "ja", "en"] | None = None
    model: str | None = None


class LlamaCppLoadRequest(BaseModel):
    model_path: str
    n_ctx: Optional[int] = None


def _get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    return get_setting(key, default)


def _set_setting(key: str, value: str):
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """,
            (key, value),
        )


def _current_model() -> str:
    return _get_setting("default_model", settings.default_model) or settings.default_model


def _current_backend() -> str:
    """Mode saved from the UI (settings table), else the env/config default."""
    return saved_backend()


LLAMA_MODES = ("llama-cpp", "llama-cpp-server")

# O llama-server carrega o GGUF ao iniciar. O Ollama serve separadamente.
if settings.llama_cpp_auto_start and _current_backend() in LLAMA_MODES:
    llama_cpp_server.start_in_background(wait_seconds=180)
# Encerra o llama-server iniciado por este app ao sair (libera a VRAM).
atexit.register(llama_cpp_server.stop)


async def _prepare_local_models(backend: str, *, force_stop_server: bool = False) -> None:
    """Called under the inference scheduler, before loading the selected engine."""
    use_library = backend == "llama-cpp-library" or (
        backend == "llama-cpp" and llama_cpp_client.available
    )
    if backend not in LLAMA_MODES or use_library:
        if force_stop_server or llama_cpp_server.resident:
            await asyncio.to_thread(llama_cpp_server.stop)
    if not use_library and llama_cpp_client.available:
        await asyncio.to_thread(llama_cpp_client.unload)
    if backend != "ollama":
        await ollama_client.unload_chat_models()


async def _follow_mode_change(previous: str, backend: str) -> None:
    was_local = previous in LLAMA_MODES
    is_local = backend in LLAMA_MODES
    await _prepare_local_models(backend, force_stop_server=was_local and not is_local)
    if (is_local and settings.llama_cpp_auto_start and not was_local
            and not (backend == "llama-cpp" and llama_cpp_client.available)):
        llama_cpp_server.start_in_background(wait_seconds=180)


def _claude_sdk_installed() -> bool:
    import importlib.util
    return importlib.util.find_spec("claude_agent_sdk") is not None


# ----------------- System & Health -----------------
@app.get("/api/ping")
async def ping():
    """Liveness only: answers at once, without probing models or engines."""
    return {"status": "ok"}


@app.get("/api/health")
async def health_check():
    active = _current_model()
    backend = _current_backend()
    # The UI asks every 30 s. Ollama is only probed in Ollama mode: elsewhere
    # (Claude Code, Codex, llama.cpp) each probe of an absent Ollama cost ~2 s.
    ollama_ok: Optional[bool] = None
    ollama_version = None
    models: List[Dict[str, Any]] = []
    if backend == "ollama":
        ollama_version = await ollama_client.get_version()
        ollama_ok = ollama_version is not None
        models = await ollama_client.list_models() if ollama_ok else []
    names = [m.get("name", "") for m in models]
    if backend in ("llama-cpp", "llama-cpp-server"):
        backend_ok = llama_cpp_server.available or llama_cpp_client.available
    elif backend == "claude-code":
        backend_ok = _claude_sdk_installed()
    elif backend == "codex":
        from app.codex import backend as codex_module
        backend_ok = codex_module.find_codex() is not None
    elif backend == "api":
        provider = api_client.public()
        backend_ok = provider["configured"]
        active = provider["model"]
    else:
        backend_ok = bool(ollama_ok)
    return {
        "status": "healthy" if backend_ok else "degraded",
        "active_backend": backend,
        "app_name": settings.app_name,
        "ollama_online": ollama_ok,
        "ollama_version": ollama_version,
        "models_count": len(models),
        "default_model": active,
        "default_model_installed": active in names if ollama_ok else None,
        "tool_calling_enabled": settings.tool_calling_enabled,
        "tools_count": len(tool_registry.tools),
        "ocr": document_loader.ocr.status(),
        "tts": tts_engine.status(),
        "stt": stt_engine.status(),
        "llama_cpp": llama_cpp_client.status(),
        "llama_cpp_server": llama_cpp_server.status(),
    }

@app.get("/api/models")
async def list_models():
    models = await ollama_client.list_models()
    return {"models": models, "active_default": _current_model()}


@app.get("/api/model-provider")
async def get_model_provider():
    return await asyncio.to_thread(api_client.public)


@app.put("/api/model-provider")
async def save_model_provider(request: Request):
    try:
        config = ApiConfiguration.model_validate(await request.json())
        async with scheduler.inference_async("model_switch"):
            return await asyncio.to_thread(api_client.save, config)
    except ValueError as exc:
        raise HTTPException(422, "Confira a URL HTTPS ou local, o identificador do modelo e a chave de API.") from exc
    except OSError as exc:
        raise HTTPException(500, "Não consegui salvar a configuração protegida neste computador.") from exc

@app.get("/api/settings")
async def get_settings():
    return {
        "default_model": _current_model(),
        "default_backend": _current_backend(),
        "available_backends": list(VALID_BACKENDS),
        "max_context_tokens": settings.max_context_tokens,
        "max_output_tokens": settings.max_output_tokens,
        "authorization_ttl_seconds": settings.authorization_ttl_seconds,
    }

@app.post("/api/settings")
async def update_settings(req: SettingsUpdate):
    if req.default_model is not None:
        name = req.default_model.strip()
        if not name or len(name) > 120 or not re.fullmatch(r"[A-Za-z0-9._:/-]+", name):
            raise HTTPException(status_code=400, detail="Nome de modelo inválido.")
        _set_setting("default_model", name)
        settings.default_model = name
    if req.default_backend is not None:
        backend = req.default_backend.strip().lower()
        if backend not in VALID_BACKENDS:
            raise HTTPException(status_code=400, detail="Modo inválido.")
        async with scheduler.inference_async("model_switch"):
            previous = _current_backend()
            if backend != previous:
                try:
                    await _follow_mode_change(previous, backend)
                except RuntimeError as exc:
                    raise HTTPException(503, str(exc)) from exc
                _set_setting("default_backend", backend)
    return {
        "status": "updated",
        "default_model": _current_model(),
        "default_backend": _current_backend(),
    }


@app.get("/api/preferences")
async def get_preferences():
    return preferences.load()


@app.post("/api/preferences")
async def update_preferences(changes: Dict[str, Any]):
    try:
        if "max_context_tokens" in changes:
            async with scheduler.inference_async("model_switch"):
                return await asyncio.to_thread(preferences.update, changes)
        return preferences.update(changes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/claude-code/status")
async def claude_code_status():
    installed = _claude_sdk_installed()
    cli_path = None
    last_error = None
    if installed:
        import claude_agent_sdk
        bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude.exe"
        cli_path = str(bundled) if bundled.is_file() else None
        try:  # filled by the Claude Code backend once it exists and has run
            from app.claude_code.backend import claude_code_backend
            last_error = claude_code_backend.last_error
        except ImportError:
            last_error = None
    return {
        "sdk_installed": installed,
        "cli_path": cli_path,
        "workspace": settings.claude_code_workspace,
        "model": settings.claude_code_model,
        "last_error": last_error,
    }


@app.get("/api/codex/status")
async def codex_status():
    """Is the Codex CLI here? Nothing is ever installed automatically."""
    from app.codex import backend as codex_module
    command = codex_module.find_codex()
    return {
        "installed": command is not None,
        "command": " ".join(command) if command else None,
        "workspace": settings.codex_workspace,
        "model": settings.codex_model,
        "sandbox": "read-only",
        "last_error": codex_module.codex_backend.last_error,
        "install": codex_module.INSTALL_STEPS,
    }


# ----------------- Voz (TTS / STT) -----------------
@app.get("/api/tts/status")
async def tts_status():
    result = tts_engine.status()
    result["configured"] = audio_settings.configured(audio_settings.current)
    result["available"] = result["enabled"] and result["configured"]
    result["demo_available"] = (DATA_DIR / "voice/victorique.wav").is_file()
    return result


@app.post("/api/tts/speak")
async def tts_speak(req: TTSSpeakRequest):
    if not settings.tts_enabled:
        raise HTTPException(status_code=400, detail="TTS está desativado.")
    if req.spontaneous and not settings.tts_spontaneous_enabled:
        raise HTTPException(400, "A fala espontânea permanece desativada.")
    if not tts_engine.available:
        raise HTTPException(
            status_code=503,
            detail="Motor TTS local indisponível. Consulte /api/tts/status.",
        )
    try:
        options = req.voice.snapshot(_current_backend(), _current_model())
        future = tts_engine.speak_async(req.text, options, req.response_id)
        if req.async_:
            return {"status": "speaking_async"}
        await asyncio.wrap_future(future)
        return {"status": "spoken"}
    except AudioError as exc:
        raise HTTPException(503, exc.detail()) from exc


@app.post("/api/tts/cancel")
async def tts_cancel():
    tts_engine.queue.stop()
    return {"status": "cancelled"}


@app.post("/api/tts/control/{action}")
async def tts_control(action: Literal["pause", "resume", "stop", "replay", "clear"]):
    queue = tts_engine.queue
    try:
        if action == "pause":
            queue.paused.set()
        elif action == "resume":
            queue.paused.clear()
        elif action == "replay":
            if not settings.tts_enabled:
                raise AudioError("disabled", "TTS está desativado.")
            queue.replay()
        elif action == "clear":
            queue.clear()
        else:
            queue.stop()
    except AudioError as exc:
        raise HTTPException(409, exc.detail()) from exc
    return {"status": action}


class AudioSettingsRequest(BaseModel):
    settings: VoiceSettings
    activate: bool = False


@app.get("/api/voice/settings")
async def get_audio_settings():
    return await asyncio.to_thread(audio_settings.get)


@app.post("/api/voice/settings")
async def save_audio_settings(req: AudioSettingsRequest):
    try:
        return await asyncio.to_thread(audio_settings.update, req.settings, activate=req.activate)
    except AudioError as exc:
        raise HTTPException(400, exc.detail()) from exc
    except OSError as exc:
        raise HTTPException(400, "Não foi possível salvar os caminhos/configurações locais.") from exc


@app.get("/api/voice/diagnostics")
async def voice_diagnostics():
    return await asyncio.to_thread(audio_diagnostics)


class VoiceInstallRequest(BaseModel):
    component: str = Field(max_length=24)
    authorized: bool = False


@app.get("/api/voice/installation")
async def voice_installation_status():
    return voice_installation.get()


@app.post("/api/voice/installation", status_code=202)
async def voice_installation_start(req: VoiceInstallRequest):
    if req.component not in COMPONENTS:
        raise HTTPException(422, "Componente de voz desconhecido.")
    try:
        return voice_installation.start(req.component, authorized=req.authorized)
    except AudioError as exc:
        raise HTTPException(409 if exc.code == "installation_busy" else 400, exc.detail()) from exc


class OmniPreviewRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    language: Literal["pt", "ja"] = "pt"


@app.post("/api/voice/omnivoice/preview")
def voice_omni_preview(req: OmniPreviewRequest):
    current = audio_settings.current
    profile_id = current.profile_id if current.route in {"omnivoice", "auto"} else None
    options = replace(current.options(), route="omnivoice",
                      language=req.language, profile_id=profile_id or OMNIVOICE_PROFILE_ID)
    try:
        wav = tts_engine.audio(req.text, options=options, preview=True)
    except AudioError as exc:
        raise HTTPException(503, exc.detail()) from exc
    return Response(wav, media_type="audio/wav", headers={"Cache-Control": "no-store"})


class AudioDownloadRequest(BaseModel):
    asset: Literal["Q8_0", "Q4_K_M", "F32"]
    authorized: bool = False


@app.post("/api/voice/install-asset")
async def install_audio_asset(req: AudioDownloadRequest):
    try:
        return await asyncio.to_thread(download_official_omni_asset, req.asset, authorized=req.authorized)
    except AudioError as exc:
        raise HTTPException(400, exc.detail()) from exc


@app.post("/api/voice/simulate-queue")
async def voice_queue_simulation():
    return await asyncio.to_thread(simulate_queue)


@app.get("/api/voice/resources")
async def voice_resources():
    return await asyncio.to_thread(scheduler.status)


@app.get("/api/voice/activity")
async def voice_activity(after: int | None = None):
    state = audio_events.snapshot(after)
    job = tts_engine.active_job
    if job and job.provider == "omnivoice":
        state["device"] = tts_engine.providers[0].active_device
    return state


@app.get("/api/voice/profiles")
async def voice_profiles():
    try:
        return {"profiles": tts_engine.identity_store.public(), "models": ENGINES,
                "emotions": EMOTIONS, "chatterbox_presets": CHATTERBOX_PRESETS}
    except AudioError as exc:
        raise HTTPException(503, exc.detail()) from exc


@app.post("/api/voice/profiles")
async def voice_save_profile(profile: Identity):
    # Metadata only. This route does not read, import, or encode references.
    try:
        await asyncio.to_thread(tts_engine.identity_store.save, profile)
        return {"id": profile.id, "status": "prepared"}
    except AudioError as exc:
        raise HTTPException(400, exc.detail()) from exc


@app.delete("/api/voice/profiles/{profile_id}")
async def voice_remove_profile(profile_id: str):
    def remove():
        store = tts_engine.identity_store
        with audio_settings.lock, store.lock:
            identity = store.all().get(profile_id)
            if identity is None or identity.provider != "omnivoice" or profile_id == OMNIVOICE_PROFILE_ID:
                return store.remove_omnivoice(profile_id)
            current = audio_settings.current
            changes = {}
            if current.profile_id == profile_id:
                changes["profile_id"] = OMNIVOICE_PROFILE_ID if current.route in {"auto", "omnivoice"} else None
            if current.fallback_profile_id == profile_id:
                changes["fallback_profile_id"] = None
            if changes:
                updated = current.model_copy(update=changes)
                if updated.enabled and not audio_settings.configured(updated):
                    updated = updated.model_copy(update={"enabled": False, "spontaneous": False})
                audio_settings.update(updated)
            store.remove_omnivoice(profile_id)

    try:
        await asyncio.to_thread(remove)
    except AudioError as exc:
        raise HTTPException(404 if exc.code == "profile_missing" else 400, exc.detail()) from exc
    return {"status": "removed"}


class ReferencePlanRequest(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    provider: Literal["omnivoice", "chatterbox"]
    transcript: str | None = Field(default=None, max_length=4000)
    authorized: bool = False


@app.post("/api/voice/profiles/prepare-import")
async def voice_prepare_reference(req: ReferencePlanRequest):
    try:
        plan = prepare_import(req.path, req.provider, req.transcript, req.authorized)
        return {"status": "prepared", "destination": plan.destination}
    except AudioError as exc:
        raise HTTPException(400, exc.detail()) from exc


class ReferenceImportRequest(ReferencePlanRequest):
    confirmed: bool = False


@app.post("/api/voice/profiles/import-reference")
async def voice_import_reference(req: ReferenceImportRequest, request: Request):
    # A future explicit user action only; no import on setup, diagnostics or activation.
    if settings.tts_enabled or not req.authorized or not req.confirmed:
        raise HTTPException(400, "Desative a síntese e confirme a autorização antes de importar.")
    try:
        plan = prepare_import(req.path, req.provider, req.transcript, req.authorized)
        result = await asyncio.to_thread(import_authorized_reference, plan, DATA_DIR/"voice"/"references",
                                         confirm=req.confirmed)
    except AudioError as exc:
        raise HTTPException(400, exc.detail()) from exc
    except Exception as exc:
        raise HTTPException(400, "Não foi possível importar o arquivo de voz autorizado.") from exc
    transcript = result.transcript
    transcription_error = None
    if not transcript:
        try:
            transcript = await _transcribe_profile_reference(request, result.audio)
        except HTTPException as exc:
            transcription_error = exc.detail
    return {"status": "imported", "destination": result.audio,
            "transcript": transcript, "transcription_error": transcription_error}


@app.get("/api/voice/profiles/imported-references")
def voice_imported_references():
    root = DATA_DIR / "voice/references"
    references = []
    for entry in root.glob("*.wav"):
        if re.fullmatch(r"[0-9a-f]{32}\.wav", entry.name):
            try:
                path = reference_path(root, entry.name, {".wav"})
                references.append({"name": entry.name, "imported_at": path.stat().st_mtime})
            except (AudioError, OSError):
                continue
    return {"references": sorted(references, key=lambda item: item["imported_at"], reverse=True)}


class ReferenceTranscriptionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    authorized: bool = False


@app.post("/api/voice/profiles/transcribe-reference")
async def voice_transcribe_reference(req: ReferenceTranscriptionRequest, request: Request):
    if not req.authorized:
        raise HTTPException(400, "Confirme a autorização de uso da referência.")
    return {"transcript": await _transcribe_profile_reference(request, req.name)}


async def _transcribe_profile_reference(request: Request, name: str):
    try:
        path = reference_path(DATA_DIR / "voice/references", name, {".wav"})
    except (AudioError, ValueError, OSError) as exc:
        raise HTTPException(400, "Selecione uma referência WAV importada.") from exc
    try:
        transcript = await _run_local_stt(
            request, stt_engine.transcrever_arquivo, str(path), language="auto",
            model_id=audio_settings.current.recognition_model,
        )
    except HTTPException as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("code") in {"whisper_unavailable", "unknown_model"}:
            raise HTTPException(503, "Faster Whisper indisponível. Verifique a instalação em Configurações → Voz.") from exc
        raise
    if not transcript:
        raise HTTPException(422, "Nenhuma fala reconhecida. Experimente outra amostra ou digite o texto ouvido.")
    if len(transcript) > 4000:
        raise HTTPException(422, "A transcrição passou de 4.000 caracteres. Use uma amostra mais curta.")
    return transcript


@app.post("/api/voice/cache/clear")
async def voice_cache_clear():
    return await asyncio.to_thread(AudioCache(DATA_DIR/"audio/cache").cleanup, True)


class VoiceTranslationRequest(BaseModel):
    text: str = Field(min_length=1, max_length=12000)


@app.post("/api/voice/translate-japanese")
async def translate_voice_japanese(req: VoiceTranslationRequest):
    provider = LocalTranslationProvider(_current_backend(), _current_model())
    try:
        async with asyncio.timeout(120):
            return {"text": await provider.japanese(req.text), "language": "ja"}
    except AudioError as exc:
        raise HTTPException(503, exc.detail()) from exc
    except TimeoutError as exc:
        raise HTTPException(504, {"code": "timeout", "message": "Tempo de tradução excedido."}) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(503, {"code": "translation_failed", "message": "Falha na tradução local."}) from exc


class VoiceLabRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1200)
    language: Literal["pt", "ja"] = "pt"
    emotion: str = "normal"
    voice: SpeechSelection | None = None


@app.post("/api/tts/audio")
def voice_lab_audio(req: VoiceLabRequest):
    if not settings.tts_enabled or not getattr(tts_engine, "audio", None) or not tts_engine.available:
        raise HTTPException(503, "O motor de voz está indisponível.")
    try:
        if req.voice is None:
            wav = tts_engine.audio(req.text, req.language, req.emotion)
        else:
            wav = tts_engine.audio(req.text, options=req.voice.snapshot(_current_backend(), _current_model()))
    except AudioError as exc:
        raise HTTPException(503, exc.detail()) from exc
    except Exception:
        logging.getLogger("voice").exception("Falha ao gerar amostra")
        raise HTTPException(503, "Falha ao gerar a voz local.")
    return Response(wav, media_type="audio/wav", headers={"Cache-Control":"no-store"})


@app.get("/api/tts/demo")
def voice_demo():
    wav = DATA_DIR / "voice" / "victorique.wav"
    if not wav.is_file():
        raise HTTPException(404, "Amostra ainda indisponível.")
    return FileResponse(wav, media_type="audio/wav")


@app.get("/api/stt/status")
async def stt_status():
    return stt_engine.status()


@app.get("/api/stt/devices")
async def stt_devices():
    try:
        choices = await asyncio.to_thread(devices)
    except (ImportError, OSError, AudioError):
        choices = []
    return {"devices": choices, "models": list(stt_engine.whisper.models())}


class RecordStart(BaseModel):
    device: int | None = Field(default=None, ge=0)
    language: Literal["pt", "ja", "auto"] = "pt"
    model: str | None = None


class RecordStop(BaseModel):
    retain: bool = False


@app.post("/api/stt/recording/start")
async def recording_start(req: RecordStart):
    if not settings.stt_enabled or not stt_engine.available:
        raise HTTPException(503, "Whisper indisponível.")
    if req.model and req.model not in stt_engine.whisper.models():
        raise HTTPException(400, "Modelo Whisper não instalado.")
    try:
        session_id = await asyncio.to_thread(recordings.start, req.device, req.language, req.model)
        return {"id": session_id, "status": "recording"}
    except AudioError as exc:
        raise HTTPException(409, exc.detail()) from exc


@app.post("/api/stt/recording/{session_id}/stop")
async def recording_stop(session_id: str, req: RecordStop, request: Request):
    try:
        data, rate, language, model = await asyncio.to_thread(recordings.take, session_id)
    except AudioError as exc:
        raise HTTPException(409, exc.detail()) from exc
    if req.retain and data:
        import wave
        directory = DATA_DIR/"voice"/"recordings"
        directory.mkdir(parents=True, exist_ok=True)
        with wave.open(str(directory/(uuid.uuid4().hex+".wav")), "wb") as output:
            output.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            output.writeframes(data)
    text = await _run_local_stt(request, stt_engine.transcrever_pcm, data, rate, language, model)
    return {"status": "ok" if text else "no_speech", "text": text or ""}


@app.post("/api/stt/recording/{session_id}/cancel")
async def recording_cancel(session_id: str):
    await asyncio.to_thread(recordings.cancel, session_id)
    return {"status": "cancelled"}


async def _run_local_stt(request: Request, operation, *args, **kwargs):
    cancel = Event()
    task = asyncio.create_task(asyncio.to_thread(operation, *args, cancel=cancel, **kwargs))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.2)
            if not task.done() and await request.is_disconnected():
                cancel.set()
                await asyncio.wait({task})
                break
        return task.result()
    except AudioError as exc:
        raise HTTPException(409 if exc.code == "cancelled" else 503, exc.detail()) from exc
    finally:
        cancel.set()


@app.post("/api/stt/listen")
async def stt_listen(req: STTListenRequest, request: Request):
    if not settings.stt_enabled:
        raise HTTPException(status_code=400, detail="STT está desativado.")
    if not stt_engine.available:
        raise HTTPException(
            status_code=503,
            detail="Whisper local indisponível. Consulte Configurações → Voz.",
        )
    if not stt_engine.microphone_available:
        raise HTTPException(
            status_code=503,
            detail=(
                "Microfone local indisponível. "
                "Use /api/stt/transcribe com um arquivo de áudio."
            ),
        )
    text = await _run_local_stt(
        request, stt_engine.ouvir, language=req.language,
        timeout=req.timeout or 5.0,
        phrase_time_limit=req.phrase_time_limit or 15.0,
    )
    if text is None:
        return {"status": "no_speech", "text": ""}
    return {"status": "ok", "text": text}


@app.post("/api/stt/transcribe")
async def stt_transcribe(req: STTTranscribeRequest, request: Request):
    if not settings.stt_enabled:
        raise HTTPException(status_code=400, detail="STT está desativado.")
    if not stt_engine.available:
        raise HTTPException(
            status_code=503,
            detail="Whisper local indisponível. Consulte Configurações → Voz.",
        )
    # Same rule as every file tool: only authorized folders, never protected ones.
    from app.security.path_guard import path_guard
    try:
        audio = path_guard.validate_and_resolve(req.file_path, must_exist=True)
    except (PermissionError, ValueError, FileNotFoundError, OSError) as e:
        raise HTTPException(status_code=403, detail=f"Arquivo de áudio não permitido: {e}")
    if not audio.is_file():
        raise HTTPException(status_code=400, detail="O caminho não é um arquivo de áudio.")
    text = await _run_local_stt(request, stt_engine.transcrever_arquivo, str(audio),
                                language=req.language, model_id=req.model)
    if text is None:
        return {"status": "no_speech", "text": ""}
    return {"status": "ok", "text": text}


@app.post("/api/stt/upload-audio")
async def stt_upload_audio(request: Request, file: UploadFile = File(...),
                           language: Literal["auto", "pt", "ja", "en"] | None = Form(None),
                           model: str | None = Form(None)):
    """
    Recebe arquivo de áudio gravado diretamente pelo frontend (microfone do navegador/WebView2)
    e executa o reconhecimento de voz localmente.
    """
    if not settings.stt_enabled:
        raise HTTPException(status_code=400, detail="STT está desativado.")
    if not stt_engine.available:
        raise HTTPException(
            status_code=503,
            detail="Whisper local indisponível. Consulte Configurações → Voz.",
        )
    import tempfile
    suffix = Path(file.filename or "audio.wav").suffix.lower() or ".wav"
    if suffix not in {".wav", ".mp3", ".ogg", ".webm", ".m4a", ".flac", ".aac", ".mp4"}:
        raise HTTPException(400, "Formato de áudio inválido.")
    max_mb = min(settings.max_upload_mb, 16)
    max_bytes = max_mb * 1024 * 1024
    written = 0
    with tempfile.TemporaryDirectory(prefix="victorique-audio-") as directory:
        tmp_path = Path(directory) / ("audio" + suffix)
        with tmp_path.open("wb") as tmp:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Áudio maior que o limite de {max_mb} MiB.",
                    )
                tmp.write(chunk)
        if not written:
            raise HTTPException(400, "Gravação vazia.")
        text = await _run_local_stt(request, stt_engine.transcrever_arquivo, str(tmp_path),
                                    language=language, model_id=model)
        return {"status": "ok" if text else "no_speech", "text": text or ""}


# ----------------- llama.cpp (backend alternativo) -----------------
@app.get("/api/llama-cpp/status")
async def llama_cpp_status():
    return llama_cpp_client.status()


@app.post("/api/llama-cpp/load")
async def llama_cpp_load(req: LlamaCppLoadRequest):
    # (Used to check settings.llama_cpp_enabled, a setting that never existed:
    # every call ended in a 500.) Loading takes long and blocks: in a thread.
    n_ctx = req.n_ctx or settings.llama_cpp_n_ctx
    async with scheduler.inference_async("model_switch"):
        try:
            await _prepare_local_models("llama-cpp-library")
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        ok = await asyncio.to_thread(llama_cpp_client.load_model, req.model_path, n_ctx=n_ctx)
    if not ok:
        raise HTTPException(status_code=400, detail=llama_cpp_client._init_error or "Falha ao carregar modelo.")
    return {"status": "loaded", "model_path": req.model_path, "n_ctx": n_ctx}


# ----------------- llama.cpp server (backend padrão) -----------------
class LlamaCppServerStartRequest(BaseModel):
    wait_seconds: Optional[int] = 60


@app.get("/api/llama-cpp-server/status")
async def llama_cpp_server_status():
    return llama_cpp_server.status()


@app.post("/api/llama-cpp-server/start")
async def llama_cpp_server_start(req: LlamaCppServerStartRequest):
    async with scheduler.inference_async("model_switch"):
        try:
            await _prepare_local_models("llama-cpp-server")
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        ok = await asyncio.to_thread(llama_cpp_server.start, req.wait_seconds or 60)
    if not ok:
        raise HTTPException(
            status_code=400, detail=llama_cpp_server._init_error or "Falha ao iniciar servidor."
        )
    return {"status": "started", "base_url": llama_cpp_server.base_url}


@app.post("/api/llama-cpp-server/stop")
async def llama_cpp_server_stop():
    async with scheduler.inference_async("model_switch"):
        await asyncio.to_thread(llama_cpp_server.stop)
    return {"status": "stopped"}

# ----------------- Chat (Streaming) -----------------
@app.post("/api/chat/attachments")
async def upload_chat_attachment(file: UploadFile = File(...)):
    """Image or document for the next message. Stays in the chat, never in Documentos."""
    try:
        return await asyncio.to_thread(
            chat_attachments.save_upload, file.file, file.filename or "", file.content_type
        )
    except chat_attachments.AttachmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/chat/attachments/{att_id}")
async def get_chat_attachment(att_id: str, download: bool = False):
    row = chat_attachments.get(att_id)
    path = chat_attachments.path_of(row) if row else None
    if not row or not path.is_file():
        raise HTTPException(status_code=404, detail="Anexo não encontrado.")
    inline = row["kind"] == "image" and not download
    return FileResponse(
        str(path),
        media_type=row.get("mime") or "application/octet-stream",
        filename=row["name"],
        content_disposition_type="inline" if inline else "attachment",
        # no-cache: revalidated each time (ETag), so a deleted chat's images vanish.
        headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"},
    )


@app.post("/api/chat/attachments/{att_id}/open")
async def open_chat_attachment(att_id: str):
    """Opens the file in its Windows program (Word, Excel, the photo viewer...)."""
    row = chat_attachments.get(att_id)
    path = chat_attachments.path_of(row) if row else None
    if not row or not path.is_file():
        raise HTTPException(status_code=404, detail="Anexo não encontrado.")
    starter = getattr(os, "startfile", None)
    if starter is None:
        raise HTTPException(status_code=501, detail="Abrir arquivos só funciona no Windows.")
    try:
        await asyncio.to_thread(starter, str(path))
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Não consegui abrir: {exc}")
    return {"status": "opened"}


@app.delete("/api/chat/attachments/{att_id}")
async def discard_chat_attachment(att_id: str):
    """Removes an attachment that was uploaded but not sent (the chip's x)."""
    row = chat_attachments.get(att_id)
    if not row:
        raise HTTPException(status_code=404, detail="Anexo não encontrado.")
    if row.get("conversation_id"):
        raise HTTPException(status_code=409, detail="Esse anexo já faz parte de uma conversa.")
    chat_attachments.discard(att_id)
    return {"status": "deleted"}


@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest, request: Request):
    try:
        selection = SpeechSelection.model_validate(req.voice or {})
    except ValidationError as exc:
        raise HTTPException(422, "Configuração de voz inválida.") from exc
    if len(req.message) > settings.max_message_chars:
        raise HTTPException(status_code=413, detail="Mensagem longa demais.")
    if not req.message.strip() and not req.attachments:
        raise HTTPException(status_code=422, detail="Escreva uma mensagem ou anexe um arquivo.")

    conv = None
    if req.conversation_id:
        conv = conversation_store.get_conversation(req.conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversa não encontrada.")
    if req.project_id and not project_store.get_project(req.project_id):
        raise HTTPException(status_code=400, detail="Projeto não encontrado.")
    if req.personality_id and not personality_manager.get_personality(req.personality_id):
        raise HTTPException(status_code=400, detail="Personalidade não encontrada.")
    backend = (req.backend or "").strip().lower() or _current_backend()
    if backend not in VALID_BACKENDS:
        raise HTTPException(status_code=400, detail="Modo inválido.")

    model = (req.model or "").strip()
    # Clientes antigos podiam reenviar o caminho GGUF ao trocar para Ollama.
    if not model or (backend == "ollama" and model.lower().endswith(".gguf")):
        model = _current_model()

    # Check the attachments before creating anything.
    for att_id in req.attachments:
        row = chat_attachments.get(att_id)
        if not row or row.get("conversation_id") not in (None, conv["id"] if conv else None):
            raise HTTPException(status_code=400, detail="Um dos anexos não existe mais. Anexe de novo.")

    if not conv:
        first = chat_attachments.get(req.attachments[0]) if req.attachments else None
        title = req.message.strip()[:60] or (first["name"][:60] if first else "") or "Nova Conversa"
        conv = conversation_store.create_conversation(
            title=title,
            project_id=req.project_id,
            personality_id=req.personality_id,
        )
    try:
        files = chat_attachments.bind(req.attachments, conv["id"])
    except chat_attachments.AttachmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    requested_backend, requested_model = backend, model
    vision_routed = False
    if backend in LLAMA_MODES and chat_attachments.images(files):
        if llama_cpp_server.vision_projector is not None:
            # The Python llama.cpp backend is text-only in Victorique.
            backend = "llama-cpp-server"
        elif ollama_client.local and await ollama_client.vision_capability(OLLAMA_VISION_MODEL) is True:
            backend, model = "ollama", OLLAMA_VISION_MODEL
            vision_routed = True

    async def prepare_events(lead):
        tts_engine.cancel_warmup()
        options = replace(selection.snapshot(backend, model), on_first_audio=lead.audio_ready)
        if settings.tts_enabled and options.interrupt:
            tts_engine.queue.stop()
        can_speak = settings.tts_enabled and settings.tts_speak_responses and options.route != "disabled"
        ollama_released = None
        handoff_after_reply = False
        if can_speak and backend == "ollama" and ollama_client.local and tts_engine.can_share_ollama_gpu(options):
            ollama_released = Event()
            options = replace(options, ollama_released=ollama_released)
        expression = "neutral"
        speech = None
        speech_complete = False
        streamed_text = ""
        spoken_until = 0
        speech_id = uuid.uuid4().hex
        saved_turn = req.model_dump(include={
            "enable_rag", "deep_thinking", "reasoning_level", "conversation_language", "auto_web",
        })
        saved_turn.update(
            backend=requested_backend, model=requested_model,
            conversation_language=req.conversation_language or audio_settings.current.conversation_language,
            auto_web=req.auto_web if req.auto_web is not None else preferences.load()["auto_web"],
            voice={name: getattr(options, name) for name in SpeechSelection.model_fields},
        )
        agen = assistant_engine.chat_stream(
            conversation_id=conv["id"],
            user_message=req.message,
            model=model,
            backend=backend,
            project_id=req.project_id,
            personality_id=req.personality_id,
            enable_rag=req.enable_rag,
            deep_thinking=req.deep_thinking,
            reasoning_level=req.reasoning_level,
            attachments=files,
            conversation_language=req.conversation_language or audio_settings.current.conversation_language,
            managed_voice=True,
            turn_settings=saved_turn,
            **({"routed_vision": True} if vision_routed else {}),
        )
        try:
            async with scheduler.inference_async("llm"), aclosing(agen):
                await _prepare_local_models(backend)
                async for chunk in agen:
                    if await request.is_disconnected():
                        break
                    if not can_speak:
                        yield chunk
                        continue
                    try:
                        event = json.loads(chunk.removeprefix("data: ").strip())
                    except (ValueError, TypeError):
                        yield chunk
                        continue
                    if event.get("type") == "avatar" and event.get("expression") in EXPRESSIONS:
                        expression = event["expression"]
                    if event.get("type") in {"error", "authorization_required"}:
                        can_speak = False
                        if speech is not None:
                            if event["type"] == "authorization_required":
                                speech.finish()
                                speech_complete = True
                            else:
                                speech.cancel()
                        lead.release()
                        yield chunk
                        continue
                    spoken = replace(options, emotion=expression) if options.emotion == "auto" else options
                    try:
                        if event.get("type") == "token":
                            streamed_text = (streamed_text + event.get("content", "")).lstrip()
                            while boundary := streaming_boundary(streamed_text[spoken_until:]):
                                part = streamed_text[spoken_until:spoken_until + boundary]
                                if speech is None:
                                    speech = tts_engine.speak_stream(part, spoken, speech_id)
                                    lead.start(getattr(speech, "future", None))
                                else:
                                    speech.append(part)
                                spoken_until += boundary
                        elif event.get("type") == "done" and not event.get("pending_action_id"):
                            final = (event.get("content") or "").strip()
                            if final and final != THOUGHT_ONLY_NOTE and event.get("message_id"):
                                if speech is None:
                                    audible = strip_private_blocks(final).strip()
                                    if audible:
                                        future = tts_engine.speak_async(audible, spoken, event["message_id"])
                                        lead.start(future)
                                        handoff_after_reply = True
                                else:
                                    remainder = (final[spoken_until:] if final.startswith(streamed_text[:spoken_until])
                                                 else streamed_text[spoken_until:]).strip()
                                    if remainder:
                                        speech.append(remainder)
                                    speech.finish()
                                    speech_complete = True
                                    handoff_after_reply = True
                    except AudioError as exc:
                        can_speak = False
                        lead.release()
                        yield sse_event({"type": "notice", "message": str(exc)})
                    yield chunk
                if ollama_released is not None and handoff_after_reply and can_speak:
                    if await asyncio.to_thread(tts_engine.ollama_gpu_pressure):
                        try:
                            await asyncio.wait_for(ollama_client.unload_chat_models(), timeout=4)
                            logging.getLogger("voice.omnivoice").info("Ollama liberado após a resposta para ceder VRAM à voz.")
                        except (RuntimeError, TimeoutError):
                            logging.getLogger("voice.omnivoice").warning("Ollama ainda não confirmou a liberação da VRAM.")
                    ollama_released.set()
        except Exception as exc:  # engine offline etc.: tell the UI instead of cutting the stream
            lead.release()
            logging.getLogger(__name__).exception("Falha na geração")
            message = f"Não consegui falar com o motor ({backend}): {exc}"
            yield sse_event({"type": "error", "message": message})
            yield sse_event({"type": "done", "conversation_id": conv["id"], "content": ""})
        finally:
            if ollama_released is not None:
                ollama_released.set()
            if speech is not None and not speech_complete:
                speech.cancel()

    async def event_generator():
        options = selection.snapshot(backend, model)
        lead = ChatLead(settings.tts_enabled and settings.tts_speak_responses and options.route != "disabled")
        async with aclosing(lead.stream(prepare_events(lead))) as events:
            async for chunk in events:
                yield chunk

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

# ----------------- Conversations -----------------
@app.get("/api/conversations")
async def get_conversations(project_id: Optional[str] = None):
    return conversation_store.list_conversations(project_id)

@app.get("/api/conversations/search")
async def search_conversations(q: str = "", project_id: Optional[str] = None):
    if not q.strip():
        return []
    return conversation_store.search_conversations(q.strip()[:200], project_id=project_id)

@app.post("/api/conversations")
async def create_conversation(req: ConversationCreate):
    if req.project_id and not project_store.get_project(req.project_id):
        raise HTTPException(status_code=400, detail="Projeto não encontrado.")
    if req.personality_id and not personality_manager.get_personality(req.personality_id):
        raise HTTPException(status_code=400, detail="Personalidade não encontrada.")
    return conversation_store.create_conversation(
        title=(req.title or "Nova Conversa").strip()[:120] or "Nova Conversa",
        project_id=req.project_id,
        personality_id=req.personality_id
    )

@app.get("/api/conversations/{conv_id}/messages")
async def get_conversation_messages(conv_id: str):
    conv = conversation_store.get_conversation(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversa não encontrada")
    messages = conversation_store.get_messages(conv_id)
    return {"conversation": conv, "messages": messages}

@app.post("/api/conversations/{conv_id}/fork-turn/{message_id}")
async def fork_chat_turn(conv_id: str, message_id: str):
    try:
        return await asyncio.to_thread(conversation_store.fork_turn, conv_id, message_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(409, "Não foi possível copiar um dos anexos.") from exc


@app.put("/api/conversations/{conv_id}")
async def rename_conversation(conv_id: str, req: ConversationUpdate):
    title = req.title.strip()[:120]
    if not title:
        raise HTTPException(status_code=400, detail="Título vazio.")
    ok = conversation_store.update_title(conv_id, title)
    if not ok:
        raise HTTPException(status_code=404, detail="Conversa não encontrada")
    return {"status": "success", "title": title}

@app.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    ok = conversation_store.delete_conversation(conv_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Conversa não encontrada")
    chat_attachments.delete_for_conversation(conv_id)
    return {"status": "deleted"}

@app.get("/api/conversations/{conv_id}/export")
async def export_conversation(conv_id: str, format: str = "json"):
    if format not in ("json", "md", "txt"):
        raise HTTPException(status_code=400, detail="Formato inválido. Use json, md ou txt.")
    try:
        content = conversation_store.export_conversation(conv_id, export_format=format)
        return {"content": content, "format": format}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

# ----------------- Personalities -----------------
@app.get("/api/personalities")
async def get_personalities():
    return personality_manager.list_personalities()

@app.post("/api/personalities")
async def create_personality(req: PersonalityCreate):
    try:
        return personality_manager.save_personality(
            personality_id=req.id,
            name=req.name,
            description=req.description or "",
            system_instructions=req.system_instructions,
            tone=req.tone or "prestativo",
            formality=req.formality or 3,
            objectivity=req.objectivity or 4,
            detail_level=req.detail_level or 3,
            is_default=req.is_default or False,
            avatar=req.avatar or "",
            emoji_level=req.emoji_level or 2,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/personalities/{p_id}/factory")
async def factory_personality(p_id: str):
    profile = personality_manager.factory_profile(p_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Este perfil não tem versão original.")
    return profile

@app.post("/api/personalities/{p_id}/default")
async def set_default_personality(p_id: str):
    if not personality_manager.set_default(p_id):
        raise HTTPException(status_code=404, detail="Perfil não encontrado.")
    return {"status": "updated", "default_id": p_id}

@app.delete("/api/personalities/{p_id}")
async def delete_personality(p_id: str):
    ok = personality_manager.delete_personality(p_id)
    if not ok:
        raise HTTPException(status_code=400, detail="Não foi possível excluir (perfil padrão ou último perfil).")
    return {"status": "deleted"}

# ----------------- Memories -----------------
@app.get("/api/memories")
async def get_memories(
    project_id: Optional[str] = None,
    category: Optional[str] = None,
    include_global: bool = False,
):
    return memory_store.list_memories(
        project_id=project_id,
        category=category,
        only_active=False,
        include_global=include_global,
    )

@app.post("/api/memories")
async def create_memory(req: MemoryCreate):
    try:
        return memory_store.add_memory(
            category=req.category,
            content=req.content,
            project_id=req.project_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.put("/api/memories/{mem_id}")
async def update_memory(mem_id: str, req: MemoryUpdate):
    try:
        ok = memory_store.update_memory(
            mem_id, req.content, req.category, is_active=req.is_active
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail="Memória não encontrada")
    return {"status": "updated"}

@app.delete("/api/memories/{mem_id}")
async def delete_memory(mem_id: str):
    ok = memory_store.delete_memory(mem_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Memória não encontrada")
    return {"status": "deleted"}

# ----------------- Projects -----------------
@app.get("/api/projects")
async def get_projects():
    return project_store.list_projects()

@app.post("/api/projects")
async def create_project(req: ProjectCreate):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nome do caso vazio.")
    return project_store.create_project(
        name=name[:120],
        description=req.description or "",
        instructions=req.instructions or ""
    )

@app.put("/api/projects/{proj_id}")
async def update_project(proj_id: str, req: ProjectUpdate):
    name = req.name
    if name is not None:
        name = name.strip()[:120]
        if not name:
            raise HTTPException(status_code=400, detail="Nome do caso vazio.")
    ok = project_store.update_project(
        project_id=proj_id,
        name=name,
        description=req.description,
        instructions=req.instructions
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Projeto não encontrado")
    return {"status": "updated"}

@app.post("/api/projects/{proj_id}/archive")
async def archive_project(proj_id: str, req: ProjectArchive):
    if not project_store.set_archived(proj_id, req.archived):
        raise HTTPException(status_code=404, detail="Caso não encontrado")
    return {"status": "archived" if req.archived else "reopened"}

@app.delete("/api/projects/{proj_id}")
async def delete_project(proj_id: str):
    ok = project_store.delete_project(proj_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Projeto não encontrado")
    return {"status": "deleted"}

# ----------------- Documents (RAG) -----------------
@app.get("/api/documents")
async def get_documents(project_id: Optional[str] = None):
    return vector_store.list_documents(project_id)

@app.post("/api/documents/upload")
async def upload_document(
    file: UploadFile = File(...),
    collection: str = Form("Geral"),
    project_id: Optional[str] = Form(None)
):
    original = Path(file.filename or "").name
    ext = Path(original).suffix.lower()
    if not original:
        raise HTTPException(status_code=400, detail="Nome de arquivo ausente.")
    if ext not in settings.allowed_document_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"Formato não suportado. Use: {', '.join(settings.allowed_document_extensions)}."
        )
    if project_id and project_id != "null" and not project_store.get_project(project_id):
        raise HTTPException(status_code=400, detail="Projeto não encontrado.")

    # Unique safe name: never overwrite an existing document.
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(original).stem)[:80] or "documento"
    save_path = DOCS_DIR / f"{stem}-{uuid.uuid4().hex[:8]}{ext}"
    max_bytes = settings.max_upload_mb * 1024 * 1024

    def _save_upload() -> None:
        written = 0
        with open(save_path, "wb") as buffer:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Arquivo maior que o limite de {settings.max_upload_mb} MB."
                    )
                buffer.write(chunk)

    try:
        await asyncio.to_thread(_save_upload)
    except HTTPException:
        save_path.unlink(missing_ok=True)
        raise
    except Exception as e:
        save_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Falha ao salvar arquivo: {e}")

    try:
        indexed = await vector_store.index_document(
            file_path=str(save_path),
            collection=(collection or "Geral")[:60],
            project_id=project_id if project_id and project_id != "null" else None
        )
        indexed["ocr"] = dict(document_loader.last_ocr or {})
        return indexed
    except Exception as e:
        save_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Erro ao processar documento: {str(e)}")

@app.delete("/api/documents/{doc_id}")
async def delete_document(doc_id: str):
    ok = vector_store.delete_document(doc_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Documento não encontrado")
    return {"status": "deleted"}

# ----------------- Security & Tools -----------------
@app.get("/api/security/pending")
async def get_pending_authorizations():
    return security_manager.list_pending_actions()

@app.post("/api/security/authorize")
async def authorize_action(req: AuthorizeActionRequest):
    status, action = security_manager.resolve_action_detailed(req.action_id, req.approved)
    if status == "approved" and action and action.get("kind") == "claude_code":
        # Claude Code runs the tool itself; resolving released its callback.
        return {"status": "approved"}
    if status == "approved" and action:
        result = await tool_registry.execute_approved_action(action)

        # If the action came from a conversation, persist a compact result so
        # the next model turn can see what happened without inventing details.
        conversation_id = (action.get("context") or {}).get("conversation_id")
        if conversation_id and conversation_store.get_conversation(conversation_id):
            tool_name = action.get("action_type", "ferramenta")
            summary = json.dumps(result, ensure_ascii=False, default=str)
            if len(summary) > settings.tool_result_max_chars:
                summary = summary[: settings.tool_result_max_chars] + "...[truncado]"
            conversation_store.add_message(
                conversation_id=conversation_id,
                role="assistant",
                content=(
                    f"_[Ferramenta `{tool_name}` aprovada e executada pelo usuário]_\n"
                    f"Resultado: {summary}"
                ),
            )

        return {
            "status": "executed",
            "result": result,
            "conversation_id": conversation_id,
        }

    if status == "rejected":
        return {"status": "rejected"}
    if status in ("not_found", "expired"):
        raise HTTPException(status_code=404, detail=f"Autorização {status}. Nada foi executado.")
    if status == "tampered":
        raise HTTPException(status_code=409, detail="Parâmetros divergentes. Ação bloqueada.")
    raise HTTPException(status_code=400, detail="Não foi possível resolver a autorização.")

# ----------------- Avatar (expressions and gestures of the figure) -----------------
@app.get("/api/avatar/manifest")
async def get_avatar_manifest():
    return avatar_manifest()


# ----------------- Avatar photo (default or chosen by the user) -----------------
@app.get("/api/avatar/photo")
async def get_avatar_photo():
    path = avatar_photo.current_path()
    media = "image/png" if path.suffix == ".png" else "image/webp"
    return FileResponse(str(path), media_type=media, headers={"Cache-Control": "no-cache"})

@app.get("/api/avatar/photo/info")
async def get_avatar_photo_info():
    return avatar_photo.info()

@app.post("/api/avatar/photo")
async def upload_avatar_photo(file: UploadFile = File(...)):
    data = await file.read(avatar_photo.MAX_BYTES + 1)
    try:
        return avatar_photo.save_custom(data)
    except avatar_photo.AvatarError as e:
        raise HTTPException(status_code=e.status, detail=str(e))

@app.delete("/api/avatar/photo")
async def reset_avatar_photo():
    return avatar_photo.restore_default()

# ----------------- Vida própria (spontaneous lines) -----------------
class LifeTick(BaseModel):
    app_idle_seconds: float = Field(0, ge=0, le=10_000_000)
    typing: bool = False
    generating: bool = False
    visible: bool = True
    settings_open: bool = False
    backend: Optional[str] = Field(None, max_length=40)
    personality_id: Optional[str] = Field(None, max_length=80)


class LifeSilence(BaseModel):
    minutes: int = Field(120, ge=1, le=24 * 60)


class LifeTest(LifeTick):
    category: str = Field("tedio", max_length=20)


def _life_ui(req: LifeTick) -> Dict[str, Any]:
    ui = req.model_dump()
    # With Victorique on the desktop her balloon is visible even when the
    # chat window is hidden or minimized.
    if mascot_bus.visible:
        ui["visible"] = True
    return ui


@app.post("/api/life/tick")
async def life_tick(req: LifeTick):
    result = await life_service.tick(_life_ui(req))
    return {**result, "mascot": mascot_bus.active}


@app.get("/api/life/status")
async def life_status():
    return life_service.status()


@app.post("/api/life/silence")
async def life_silence(req: LifeSilence):
    return {"silenced_until": life_service.silence(req.minutes)}


@app.post("/api/life/resume")
async def life_resume():
    life_service.resume()
    return life_service.status()


@app.post("/api/life/test")
async def life_test(req: LifeTest):
    try:
        result = await life_service.test(req.category, _life_ui(req))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {**result, "mascot": mascot_bus.active}


# ----------------- Victorique on the desktop (app/mascot) -----------------
class MascotSignal(BaseModel):
    state: Optional[str] = Field(None, max_length=20)
    expression: Optional[str] = Field(None, max_length=32)
    gesture: Optional[str] = Field(None, max_length=32)


class MascotCase(BaseModel):
    titulo: str = Field("", max_length=160)
    pergunta: str = Field("", max_length=600)


class MascotSay(BaseModel):
    category: str = Field(..., max_length=20)
    text: str = Field(..., min_length=1, max_length=2000)
    case: Optional[MascotCase] = None
    test: bool = False


class MascotReply(BaseModel):
    text: str = Field(..., max_length=50_000)


class MascotCommand(BaseModel):
    action: Literal["home", "hide", "close-mini"]


class MascotOpenConversation(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$")


@app.get("/api/mascot/status")
async def mascot_status():
    return mascot_bus.status()


@app.post("/api/mascot/signal")
async def mascot_signal(req: MascotSignal):
    """Operational state and model-chosen expression/gesture from the chat page."""
    from app.core.avatar_protocol import EXPRESSIONS, GESTURES, STATES
    state = req.state if req.state in {s for s, _ in STATES} else None
    expression = req.expression if req.expression in EXPRESSIONS else None
    gesture = req.gesture if req.gesture in GESTURES else None
    return {"delivered": mascot_bus.signal(state, expression, gesture)}


@app.post("/api/mascot/say")
async def mascot_say(req: MascotSay):
    return {"shown": mascot_bus.say(req.model_dump(exclude_none=True))}


@app.post("/api/mascot/reply")
async def mascot_reply(req: MascotReply):
    return {"shown": mascot_bus.reply(req.text)}


@app.post("/api/mascot/command")
async def mascot_command(req: MascotCommand):
    return {"delivered": mascot_bus.command(req.action)}


@app.post("/api/mascot/open-conversation")
async def mascot_open_conversation(req: MascotOpenConversation):
    """From the mini chat: continue this conversation in the main window."""
    return {"opened": mascot_bus.open_conversation(req.conversation_id)}

# ----------------- Spotify (app/spotify) -----------------
def _spotify_snapshot() -> Dict[str, Any]:
    """Blocking reads for the status card: the Spicetify install, the Spotify
    window and, when the watcher is not reading (comments off), the track."""
    from app.spotify import nowplaying, spicetify
    out = spicetify.state(settings.port, spotify_bridge.token())
    try:
        out["open"] = bool(nowplaying.spotify_windows())
    except Exception:
        out["open"] = False
    track = spotify_watcher.track
    if track is None:
        try:
            track = nowplaying.current()
        except Exception:
            track = None
    out["track"] = track.public() if track else None
    return out


@app.get("/api/spotify/status")
async def spotify_status(detail: bool = False):
    """detail=true adds what the bridge reported (positions in the page), to debug the ledges."""
    snapshot = await asyncio.to_thread(_spotify_snapshot)
    return {**spotify_bridge.status(detail), **spotify_watcher.status(), **snapshot}


@app.post(SPOTIFY_BRIDGE_PATH)
async def spotify_bridge_post(request: Request):
    """Report from the Spicetify extension when it has no WebSocket."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > SPOTIFY_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Relatório grande demais.")
    body = await request.body()
    if len(body) > SPOTIFY_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Relatório grande demais.")
    if not spotify_bridge.receive_text(body.decode("utf-8", "replace")):
        raise HTTPException(status_code=403, detail="Relatório recusado.")
    return {"ok": True}


@app.websocket("/api/spotify/ws")
async def spotify_bridge_ws(ws: WebSocket):
    """The Spicetify extension's live channel: its reports come in, and the
    chats' commands (play, pause...) go out (app/spotify/control.py). The HTTP
    middleware does not run for WebSockets, so Host, Origin and the token are
    checked here."""
    host = (ws.headers.get("host") or "").split(":")[0].strip("[]").lower()
    origin = ws.headers.get("origin")
    allowed = (not host or host in _local_hosts()) and \
        (not origin or origin in _local_origins() or origin in SPOTIFY_ORIGINS)
    if not allowed or not spotify_bridge.check(ws.query_params.get("t")):
        await ws.close(code=1008)
        return
    await ws.accept()
    link = spotify_bridge.attach(ws.send_text)
    try:
        while True:
            spotify_bridge.receive_text(await ws.receive_text())
    except WebSocketDisconnect:
        pass
    finally:
        spotify_bridge.detach(link)


@app.post("/api/spotify/spicetify/install")
async def spotify_install():
    from app.spotify.spicetify import SpicetifyError, install
    try:
        return await asyncio.to_thread(install, settings.port, spotify_bridge.token())
    except SpicetifyError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/spotify/spicetify/uninstall")
async def spotify_uninstall():
    from app.spotify.spicetify import SpicetifyError, uninstall
    try:
        result = await asyncio.to_thread(uninstall)
    except SpicetifyError as e:
        raise HTTPException(status_code=400, detail=str(e))
    spotify_bridge.disconnected()
    return result


# ----------------- Biblioteca (sections = folders, books = files) -----------------
class LibrarySectionCreate(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    name: Optional[str] = Field(None, max_length=60)


class LibraryPresence(BaseModel):
    hall_open: Optional[bool] = None   # the Biblioteca tab opened or closed
    enter: bool = False                # "Chamar a Victorique"
    left_hall: bool = False            # she went out through the hall's door


@app.get("/api/library/sections")
async def library_list_sections():
    return await asyncio.to_thread(library_sections.list_sections)


@app.post("/api/library/sections")
async def library_link_section(req: LibrarySectionCreate):
    try:
        return await asyncio.to_thread(library_sections.link, req.path, req.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/library/sections/{section_id}")
async def library_unlink_section(section_id: str):
    try:
        await asyncio.to_thread(library_sections.unlink, section_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Seção não encontrada.")
    return {"status": "unlinked"}


@app.get("/api/library/sections/{section_id}/books")
async def library_books(section_id: str, limit: int = library_sections.MAX_BOOKS):
    try:
        return await asyncio.to_thread(
            library_sections.books, section_id, min(max(limit, 1), library_sections.MAX_BOOKS))
    except KeyError:
        raise HTTPException(status_code=404, detail="Seção não encontrada.")


@app.get("/api/library/activity")
async def library_activity_since(since: int = 0):
    return library_activity.since(max(0, since))


class LibraryBookMove(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    section_id: str = Field(min_length=1, max_length=80)


class LibraryBookRename(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    new_name: str = Field(max_length=255)


class LibraryBook(BaseModel):
    path: str = Field(min_length=1, max_length=1024)


async def _edit_book(fn, *args):
    """Hand edits from the hall: the organizer's errors become clear HTTP answers."""
    try:
        return await asyncio.to_thread(fn, *args)
    except library_editing.BookNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except (ValueError, OSError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/library/books/move")
async def library_move_book(req: LibraryBookMove):
    return await _edit_book(library_editing.move_book, req.path, req.section_id)


@app.post("/api/library/books/rename")
async def library_rename_book(req: LibraryBookRename):
    return await _edit_book(library_editing.rename_book, req.path, req.new_name)


@app.post("/api/library/books/reserve")
async def library_reserve_book(req: LibraryBook):
    return await _edit_book(library_editing.reserve_book, req.path)


@app.post("/api/library/presence")
async def library_presence(req: LibraryPresence):
    where = library_presence_mod.presence
    if req.hall_open is not None:
        where.set_hall_open(req.hall_open)
    if req.enter:
        where.enter("menu")
    if req.left_hall:
        where.left_hall()
    return where.snapshot()


def _pick_folder():
    """Native folder picker of the desktop window; False when there is none (browser)."""
    try:
        import webview
        if not webview.windows:
            return False
        dialog = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if dialog is None:
            dialog = webview.FOLDER_DIALOG
        chosen = webview.windows[0].create_file_dialog(dialog)
    except Exception:
        return False
    if not chosen:
        return None
    return chosen[0] if isinstance(chosen, (list, tuple)) else str(chosen)


@app.post("/api/library/pick-folder")
async def library_pick_folder():
    path = await asyncio.to_thread(_pick_folder)
    return {"available": path is not False, "path": path or None}


_ATLAS_DIR = Path(__file__).resolve().parent / "mascot" / "assets"


@app.get("/api/mascot/atlas")
async def mascot_atlas_image():
    """Her sprite sheet, for the Biblioteca's hall."""
    return FileResponse(str(_ATLAS_DIR / "victorique.webp"), media_type="image/webp")


@app.get("/api/mascot/atlas.json")
async def mascot_atlas_frames():
    return FileResponse(str(_ATLAS_DIR / "victorique.json"), media_type="application/json")


# ----------------- Organizer (history of moves, undo) -----------------
@app.get("/api/operations")
async def get_operations(limit: int = 50):
    return organizer.list_batches(limit=min(max(limit, 1), 300))

@app.post("/api/operations/{batch_id}/undo")
async def undo_operation(batch_id: str):
    # Only the user reaches this, from the Organizer panel; the model has no undo tool.
    try:
        return await asyncio.to_thread(organizer.undo, batch_id)
    except (ValueError, FileExistsError, FileNotFoundError, PermissionError) as e:
        raise HTTPException(status_code=409, detail=f"Não foi possível desfazer: {e}")

@app.post("/api/tools/execute")
async def execute_tool(req: ToolExecuteRequest):
    # Never pass client-supplied "authorized" to the registry.
    return await tool_registry.execute_tool(
        name=req.tool_name,
        params=req.parameters,
    )

@app.get("/api/tools/list")
async def list_tools():
    return [
        {
            "name": t.name,
            "description": t.description,
            "category": t.category.value,
            "risk_description": t.risk_description,
            "parameters": t.parameters,
        }
        for t in tool_registry.tools.values()
    ]

# ----------------- Backup / Restore -----------------
@app.post("/api/backup")
async def make_backup(req: Optional[BackupCreate] = None):
    try:
        return await asyncio.to_thread(create_backup, (req.label if req else "manual") or "manual")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Falha ao criar backup: {e}")

@app.get("/api/backups")
async def get_backups():
    return await asyncio.to_thread(list_backups)

@app.get("/api/backups/{name}")
async def download_backup(name: str):
    try:
        p = backup_path(name)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=404, detail=str(e))
    return FileResponse(str(p), filename=p.name, media_type="application/octet-stream")

@app.post("/api/backup/restore")
async def restore(req: BackupRestoreRequest):
    try:
        result = await asyncio.to_thread(restore_backup, req.name, req.confirm)
        # An older backup may predate newer columns (e.g. messages.reasoning).
        await asyncio.to_thread(init_db)
        # Pending actions from the previous database state must not survive.
        security_manager.pending_actions.clear()
        # The restored file carries its own preferences (turbo mode, generation
        # limits, models...): drop the cached copy and apply them now, not at
        # the next restart.
        preferences.invalidate_cache()
        preferences.apply_to_settings()
        return result
    except PermissionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        raise HTTPException(status_code=400, detail=str(e))

# ----------------- Mount Static UI -----------------
UI_DIR = BASE_DIR / "app" / "ui"
app.mount("/ui", StaticFiles(directory=str(UI_DIR), html=True), name="ui")

@app.get("/")
async def root():
    return FileResponse(str(UI_DIR / "index.html"))

@app.get("/favicon.ico")
async def favicon():
    return await get_avatar_photo()
