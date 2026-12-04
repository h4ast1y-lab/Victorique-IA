import ipaddress
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))


def configure_console():
    """Avoid mojibake in cmd/PowerShell consoles when possible.

    Under pythonw.exe there is no console and sys.stdout/sys.stderr are None.
    uvicorn's log formatter calls sys.stdout.isatty() and the backend thread
    would die silently, so give those streams somewhere to write.
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


APP_USER_MODEL_ID = "Victorique.Assistente"


def set_app_identity():
    """Gives the process its own taskbar identity on Windows.

    Without it the window groups under python.exe and the taskbar shows the
    Python icon; with it, the taskbar uses the window icon (her photo).
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def saved_backend() -> str:
    """Mode chosen in the UI (settings table), else the env/config default."""
    try:
        from app.memory.database import saved_backend as _saved
        return _saved()
    except Exception:
        return ""


def ollama_url() -> str:
    return os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")


def ollama_executable():
    installed = Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe"
    return str(installed) if installed.is_file() else shutil.which("ollama")


def restart_local_ollama():
    from app.models.windows_ports import listening_pids, stop_server_process

    url = urlsplit(ollama_url())
    host = url.hostname
    if host != "localhost":
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            print("[Ollama] Endereço externo configurado. O reinício se aplica ao servidor local.")
            return
    port = url.port or (443 if url.scheme == "https" else 80)
    executable = ollama_executable()
    if not executable:
        raise RuntimeError("Executável do Ollama não encontrado.")

    previous = listening_pids(port, host)
    for pid in previous:
        stop_server_process(pid, "ollama", tree=True)
    deadline = time.monotonic() + 5
    current = listening_pids(port, host) if previous else set()
    while previous & current:
        if time.monotonic() >= deadline:
            raise RuntimeError(f"A porta {port} continua ocupada. Não foi possível reiniciar o Ollama.")
        time.sleep(0.2)
        current = listening_pids(port, host)

    # O aplicativo de bandeja do Ollama pode já ter iniciado outro daemon.
    if not current:
        env = os.environ.copy()
        env.setdefault("OLLAMA_HOST", url.netloc)
        env.setdefault("OLLAMA_MAX_LOADED_MODELS", "1")
        subprocess.Popen(
            [executable, "serve"], env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    deadline = time.monotonic() + 20
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                response = client.get(f"{ollama_url()}/api/version")
                if response.is_success and response.json().get("version"):
                    print(f"[OK] Novo servidor Ollama disponível em {ollama_url()}.")
                    return
            except (httpx.HTTPError, ValueError, AttributeError):
                pass
            time.sleep(0.25)
    raise RuntimeError(f"O novo servidor Ollama não respondeu em {ollama_url()}.")


def ensure_ollama_running():
    """Checks if Ollama daemon is running, otherwise launches it."""
    try:
        r = httpx.get(f"{ollama_url()}/api/version", timeout=2.0)
        if r.status_code == 200:
            print("[OK] Ollama já está em execução.")
            return True
    except Exception:
        pass

    url = urlsplit(ollama_url())
    host = url.hostname
    if host != "localhost":
        try:
            if not ipaddress.ip_address(host or "").is_loopback:
                return False
        except ValueError:
            return False
    port = url.port or (443 if url.scheme == "https" else 80)
    bind_host = f"[{host}]" if ":" in host else host
    ollama_path = ollama_executable()
    if ollama_path:
        print("Iniciando serviço local do Ollama em segundo plano...")
        subprocess.Popen(
            [str(ollama_path), "serve"],
            env=dict(os.environ, OLLAMA_HOST=f"{bind_host}:{port}",
                     OLLAMA_MAX_LOADED_MODELS=os.environ.get("OLLAMA_MAX_LOADED_MODELS", "1")),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        )
        if wait_for_backend(f"{ollama_url()}/api/version", timeout=12.0):
            print("[OK] Ollama em execução.")
            return True
        print("[AVISO] Ollama ainda não respondeu ao iniciar.")
        return False

    print("[AVISO] Executável do Ollama não encontrado.")
    print("        O chat local não funcionará até iniciar o Ollama manualmente.")
    return False


def run_backend():
    """Runs Uvicorn ASGI server in a background thread."""
    from app.main import app
    from app.config import settings
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")


def wait_for_backend(url: str, timeout: float = 12.0) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = httpx.get(url, timeout=3.0)
            if r.status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def check_configured_model():
    """Warns (without downloading anything) when the configured model is absent."""
    try:
        from app.config import settings
        r = httpx.get(f"{ollama_url()}/api/tags", timeout=3.0)
        names = [m.get("name") for m in r.json().get("models", [])]
        configured = settings.default_model
        # The UI may have persisted a different model in the settings table.
        try:
            from app.memory.database import get_connection
            with get_connection() as conn:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = 'default_model'"
                ).fetchone()
                if row and row["value"]:
                    configured = row["value"]
        except Exception:
            pass
        if configured not in names:
            print(f"[AVISO] Modelo configurado '{configured}' não está instalado.")
            print(f"        Disponíveis: {', '.join(n for n in names if n) or '(nenhum)'}")
        else:
            print(f"[OK] Modelo configurado: {configured}")
    except Exception:
        pass


def _load_dotenv():
    env_path = PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)
    except OSError:
        pass


def main():
    _load_dotenv()
    configure_console()
    print("=" * 60)
    print("  Iniciando Victorique (Desktop)")
    print("=" * 60)

    args = set(sys.argv[1:])
    headless = "--server" in args
    use_browser = "--browser" in args or headless

    backend = saved_backend()
    start_ollama = "--no-ollama" not in args
    from app.config import settings
    app_url = f"http://{settings.host}:{settings.port}"
    backend_thread = threading.Thread(target=run_backend, daemon=True)
    if os.environ.get("VICTORIQUE_RESTART_LOCAL_SERVERS") == "1" and start_ollama:
        try:
            restart_local_ollama()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            sys.exit(f"Erro ao reiniciar o Ollama: {exc}")
        backend_thread.start()
    else:
        backend_thread.start()
        if start_ollama:
            ensure_ollama_running()

    print(f"Aguardando servidor local em {app_url}...")
    if not wait_for_backend(f"{app_url}/api/ping", timeout=30.0):
        print("Erro: o servidor backend não respondeu a tempo.")
        print("Verifique se a porta está ocupada e execute novamente.")
        sys.exit(1)

    print("[OK] Backend inicializado com sucesso!")
    # Vê a música tocando no Spotify para ela comentar (app/spotify).
    from app.spotify.watcher import spotify_watcher
    spotify_watcher.start()
    if start_ollama and backend == "ollama":
        check_configured_model()

    if headless:
        print(f"Modo servidor: interface em {app_url} (Ctrl+C para encerrar).")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nEncerrando assistente.")
        return

    if use_browser:
        import webbrowser
        print(f"Abrindo interface no navegador: {app_url}")
        webbrowser.open(app_url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nEncerrando assistente.")
        return

    try:
        import webview
        from app.core import avatar_photo
        set_app_identity()
        icon = avatar_photo.window_icon()
        print("Abrindo janela de desktop nativa (WebView2)...")
        window = webview.create_window(
            title="Victorique",
            url=app_url,
            width=1200,
            height=820,
            min_size=(920, 600),
            text_select=True
        )
        # Victorique em miniatura andando pela área de trabalho.
        from app.mascot import launcher
        mascot = launcher.start(window)
        if mascot:
            print("[OK] Victorique está na área de trabalho (clique direito nela para o menu).")
        webview.start(icon=str(icon) if icon else None)
        if mascot:
            mascot.stop()
    except Exception as e:
        print(f"Aviso ao abrir janela nativa: {e}. Alternando para navegador padrão...")
        import webbrowser
        webbrowser.open(app_url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
