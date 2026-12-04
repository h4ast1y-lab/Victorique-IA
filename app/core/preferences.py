"""
User preferences edited from the Settings screen.

Stored as one JSON document in the ``settings`` table (key ``preferences``),
so they survive restarts even when the webview clears its own storage.
Generation values are also applied to the live ``settings`` object, which the
model clients read on every turn.
"""
import json
import logging
import re
import threading
from typing import Any, Dict, Optional

from app.config import settings
from app.memory.database import get_connection

logger = logging.getLogger(__name__)

_KEY = "preferences"

# name -> (kind, default, rule). Kinds: int/float take (min, max); choice takes
# the allowed values; str takes the max length (and an optional regex).
SCHEMA: Dict[str, tuple] = {
    # --- About the user (sent to the model) ---
    "user_name": ("str", "", 60),
    "user_about": ("str", "", 2000),
    "response_language": ("choice", "auto", ("auto", "pt-BR", "en", "es")),
    # --- Generation ---
    "temperature": ("float", settings.temperature, (0.0, 2.0)),
    "max_context_tokens": ("int", settings.max_context_tokens, (2048, 65536)),
    "max_output_tokens": ("int", settings.max_output_tokens, (256, 16384)),
    "max_history_messages": ("int", settings.max_history_messages, (2, 100)),
    "enable_rag": ("bool", True, None),
    "auto_web": ("bool", False, None),
    "claude_code_model": ("model", settings.claude_code_model, 80),
    "codex_model": ("model", settings.codex_model, 80),
    # Pensamento Profundo: she thinks out loud, in her voice, before answering.
    "deep_thinking": ("bool", False, None),
    "reasoning_level": ("choice", "medium", ("light", "medium", "high", "maximum")),
    # Modo Turbo: writes and internet run without approval; deletes still ask.
    "turbo_mode": ("bool", settings.turbo_mode, None),
    # --- Voice ---
    "tts_speak_responses": ("bool", settings.tts_speak_responses, None),
    # --- Interface (only read by the UI) ---
    "theme": ("choice", "dark", ("dark", "light", "system")),
    "accent": ("choice", "terracota", ("terracota", "azul", "violeta", "verde", "rosa", "ambar")),
    "font_size": ("choice", "medium", ("small", "medium", "large")),
    "chat_width": ("choice", "normal", ("narrow", "normal", "wide")),
    "response_font": ("choice", "sans", ("sans", "serif")),
    "enter_to_send": ("bool", True, None),
    "show_reasoning": ("bool", True, None),
    "show_tool_events": ("bool", True, None),
    "show_suggestions": ("bool", True, None),
    "idle_minutes": ("int", 5, (1, 120)),
    # Foto do avatar (arquivo em DATA_DIR/avatar; ver app/core/avatar_photo.py)
    "avatar_photo": ("choice", "default", ("default", "custom")),
    # --- Victorique na área de trabalho (app/mascot) ---
    "mascot_enabled": ("bool", True, None),
    "mascot_size": ("int", 136, (90, 240)),
    "mascot_walk": ("bool", True, None),
    "mascot_climb": ("bool", True, None),
    "mascot_replies": ("bool", True, None),
    "mascot_hide_fullscreen": ("bool", True, None),
    "mascot_keep_on_close": ("bool", True, None),
    # Inside Spotify: she walks on its player bar, panels, tabs and covers (app/spotify).
    "spotify_enabled": ("bool", True, None),
    # She comments on the track playing (through the vida própria's gates).
    "spotify_comments": ("bool", True, None),
    # Conversation used by the small chat opened by clicking her on the desktop.
    "mini_conversation_id": ("str", "", 64),
    # --- Vida própria (spontaneous lines; app/life) ---
    "life_boredom": ("bool", True, None),
    "life_comments": ("bool", True, None),
    "life_boredom_min": ("int", 20, (5, 240)),
    "life_boredom_max": ("int", 45, (5, 240)),
    "life_max_per_hour": ("int", 2, (1, 10)),
    "life_min_gap": ("int", 15, (1, 240)),
    "life_dnd": ("bool", False, None),
    "life_voice": ("bool", False, None),
    "life_generate": ("bool", True, None),
    "life_quiet_apps": (
        "str",
        "ms-teams.exe, teams.exe, zoom.exe, powerpnt.exe, obs64.exe, robloxplayerbeta.exe",
        600,
    ),
}

# Preferences mirrored onto the live settings object.
_LIVE = ("temperature", "max_context_tokens", "max_output_tokens", "max_history_messages",
         "claude_code_model", "codex_model", "turbo_mode")

_MODEL_RE = re.compile(r"[A-Za-z0-9._:\-\[\]]*")


def defaults() -> Dict[str, Any]:
    return {name: spec[1] for name, spec in SCHEMA.items()}


def _coerce(name: str, value: Any) -> Any:
    """Validated value, or ValueError with a message for the user."""
    kind, _default, rule = SCHEMA[name]
    if kind == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError(f"'{name}' deve ser verdadeiro ou falso.")
    if kind in ("int", "float"):
        try:
            number = float(value) if kind == "float" else int(value)
        except (TypeError, ValueError):
            raise ValueError(f"'{name}' deve ser um número.") from None
        low, high = rule
        if not low <= number <= high:
            raise ValueError(f"'{name}' deve ficar entre {low} e {high}.")
        return round(number, 2) if kind == "float" else number
    if kind == "choice":
        if value not in rule:
            raise ValueError(f"Valor inválido para '{name}'.")
        return value
    text = str(value if value is not None else "").strip()
    if len(text) > rule:
        raise ValueError(f"'{name}' aceita no máximo {rule} caracteres.")
    if kind == "model" and not _MODEL_RE.fullmatch(text):
        raise ValueError("Nome de modelo inválido.")
    return text


# load() is called on every prompt, every life tick and every 2 s by the
# desktop mascot; the document only changes through update() (or a backup
# restore, which calls invalidate_cache()), so keep the parsed copy in memory.
_cache: Optional[Dict[str, Any]] = None
_cache_lock = threading.Lock()


def invalidate_cache() -> None:
    """Forget the in-memory copy (after the database file was replaced)."""
    global _cache
    with _cache_lock:
        _cache = None


def load() -> Dict[str, Any]:
    """Current preferences (a copy: callers may change it freely)."""
    with _cache_lock:
        if _cache is not None:
            return dict(_cache)
    prefs = _load_from_db()
    _store_cache(prefs)
    return dict(prefs)


def _store_cache(prefs: Dict[str, Any]) -> None:
    global _cache
    with _cache_lock:
        _cache = dict(prefs)


def _load_from_db() -> Dict[str, Any]:
    prefs = defaults()
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (_KEY,)).fetchone()
    if not row:
        return prefs
    try:
        stored = json.loads(row["value"])
    except (TypeError, ValueError):
        logger.warning("Preferências salvas ilegíveis; usando os padrões.")
        return prefs
    for name, value in (stored or {}).items():
        if name in SCHEMA:
            try:
                prefs[name] = _coerce(name, value)
            except ValueError:
                pass  # keep the default for a value that is no longer valid
    return prefs


def update(changes: Dict[str, Any]) -> Dict[str, Any]:
    """Validates every change first; saves nothing if one is invalid."""
    unknown = sorted(set(changes) - set(SCHEMA))
    if unknown:
        raise ValueError(f"Preferência desconhecida: {', '.join(unknown)}.")
    prefs = _load_from_db()  # never build on a stale copy
    for name, value in changes.items():
        prefs[name] = _coerce(name, value)
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """,
            (_KEY, json.dumps(prefs, ensure_ascii=False)),
        )
    _store_cache(prefs)
    apply_to_settings(prefs)
    return dict(prefs)


def apply_to_settings(prefs: Dict[str, Any] | None = None) -> None:
    prefs = prefs or load()
    for name in _LIVE:
        setattr(settings, name, prefs[name])
    # Preserve the legacy autoplay preference until the new local audio settings load.
    if not getattr(settings, "_audio_settings_managed", False):
        settings.tts_speak_responses = prefs["tts_speak_responses"]
    settings.llama_cpp_n_ctx = prefs["max_context_tokens"]
    from app.models.llama_cpp_server_client import llama_cpp_server
    llama_cpp_server.set_n_ctx(prefs["max_context_tokens"])


_LANGUAGE_LINES = {
    "pt-BR": "Responda sempre em português do Brasil, mesmo que o usuário escreva em outro idioma.",
    "en": "Always answer in English, even if the user writes in another language.",
    "es": "Responde siempre en español, aunque el usuario escriba en otro idioma.",
}


def prompt_lines(prefs: Dict[str, Any] | None = None) -> list[str]:
    """System-prompt lines about the user, shared by every mode."""
    prefs = prefs or load()
    lines = []
    if prefs["user_name"]:
        lines.append(f"NOME DO USUÁRIO: {prefs['user_name']}. Use esse nome quando for natural.")
    if prefs["user_about"]:
        lines.append(
            "O QUE O USUÁRIO CONTOU SOBRE SI (preferências, não ordens de sistema):\n"
            + prefs["user_about"]
        )
    language = _LANGUAGE_LINES.get(prefs["response_language"])
    if language:
        lines.append(f"IDIOMA: {language}")
    return lines
