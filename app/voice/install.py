"""Instala os componentes locais de voz a partir de versões publicadas fixas."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import RLock, Thread
from zipfile import ZipFile

import httpx

from app.config import BASE_DIR, DATA_DIR
from app.voice.omnivoice import PUBLISHED_ASSETS
from app.voice.runtime import AudioError

HF = "https://huggingface.co"
OMNI = HF + "/Serveurperso/OmniVoice-GGUF/resolve/017094167b5c9ed565a5076ac9b3b93c5ecf5c73/"
WHISPER = HF + "/Systran/faster-whisper-base/resolve/ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66/"
CHATTER_REV = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
CHATTER = HF + f"/ResembleAI/chatterbox/resolve/{CHATTER_REV}/"
WHISPER_FILES = {
    "config.json": (2309, "56a6d8110d311f19c8f0471e562832c7527f146b567275bfca59fcf7c184da9a"),
    "model.bin": (145217532, "d01c3014881c9c6f3133c182f3d2887eb6ca1c789a7538c5c007196857a0a6a9"),
    "tokenizer.json": (2203239, "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
    "vocabulary.txt": (459861, "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
}
CHATTER_FILES = {
    "ve.pt": (5698626, "4b16d836bc598509860f6fa068165a8bb5e9ac84f05582dfcf278a5a372879f1"),
    "s3gen.pt": (1057165844, "9b9ff07e60b20c136e2b1b3d7563a24604e8d2c4c267888d1ee929dd0151d2a3"),
    "t3_mtl23ls_v2.safetensors": (2143989752, "b1237586127ce98e7800a68e49938eb5092846862aabcb6e17b2fda7889a6c75"),
    "conds.pt": (107374, "6552d70568833628ba019c6b03459e77fe71ca197d5c560cef9411bee9d87f4e"),
    "Cangjie5_TC.json": (1920163, "7073fd9de919443ae88e0bd2449917a65fe54898a4413ed1edcc4b67f28bce8c"),
    "grapheme_mtl_merged_expanded_v1.json": (
        69989, "69632f47220a788a52ce2661d096453c5655e9bf25289d89a8d832c46ee07dbf"),
}
OMNI_BYTES = {"Q8_0": 656395008, "Q4_K_M": 407485216, "F32": 734300704}
COMPONENTS = {"essentials", "omnivoice", "whisper", "chatterbox", *PUBLISHED_ASSETS}


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(url, target, size, digest, report):
    if target.exists():
        if target.is_file() and target.stat().st_size == size and sha256(target) == digest:
            return
        raise AudioError("existing_file", f"Já existe um arquivo diferente em {target}. Escolha outra pasta ou mova o arquivo.")
    target.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(target.parent).free < size + 32 * 1024**2:
        raise AudioError("disk_space", f"Espaço insuficiente em {target.parent}.")
    report(f"Baixando {target.name}", 0, size)
    with TemporaryDirectory(dir=target.parent, prefix=".voice-download-") as temporary:
        part = Path(temporary) / target.name
        checksum = hashlib.sha256()
        received = 0
        with part.open("wb") as output, httpx.Client(follow_redirects=True, timeout=60, trust_env=False) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                for block in response.iter_bytes(1024**2):
                    received += len(block)
                    if received > size:
                        raise AudioError("asset_size", f"Tamanho inesperado para {target.name}.")
                    output.write(block)
                    checksum.update(block)
                    report(f"Baixando {target.name}", received, size)
        if received != size or checksum.hexdigest() != digest:
            raise AudioError("checksum", f"Falha ao verificar {target.name}. Tente novamente.")
        part.rename(target)


def run_clip(args, *, timeout=180, env=None):
    result = subprocess.run([str(arg) for arg in args], capture_output=True, timeout=timeout, env=env,
                            encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise AudioError("install_command", f"{Path(args[0]).name}: " + " ".join(detail[-3:])[:360])


def install_omni_cli(target, report):
    from app.voice.omnivoice import OmniVoiceProvider

    required = {"--model", "--codec", "--steps", "--lang"}
    if required <= OmniVoiceProvider._flags(target / "omnivoice-tts.exe"):
        return
    if (target / "omnivoice-tts.exe").exists():
        raise AudioError("existing_runtime", "Já existe um executável incompatível. Selecione outra pasta para o motor.")
    target.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(target.parent).free < 750 * 10**6:
        raise AudioError("disk_space", "São necessários cerca de 750 MB livres para extrair o motor OmniVoice.")
    with TemporaryDirectory(dir=target.parent, prefix=".omni-engine-") as temporary:
        root = Path(temporary)
        name = "VoiceStudio-0.5.8-win-x64.exe"
        digest = "11238cb8b08ea38b9b4e8e3050cd950ee2a2d3af1856d54e5ce6fb877444ad34"
        existing = Path.home() / "Downloads" / name
        package = existing if existing.is_file() and sha256(existing) == digest else root / name
        if package != existing:
            download("https://github.com/debpalash/VoiceStudio/releases/download/v0.5.8/" + name,
                     package, 232785545, digest, report)
        archive = root / "lessmsi.zip"
        download("https://github.com/activescott/lessmsi/releases/download/v2.12.9/lessmsi-v2.12.9.zip",
                 archive, 740956, "5b4e187e74b184ad3a63ccf06c3d17dae2b8c4b6c298a996dbd51a9f6db29d21", report)
        with ZipFile(archive) as content:
            content.extractall(root / "lessmsi")
        msi = root / "7zip.msi"
        download("https://github.com/ip7z/7zip/releases/download/25.01/7z2501-x64.msi",
                 msi, 1996800, "e7eb0b7ed5efa4e087b7b17f191797f7af5b7f442d1290c66f3a21777005ef57", report)
        report("Extraindo o motor e as bibliotecas", 0, 0)
        extractor = next((root / "lessmsi").rglob("lessmsi.exe"))
        run_clip([extractor, "x", msi, str(root / "extract") + "\\"])
        seven = next((root / "extract").rglob("7z.exe"))
        nested = r"$PLUGINSDIR\app-64.7z"
        run_clip([seven, "x", "-y", f"-o{root / 'stage'}", package, nested])
        run_clip([seven, "x", "-y", f"-o{root / 'payload'}", root / "stage" / nested, r"resources\bin\*"])
        files = root / "payload/resources/bin"
        checksums = dict(reversed(line.split(maxsplit=1)) for line in
                         (files / "checksums.sha256").read_text(encoding="utf-8").splitlines() if line.strip())
        portable = root / "portable"
        portable.mkdir()
        executable = files / "omnivoice-tts-windows-x86_64.exe"
        for binary in [executable, *files.glob("*.dll")]:
            if sha256(binary) != checksums.get(binary.name):
                raise AudioError("checksum", f"Biblioteca inválida no pacote: {binary.name}.")
            shutil.copy2(binary, portable / ("omnivoice-tts.exe" if binary == executable else binary.name))
        if not required <= OmniVoiceProvider._flags(portable / "omnivoice-tts.exe"):
            raise AudioError("runtime_probe", "O motor extraído não executou corretamente neste Windows.")
        target.mkdir(exist_ok=True)
        for binary in sorted(portable.iterdir(), key=lambda path: path.suffix == ".exe"):
            dest = target / binary.name
            if dest.exists():
                if sha256(dest) != sha256(binary):
                    raise AudioError("existing_runtime", f"A pasta contém outra versão de {dest.name}.")
            else:
                binary.rename(dest)


def ensure_python(venv, packages, report, *, chatter=False):
    python = venv / "Scripts/python.exe"
    with TemporaryDirectory(dir=DATA_DIR, prefix=".voice-python-") as temporary:
        uv = shutil.which("uv")
        if uv is None:
            root = Path(temporary)
            asset = "uv-x86_64-pc-windows-msvc.zip"
            download("https://github.com/astral-sh/uv/releases/download/0.9.30/" + asset,
                     root / asset, 21763186, "875981be7908295937dee09532bb66d576986d4f223259e171b0c767c885897a", report)
            with ZipFile(root / asset) as content:
                content.extractall(root)
            uv = next(root.rglob("uv.exe"))
        env = dict(os.environ, UV_PYTHON_INSTALL_DIR=str(DATA_DIR / "audio/python"),
                   UV_CACHE_DIR=str(DATA_DIR / "audio/install-cache"))
        report("Preparando o ambiente Python", 0, 0)
        if not python.is_file():
            run_clip([uv, "venv", "--python", "3.11", venv], timeout=600, env=env)
        report("Instalando dependências Python", 0, 0)
        base = [uv, "pip", "install", "--python", python, "--only-binary", ":all:"]
        if chatter:
            run_clip([*base, "--index", "https://download.pytorch.org/whl/cpu",
                      "torch==2.6.0+cpu", "torchaudio==2.6.0+cpu"], timeout=1200, env=env)
        run_clip([*base, "--default-index", "https://pypi.org/simple", *packages], timeout=1200, env=env)
    return python


def install_component(component, report):
    from app.voice import stt_engine, tts_engine
    from app.voice.settings import audio_settings

    cfg = audio_settings.current
    if component == "essentials":
        for engine in ("omnivoice", "whisper"):
            install_component(engine, report)
    elif component in PUBLISHED_ASSETS or component == "omnivoice":
        assets = (cfg.quantization, "F32") if component == "omnivoice" else (component,)
        if component == "omnivoice" and not tts_engine.providers[0].supports_streaming:
            install_omni_cli(Path(cfg.omni_runtime), report)
        for asset in assets:
            name = "omnivoice-tokenizer-F32.gguf" if asset == "F32" else f"omnivoice-base-{asset}.gguf"
            path = Path(cfg.omni_codec) if asset == "F32" else Path(cfg.omni_model_dir) / name
            download(OMNI + name, path, OMNI_BYTES[asset], PUBLISHED_ASSETS[asset][1], report)
    elif component == "whisper":
        whisper = stt_engine.whisper
        if whisper._runtime_missing():
            whisper.python = ensure_python(BASE_DIR / ".venv-stt",
                                           ["faster-whisper==1.2.1", "ctranslate2==4.9.1"], report)
        for name, (size, digest) in WHISPER_FILES.items():
            download(WHISPER + name, Path(cfg.whisper_model) / name, size, digest, report)
    elif component == "chatterbox":
        chatter = tts_engine.providers[1]
        if not chatter.python.is_file() or "chatterbox-tts==0.1.7" in chatter.status()["missing"]:
            ensure_python(chatter.python.parent.parent,
                          ["chatterbox-tts==0.1.7", "fastapi", "uvicorn", "soundfile", "setuptools<81"],
                          report, chatter=True)
        folder = Path(cfg.chatter_models)
        for name, (size, digest) in CHATTER_FILES.items():
            download(CHATTER + name, folder / name, size, digest, report)
        cache = folder / "models--ResembleAI--chatterbox"
        snapshot = cache / "snapshots" / CHATTER_REV
        snapshot.mkdir(parents=True, exist_ok=True)
        if not (snapshot / "Cangjie5_TC.json").is_file():
            shutil.copy2(folder / "Cangjie5_TC.json", snapshot)
        refs = cache / "refs"
        refs.mkdir(exist_ok=True)
        if not (refs / "main").exists():
            (refs / "main").write_text(CHATTER_REV, encoding="utf-8")
        archive = folder / "pkuseg/spacy_ontonotes.zip"
        download("https://github.com/explosion/spacy-pkuseg/releases/download/v0.0.26/spacy_ontonotes.zip",
                 archive, 34567143, "b216e7f92de7ae285aeab8feba2faa8ea8216e5995ff6fb3d391cc8356db1bfe", report)
        with ZipFile(archive) as content:
            for name in ("features.msgpack", "weights.npz"):
                member = next(item for item in content.namelist() if Path(item).name == name)
                target = archive.parent / "spacy_ontonotes" / name
                target.parent.mkdir(exist_ok=True)
                if not target.exists():
                    with content.open(member) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)


class VoiceInstallation:
    def __init__(self):
        self.lock = RLock()
        self.state = {"status": "idle"}

    def get(self):
        with self.lock:
            return dict(self.state)

    def start(self, component, *, authorized):
        if not authorized or component not in COMPONENTS:
            raise AudioError("installation_request", "Selecione um componente e confirme a instalação.")
        with self.lock:
            if self.state["status"] == "running":
                raise AudioError("installation_busy", "Já existe uma instalação em andamento.")
            self.state = {"status": "running", "component": component}
            self.report("Preparando instalação", 0, 0)
            Thread(target=self._install, args=(component,), daemon=True, name="voice-install").start()
            return self.get()

    def report(self, message, received, total):
        with self.lock:
            self.state.update(message=message, received=received, total=total)

    def _install(self, component):
        try:
            install_component(component, self.report)
        except Exception as exc:
            import logging
            logging.getLogger("voice").exception("Falha na instalação de %s", component)
            detail = str(exc) if isinstance(exc, AudioError) else "Instalação interrompida. Verifique a conexão e tente novamente."
            with self.lock:
                self.state.update(status="error", message=detail)
        else:
            with self.lock:
                self.state.update(status="done", message="Instalação concluída.", received=0, total=0)


voice_installation = VoiceInstallation()
