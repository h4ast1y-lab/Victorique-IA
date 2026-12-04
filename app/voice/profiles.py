"""Local voice identity metadata. No reference is opened while editing profiles."""
from dataclasses import dataclass
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
from threading import RLock
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.config import DATA_DIR
from app.voice.runtime import AudioError, VoiceProfile

ROUTES = ("omnivoice", "chatterbox")
LEGACY_PROFILE_ID = "victorique-local"
OMNIVOICE_PROFILE_ID = "omnivoice-local"
LEGACY_REFERENCES = {
    "normal": "normal", "annoyed": "brava", "bored": "tédio", "arrogant": "leve desprezo",
    "deductive": "séria", "sad": "medo", "surprised": "empolgação", "laughing": "risadas",
}
ENGINES = {
    "omnivoice": ("omnivoice-base-Q8_0.gguf", "omnivoice-base-Q4_K_M.gguf"),
    "chatterbox": ("t3_mtl23ls_v2.safetensors",),
}
EMOTIONS = ("neutral", "bored", "arrogant", "deductive", "curious", "annoyed",
            "affectionate", "sad", "surprised", "laughing")
CHATTERBOX_PRESETS = {
    "neutral": (.50, .50), "bored": (.30, .35), "arrogant": (.60, .40),
    "deductive": (.50, .35), "curious": (.65, .50), "annoyed": (.80, .55),
    "affectionate": (.40, .40), "sad": (.35, .30), "surprised": (.90, .50),
    "laughing": (.85, .50),
}
ALIASES = {
    "normal": "neutral", "neutral": "neutral", "skeptical": "arrogant", "annoyed": "annoyed",
    "concerned": "sad", "happy": "affectionate", "surprised": "surprised",
    "embarrassed": "neutral", "focused": "deductive", "sleepy": "bored",
    "deduction": "deductive", "confused": "curious", "brava": "annoyed",
    "depois de acordar": "bored", "empolgação": "surprised", "explicação": "deductive",
    "leve desprezo": "arrogant", "medo": "sad", "risadas": "laughing", "séria": "deductive",
    "tédio": "bored",
}
PAUSES = {"bored": 180, "arrogant": 140, "deductive": 120, "sad": 180, "neutral": 0}
# The installed native voice-design implementation recognizes these exact tags.
OMNI_STYLE = {
    "male", "female", "child", "teenager", "young adult", "middle-aged", "elderly",
    "very low pitch", "low pitch", "moderate pitch", "high pitch", "very high pitch", "whisper",
    "american accent", "british accent", "australian accent", "chinese accent", "canadian accent",
    "indian accent", "korean accent", "portuguese accent", "russian accent", "japanese accent",
}
STYLE_CATEGORIES = (
    {"male", "female"}, {"child", "teenager", "young adult", "middle-aged", "elderly"},
    {"very low pitch","low pitch","moderate pitch","high pitch","very high pitch"}, {"whisper"},
    {x for x in OMNI_STYLE if x.endswith(" accent")},
)


def canonical_emotion(value):
    value = (value or "").strip().casefold()
    return value if value in EMOTIONS else ALIASES.get(value, "neutral")


def private_name(value, suffixes):
    if not value:
        return None
    if PureWindowsPath(value).name != value or Path(value).name != value or _reserved_name(value):
        raise ValueError("Use somente o nome de um arquivo na pasta privada de referências.")
    if Path(value).suffix.lower() not in suffixes:
        raise ValueError("Formato de referência incompatível.")
    return value


def _reserved_name(name):
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(name)
    return ":" in name or PureWindowsPath(name).is_reserved()


def style_tags(value):
    if not value:
        return None
    items = [x.strip().casefold() for x in value.split(",") if x.strip()]
    if not items or any(x not in OMNI_STYLE for x in items):
        raise ValueError("Use somente atributos de design suportados pelo OmniVoice instalado.")
    if len(set(items)) != len(items) or any(sum(x in group for x in items) > 1 for group in STYLE_CATEGORIES):
        raise ValueError("Atributos de voz conflitantes.")
    return ", ".join(items)


class Reference(BaseModel):
    audio: str | None = None
    transcript: str | None = Field(default=None, max_length=4000)
    encoded: str | None = None
    encoded_codec: str | None = None
    authorized: bool = False

    @model_validator(mode="after")
    def validate_reference(self):
        private_name(self.audio, {".wav"})
        private_name(self.encoded, {".rvq"})
        if self.encoded and not self.encoded_codec:
            raise ValueError("Informe o codec usado para criar os códigos RVQ.")
        if self.encoded_codec and not self.encoded:
            raise ValueError("Informe o arquivo RVQ associado ao codec.")
        if self.encoded_codec and self.encoded_codec not in {
            "omnivoice-tokenizer-F32.gguf", "omnivoice-tokenizer-Q8_0.gguf",
            "omnivoice-tokenizer-Q4_K_M.gguf", "omnivoice-tokenizer-BF16.gguf",
        }:
            raise ValueError("Codec de referência não reconhecido.")
        if not (self.audio or self.encoded):
            raise ValueError("Informe o áudio privado ou os códigos de referência.")
        if not self.authorized:
            raise ValueError("A referência precisa de autorização explícita.")
        if self.transcript is not None:
            self.transcript = self.transcript.strip()
        return self


class SynthesisDefaults(BaseModel):
    exaggeration: float = Field(default=.50, ge=0, le=2)
    cfg_weight: float = Field(default=.50, ge=0, le=1)
    refinement_steps: int = Field(default=8, ge=1, le=128)
    seed: int = Field(default=42, ge=0, le=2**31-1)
    pause_ms: int = Field(default=0, ge=0, le=1500)
    style_instructions: str | None = None


class EmotionPreset(BaseModel):
    intensity: float = Field(default=1, ge=0, le=1)
    exaggeration: float | None = Field(default=None, ge=0, le=2)
    cfg_weight: float | None = Field(default=None, ge=0, le=1)
    style_instructions: str | None = None
    reference: Reference | None = None
    pause_ms: int | None = Field(default=None, ge=0, le=1500)


class Identity(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=100)
    provider: Literal["omnivoice", "chatterbox"]
    model: str
    languages: list[Literal["pt", "ja", "en"]] = Field(min_length=1, max_length=3)
    mode: Literal["reference", "design"] = "reference"
    neutral: Reference | None = None
    defaults: SynthesisDefaults = Field(default_factory=SynthesisDefaults)
    emotions: dict[str, EmotionPreset] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_identity(self):
        if not self.name.strip() or len(set(self.languages)) != len(self.languages):
            raise ValueError("Nome e idiomas do perfil inválidos.")
        if self.model not in ENGINES[self.provider]:
            raise ValueError("Modelo incompatível com o motor.")
        if any(key not in EMOTIONS for key in self.emotions):
            raise ValueError("Emoção do perfil não reconhecida.")
        if self.mode == "reference":
            if self.neutral is None:
                raise ValueError("Uma identidade por referência requer uma referência neutra autorizada.")
            if self.defaults.style_instructions or any(p.style_instructions for p in self.emotions.values()):
                raise ValueError("As instruções de design e a identidade por referência são modos distintos.")
        elif self.provider != "omnivoice" or self.neutral or not self.defaults.style_instructions:
            raise ValueError("Design de voz é um modo explícito do OmniVoice, sem referência.")
        refs = [self.neutral] + [preset.reference for preset in self.emotions.values()]
        for ref in filter(None, refs):
            if self.mode != "reference":
                raise ValueError("Referências não são combinadas com design.")
            if self.provider == "omnivoice" and not ref.transcript:
                raise ValueError("OmniVoice exige a transcrição da referência.")
            if self.provider == "chatterbox" and (not ref.audio or ref.encoded):
                raise ValueError("Chatterbox exige WAV; não aceita códigos RVQ.")
        if self.provider == "omnivoice":
            self.defaults.style_instructions = style_tags(self.defaults.style_instructions)
            if self.defaults.style_instructions and set(self.languages) != {"en"} and any(
                    tag.endswith(" accent") for tag in self.defaults.style_instructions.split(", ")):
                raise ValueError("Acentos de design do runtime instalado pertencem ao modo inglês.")
            for preset in self.emotions.values():
                preset.style_instructions = style_tags(preset.style_instructions)
                if preset.style_instructions:
                    base = set(self.defaults.style_instructions.split(", "))
                    alternate = set(preset.style_instructions.split(", "))
                    if (base-{"whisper"}) != (alternate-{"whisper"}):
                        raise ValueError("Um preset não pode trocar os atributos de identidade.")
                if preset.exaggeration is not None or preset.cfg_weight is not None:
                    raise ValueError("CFG e exaggeration são parâmetros do Chatterbox.")
        return self


def reference_path(root, relative, suffixes, must_exist=True):
    if relative is None:
        return None
    private_name(relative, suffixes)
    base = root.resolve()
    path = (base / relative).resolve()
    if path.parent != base or (must_exist and not path.is_file()):
        raise AudioError("reference_unavailable", "Referência privada indisponível.")
    return path


@dataclass(frozen=True)
class ImportPlan:
    source: str
    destination: str
    transcript: str | None
    authorized: bool


def prepare_import(source, provider, transcript=None, authorized=False):
    """Validate a future import without opening or copying the chosen file."""
    if provider not in ROUTES or not authorized:
        raise AudioError("reference_authorization", "Autorize a referência antes de preparar a importação.")
    path = PureWindowsPath(source)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or path.suffix.lower() not in {".wav", ".mp3", ".flac"} or not path.stem or _reserved_name(path.name)):
        raise AudioError("reference_format", "Selecione um arquivo WAV, MP3 ou FLAC.")
    transcript = (transcript or "").strip() or None
    import uuid
    return ImportPlan(str(path), uuid.uuid4().hex + ".wav", transcript, True)


def import_authorized_reference(plan, root, *, confirm=False):
    """Explicit authorized import; never called implicitly by setup or diagnostics."""
    if not confirm or not plan.authorized:
        raise AudioError("reference_authorization", "A importação precisa de confirmação.")
    import av
    import wave
    source = Path(plan.source).resolve(strict=True)
    if str(source).startswith(("\\", "//")) or not source.is_file() or source.suffix.lower() not in {".wav", ".mp3", ".flac"}:
        raise AudioError("reference_format", "Arquivo de referência inválido.")
    base = root.resolve()
    target = reference_path(base, plan.destination, {".wav"}, must_exist=False)
    if target.exists():
        raise AudioError("reference_exists", "Este destino privado já existe.")
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    packets = []
    total = 0
    with av.open(str(source)) as container:
        for frame in container.decode(audio=0):
            for item in resampler.resample(frame):
                data = item.to_ndarray().ravel().astype("<i2", copy=False).tobytes()
                total += len(data)
                if total > 16000*2*60:
                    raise AudioError("reference_limit", "A referência precisa ter até 60 segundos.")
                packets.append(data)
        for item in resampler.resample(None):
            data = item.to_ndarray().ravel().astype("<i2", copy=False).tobytes()
            total += len(data)
            if total > 16000*2*60:
                raise AudioError("reference_limit", "A referência precisa ter até 60 segundos.")
            packets.append(data)
    if not packets or total < 16000:
        raise AudioError("reference_empty", "Referência curta ou vazia.")
    base.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with target.open("xb") as file:
            created = True
            with wave.open(file, "wb") as output:
                output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                for packet in packets:
                    output.writeframesraw(packet)
    except Exception:
        if created:
            target.unlink(missing_ok=True)
        raise
    return Reference(audio=target.name, transcript=plan.transcript, authorized=True)


def resolve_identity(identity, language, emotion, intensity, *, reference_root=None):
    if language not in identity.languages:
        return None
    canonical = canonical_emotion(emotion)
    preset = identity.emotions.get(canonical)
    weight = max(0., min(1., intensity)) * (preset.intensity if preset else 1)
    base = identity.defaults
    neutral = identity.neutral
    chosen = neutral
    if preset and preset.reference and weight > .5:
        proposed = preset.reference
        if reference_root is None:
            chosen = proposed
        else:
            try:
                # Only future synthesis resolves actual private references.
                if proposed.encoded:
                    reference_path(reference_root, proposed.encoded, {".rvq"})
                else:
                    reference_path(reference_root, proposed.audio, {".wav"})
                chosen = proposed
            except AudioError:
                chosen = neutral
    ex, cfg = base.exaggeration, base.cfg_weight
    instructions = base.style_instructions
    if identity.provider == "chatterbox":
        target_ex, target_cfg = (ex, cfg) if canonical == "neutral" else CHATTERBOX_PRESETS[canonical]
        if preset:
            target_ex = preset.exaggeration if preset.exaggeration is not None else target_ex
            target_cfg = preset.cfg_weight if preset.cfg_weight is not None else target_cfg
        ex += (target_ex-ex)*weight
        cfg += (target_cfg-cfg)*weight
    elif identity.mode == "design" and preset and preset.style_instructions and weight > .5:
        instructions = preset.style_instructions
    pause = (preset.pause_ms if preset and preset.pause_ms is not None else PAUSES.get(canonical, 0))
    return VoiceProfile(
        language=language, emotion=canonical, provider=identity.provider, name=identity.name,
        identity_id=identity.id, model=identity.model, instructions=instructions,
        reference=chosen.audio if chosen else None,
        reference_transcript=chosen.transcript if chosen else None,
        encoded_reference=chosen.encoded if chosen else None,
        encoded_codec=chosen.encoded_codec if chosen else None,
        authorized_reference=chosen.authorized if chosen else False,
        exaggeration=round(ex, 3), cfg_weight=round(cfg, 3), seed=base.seed,
        refinement_steps=base.refinement_steps, pause_ms=min(1500, round(base.pause_ms+pause*weight)),
    )


class ProfileStore:
    def __init__(self, path=None):
        self.path = path or DATA_DIR/"voice"/"profiles.json"
        self.lock = RLock()

    def all(self):
        with self.lock:
            profiles = {}
            root = self.path.parent / "references"
            try:
                reference_path(root, "normal.wav", {".wav"})
            except AudioError:
                pass
            else:
                profiles[LEGACY_PROFILE_ID] = Identity(
                    id=LEGACY_PROFILE_ID, name="Victorique (referências existentes)",
                    provider="chatterbox", model=ENGINES["chatterbox"][0], languages=["pt", "ja"],
                    neutral=Reference(audio="normal.wav", authorized=True),
                )
            profiles[OMNIVOICE_PROFILE_ID] = Identity(
                id=OMNIVOICE_PROFILE_ID, name="OmniVoice · voz padrão",
                provider="omnivoice", model=ENGINES["omnivoice"][0], languages=["pt", "ja"],
                mode="design", defaults=SynthesisDefaults(style_instructions="female, young adult, moderate pitch"),
            )
            if not self.path.is_file():
                return profiles
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                profiles.update((p.id, p) for p in map(Identity.model_validate, payload)
                                if p.id not in {LEGACY_PROFILE_ID, OMNIVOICE_PROFILE_ID})
                return profiles
            except (OSError, ValueError, TypeError) as exc:
                raise AudioError("profile_store", "Perfis locais inválidos.") from exc

    def save(self, identity):
        if identity.id in {LEGACY_PROFILE_ID, OMNIVOICE_PROFILE_ID}:
            raise AudioError("profile_readonly", "Crie um novo perfil para personalizar a voz.")
        with self.lock:
            profiles = self.all()
            profiles.pop(LEGACY_PROFILE_ID, None)
            profiles.pop(OMNIVOICE_PROFILE_ID, None)
            profiles[identity.id] = identity
            self._write(profiles.values())

    def _write(self, profiles):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps([p.model_dump() for p in profiles], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    def remove_omnivoice(self, profile_id):
        with self.lock:
            profiles = self.all()
            identity = profiles.get(profile_id)
            if identity is None:
                raise AudioError("profile_missing", "Perfil de voz não encontrado.")
            if identity.provider != "omnivoice" or profile_id == OMNIVOICE_PROFILE_ID:
                raise AudioError("profile_readonly", "Escolha um perfil personalizado do OmniVoice.")
            profiles.pop(profile_id)
            profiles.pop(LEGACY_PROFILE_ID, None)
            profiles.pop(OMNIVOICE_PROFILE_ID, None)
            self._write(profiles.values())

    def public(self):
        # Do not send private filenames, transcripts or conditioning to UI status.
        return [{"id": p.id, "name": p.name, "provider": p.provider, "model": p.model,
                 "languages": p.languages, "mode": p.mode,
                 "removable": p.provider == "omnivoice" and p.id != OMNIVOICE_PROFILE_ID}
                for p in self.all().values()]
