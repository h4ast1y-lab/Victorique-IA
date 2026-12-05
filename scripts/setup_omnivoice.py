"""Install the portable OmniVoice runtime and its model from Windows Setup."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from run import _load_dotenv


def main():
    _load_dotenv()
    from app.voice.install import install_component

    previous = None

    def report(message, received, total):
        nonlocal previous
        if message != previous:
            print(message, flush=True)
            previous = message

    install_component("omnivoice", report)


if __name__ == "__main__":
    main()
