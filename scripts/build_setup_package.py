"""Build a distributable, source-only Windows setup ZIP."""
import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
FILES = ("Instalar.bat", "README.md", "requirements.txt", "run.bat", "run.py", "docs/voz.md")
SUFFIXES = {".py", ".ps1", ".patch", ".md", ".html", ".css", ".js", ".json",
            ".webp", ".woff2", ".svg", ".ico", ".png", ".jpg", ".jpeg"}


def package_files():
    yield from (ROOT / name for name in FILES)
    for source in (ROOT / "app", ROOT / "scripts"):
        for path in sorted(source.rglob("*")):
            if (path.is_file() and path.suffix.lower() in SUFFIXES
                    and path.resolve().is_relative_to(source.resolve())
                    and not any(part.startswith(".") or part in {"data", "__pycache__"}
                                for part in path.relative_to(source).parts)):
                yield path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path of the Windows setup ZIP.")
    args = parser.parse_args()
    target = args.output.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(target, "w", compression=ZIP_DEFLATED, compresslevel=5) as archive:
        for path in package_files():
            archive.write(path, "Victorique/" + path.relative_to(ROOT).as_posix())
    with ZipFile(target) as archive:
        if (bad := archive.testzip()) is not None:
            raise RuntimeError(f"Arquivo inválido no pacote: {bad}")
    print(target)


if __name__ == "__main__":
    main()
