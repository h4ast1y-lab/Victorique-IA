"""Loopback-only worker for the optional, offline Chatterbox environment."""
import hmac
import io
import logging
from importlib.metadata import PackageNotFoundError, version
import os
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Literal

os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
models = Path(os.environ["VICTORIQUE_CHATTERBOX_MODELS"])
os.environ["PKUSEG_HOME"] = str(models / "pkuseg")
cache = models.parent / "cache"
for name, directory in {"NUMBA_CACHE_DIR": "numba", "HF_HOME": "hf",
                        "XDG_CACHE_HOME": "", "MPLCONFIGDIR": "mpl"}.items():
    os.environ.setdefault(name, str(cache / directory))

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field
import uvicorn

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
logger = logging.getLogger("uvicorn.error")
token = os.environ["VICTORIQUE_VOICE_TOKEN"]
required_version = os.environ["VICTORIQUE_CHATTERBOX_VERSION"]
device_preference = os.environ["VICTORIQUE_CHATTERBOX_DEVICE"]
model = None
conditioned_reference = None
lock = Lock()


class Speech(BaseModel):
    text: str = Field(min_length=1, max_length=1200)
    language: Literal["pt", "ja", "en"] = "pt"
    reference: str | None = None
    use_default_voice: bool = False
    exaggeration: float = Field(default=0.5, ge=0, le=2)
    cfg_weight: float = Field(default=0.5, ge=0, le=1)


def authorize(key):
    if not hmac.compare_digest(token, key):
        raise HTTPException(403)


def local_tokenizers_ready():
    from huggingface_hub import try_to_load_from_cache

    cangjie = try_to_load_from_cache("ResembleAI/chatterbox", "Cangjie5_TC.json", cache_dir=models)
    return isinstance(cangjie, str) and Path(cangjie).is_file() and all(
        (models / "pkuseg" / name).is_file()
        for name in ("spacy_ontonotes.zip", "spacy_ontonotes/features.msgpack", "spacy_ontonotes/weights.npz")
    )


@app.get("/ready")
def ready(x_voice_key: str = Header("")):
    authorize(x_voice_key)
    try:
        available = version("chatterbox-tts") == required_version and local_tokenizers_ready()
    except PackageNotFoundError:
        available = False
    return {"ready": available}


@app.post("/audio")
def synthesize(req: Speech, x_voice_key: str = Header("")):
    global model, conditioned_reference
    authorize(x_voice_key)
    import soundfile as sf
    import torch
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS, Conditionals

    device = device_preference
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    ref = None
    if req.reference:
        # A profile can name a file in the existing private reference directory.
        # The worker never enumerates or imports references during setup.
        if Path(req.reference).name != req.reference or not req.reference.lower().endswith(".wav"):
            raise HTTPException(400, "Referência inválida.")
        base = Path(os.environ.get("VICTORIQUE_CHATTERBOX_REFERENCE_DIR", str(models.parent / "references"))).resolve()
        candidate = (base / req.reference).resolve()
        if candidate.parent != base or not candidate.is_file():
            raise HTTPException(400, "Referência indisponível.")
        ref = str(candidate)
    if ref is None and (not req.use_default_voice or not (models / "conds.pt").is_file()):
        raise HTTPException(503, "Falta o condicionamento padrão local.")
    with lock, torch.inference_mode():
        initialized = None
        torch.set_num_threads(min(6, os.cpu_count() or 1))
        for attempt in range(2):
            try:
                if ref is None and conditioned_reference is not None:
                    model.conds = Conditionals.load(models / "conds.pt", map_location="cpu").to(model.device)
                    conditioned_reference = None
                if model is None:
                    if not local_tokenizers_ready():
                        raise HTTPException(503, "Tokenizadores offline do Chatterbox indisponíveis.")
                    started = monotonic()
                    logger.info("Carregando pesos locais do Chatterbox (%s).", device)
                    model = ChatterboxMultilingualTTS.from_local(models, device=device)
                    conditioned_reference = None
                    initialized = monotonic()-started
                    logger.info("Chatterbox carregado em %.1f s.", initialized)
                key = None
                if ref:
                    stat = Path(ref).stat()
                    key = (ref, stat.st_size, stat.st_mtime_ns)
                audio = model.generate(req.text, language_id=req.language,
                                       audio_prompt_path=ref if key != conditioned_reference else None,
                                       exaggeration=req.exaggeration, cfg_weight=req.cfg_weight)
                conditioned_reference = key
                break
            except torch.cuda.OutOfMemoryError:
                if attempt or device != "cuda":
                    raise
                model = None
                conditioned_reference = None
                torch.cuda.empty_cache()
                device = "cpu"
        # generate() applies upstream watermarking before returning the samples.
        out = io.BytesIO()
        sf.write(out, audio.detach().cpu().numpy().reshape(-1), model.sr, format="WAV", subtype="PCM_16")
        active_device = str(model.device)
    headers = {"X-Voice-Device": active_device}
    if initialized is not None:
        headers["X-Voice-Init-Seconds"] = str(initialized)
    return Response(out.getvalue(), media_type="audio/wav", headers=headers)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["VICTORIQUE_CHATTERBOX_PORT"]), access_log=False)
