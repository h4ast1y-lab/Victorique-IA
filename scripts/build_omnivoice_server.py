"""Build the persistent OmniVoice server in a Visual Studio developer shell."""
import argparse
import io
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
import zipfile

import httpx


ROOT = Path(__file__).resolve().parent.parent
OMNI_REV = "a650381a67905fd6ad08b323ed026b042a07b623"
GGML_REV = "ef4555b7aede4467a5de803b103615e0a5f30dd8"


def extract_source(repository, revision, target):
    url = f"https://codeload.github.com/ServeurpersoCom/{repository}/zip/{revision}"
    with httpx.Client(timeout=120, follow_redirects=True) as client:
        response = client.get(url)
        response.raise_for_status()
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        for entry in archive.infolist():
            parts = PurePosixPath(entry.filename).parts[1:]
            if not parts:
                continue
            if any(part in ("..", ".") or "\\" in part or ":" in part for part in parts):
                raise ValueError("Caminho inválido no código-fonte baixado.")
            destination = target.joinpath(*parts)
            if entry.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(archive.read(entry))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, default=ROOT / "data/audio/omnivoice/bin")
    parser.add_argument("--vulkan", action="store_true", help="Build the GPU server alongside the CPU server.")
    args = parser.parse_args()
    for executable in ("git", "cmake", "ninja", "cl"):
        if not shutil.which(executable):
            raise SystemExit(f"Não encontrei {executable}. Abra o terminal de desenvolvimento C++ do Visual Studio.")
    filename = "tts-server-vulkan.exe" if args.vulkan else "tts-server.exe"
    destination = args.runtime.resolve() / "resident" / filename
    if destination.exists():
        raise SystemExit(f"Já existe um servidor em {destination}.")
    with tempfile.TemporaryDirectory(prefix="victorique-omni-build-") as temporary:
        source = Path(temporary) / "src"
        extract_source("omnivoice.cpp", OMNI_REV, source)
        extract_source("ggml", GGML_REV, source / "ggml")
        subprocess.run(["git", "apply", "--unidiff-zero", str(ROOT / "scripts/omnivoice-resident.patch")], cwd=source, check=True)
        subprocess.run([
            "cmake", "-S", str(source), "-B", str(source / "build"), "-G", "Ninja",
            "-DCMAKE_BUILD_TYPE=Release", "-DGGML_NATIVE=OFF", "-DGGML_OPENMP=OFF",
            "-DBUILD_SHARED_LIBS=OFF", f"-DGGML_VULKAN={'ON' if args.vulkan else 'OFF'}",
        ], check=True)
        subprocess.run(["cmake", "--build", str(source / "build"), "--target", "tts-server", "-j", "4"], check=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / "build/tts-server.exe", destination)
    print(f"Servidor OmniVoice instalado em {destination}")


if __name__ == "__main__":
    main()
