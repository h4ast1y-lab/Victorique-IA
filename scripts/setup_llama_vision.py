"""Install the Qwen 3.5 9B multimodal GGUF pair without replacing user files."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from run import _load_dotenv


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projector-only", action="store_true")
    args = parser.parse_args()
    _load_dotenv()

    from app.config import DATA_DIR
    from app.models.llama_cpp_server_client import llama_cpp_server
    from app.models.llama_vision import FILES, MODEL_NAME, PROJECTOR_NAME, REPOSITORY, REVISION
    from app.voice.install import download, sha256

    target = DATA_DIR / "llama.cpp" / "models"
    size, digest = FILES[MODEL_NAME]
    existing = llama_cpp_server.model_path
    matches = existing.is_file() and existing.stat().st_size == size and sha256(existing) == digest
    if not matches and args.projector_only:
        parser.exit(1, "O GGUF selecionado não corresponde ao modelo visual verificado.\n")

    previous = None

    def report(message, received, total):
        nonlocal previous
        current = (message, (received * 10 // total) if total else 0)
        if current != previous:
            print(f"{message} ({current[1] * 10}%)" if total else message, flush=True)
            previous = current

    names = (PROJECTOR_NAME,) if matches else (PROJECTOR_NAME, MODEL_NAME)
    for name in names:
        download(f"{REPOSITORY}/resolve/{REVISION}/{name}", target / name, *FILES[name], report)
    print("Arquivos verificados em", target, flush=True)


if __name__ == "__main__":
    main()
