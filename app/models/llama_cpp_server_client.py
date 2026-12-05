"""Cliente para o servidor llama.cpp (llama-server.exe).

Gerencia o ciclo de vida do processo ``llama-server.exe`` (iniciar/parar) e se
comunica com ele via HTTP usando a API compatível com OpenAI
(``/v1/chat/completions``, ``/v1/models``).

O servidor roda localmente (127.0.0.1) e não faz chamadas externas. O modelo
GGUF ja esta presente em C:\\Users\\Usuário\\llama.cpp\\models\\, entao nao ha
download de modelo.

Quando a biblioteca ``llama-cpp-python`` nao esta instalada (sem wheel para
Python 3.15 neste ambiente), este cliente e a alternativa viavel: usa o
executavel ``llama-server.exe`` ja compilado em C:\\Users\\Usuário\\llama.cpp\\.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Union

import httpx

from app.config import DATA_DIR
from app.models.llama_vision import MODEL_NAME, PROJECTOR_NAME
from app.models.events import ReasoningDelta, TokenUsage
from app.models.llama_context import fit_chat_payload
from app.models.windows_ports import listening_pids, stop_server_process

logger = logging.getLogger("llama_cpp_server")

# Caminho padrão da instalação local do llama.cpp.
_USER_LLAMA_CPP_DIR = Path.home() / "llama.cpp"
_SETUP_LLAMA_CPP_DIR = DATA_DIR / "llama.cpp"
_DEFAULT_RUNTIME_DIR = (
    _SETUP_LLAMA_CPP_DIR
    if not (_USER_LLAMA_CPP_DIR / "llama-server.exe").is_file()
    and (_SETUP_LLAMA_CPP_DIR / "llama-server.exe").is_file()
    else _USER_LLAMA_CPP_DIR
)
DEFAULT_LLAMA_CPP_DIR = Path(os.environ.get("LLAMA_CPP_DIR", str(_DEFAULT_RUNTIME_DIR)))
DEFAULT_SERVER_EXE = DEFAULT_LLAMA_CPP_DIR / "llama-server.exe"
_SETUP_MODELS = _SETUP_LLAMA_CPP_DIR / "models"
DEFAULT_MODEL_PATH = (
    _SETUP_MODELS / MODEL_NAME
    if (_SETUP_MODELS / MODEL_NAME).is_file()
    else DEFAULT_LLAMA_CPP_DIR / "models" / MODEL_NAME
)
DEFAULT_PORT = int(os.environ.get("LLAMA_CPP_PORT", "8899"))
DEFAULT_HOST = os.environ.get("LLAMA_CPP_HOST", "127.0.0.1")
DEFAULT_N_CTX = int(os.environ.get("LLAMA_CPP_N_CTX", "4096"))
DEFAULT_N_GPU_LAYERS = os.environ.get("LLAMA_CPP_N_GPU_LAYERS", "auto")


def to_openai_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Converte o histórico interno (formato do Ollama: ``arguments`` como dict,
    mensagens ``tool`` com ``tool_name``) para o formato OpenAI exigido pelo
    llama-server (``arguments`` como string JSON e ``tool_call_id``).
    """
    converted: List[Dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            calls = []
            for i, call in enumerate(msg["tool_calls"]):
                function = call.get("function") or {}
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments or {}, ensure_ascii=False)
                calls.append({
                    "id": call.get("id") or f"call_{i}",
                    "type": "function",
                    "function": {"name": function.get("name", ""), "arguments": arguments},
                })
            converted.append({
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": calls,
            })
        elif role == "tool":
            converted.append({
                "role": "tool",
                "tool_call_id": msg.get("tool_call_id") or "",
                "content": msg.get("content") or "",
            })
        else:
            converted.append({"role": role, "content": msg.get("content") or ""})
    return converted


def _merge_tool_call_delta(pending: Dict[int, Dict[str, Any]], part: Dict[str, Any]) -> None:
    """Acumula os fragmentos de uma chamada de ferramenta em streaming."""
    index = part.get("index", 0)
    slot = pending.setdefault(index, {"id": None, "name": "", "arguments": ""})
    if part.get("id"):
        slot["id"] = part["id"]
    function = part.get("function") or {}
    if function.get("name"):
        slot["name"] += function["name"]
    if function.get("arguments"):
        slot["arguments"] += function["arguments"]


def _finish_tool_call(slot: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not slot.get("name"):
        return None
    raw = slot.get("arguments") or "{}"
    try:
        arguments = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Argumentos de ferramenta inválidos do llama-server: %r", raw[:200])
        arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    call: Dict[str, Any] = {"function": {"name": slot["name"], "arguments": arguments}}
    if slot.get("id"):
        call = {"id": slot["id"], **call}
    return call


class LlamaCppServerClient:
    """Wrapper sobre o llama-server.exe gerenciado como subprocesso local.

    O cliente inicia o servidor sob demanda, aguarda ficar saudável e faz
    streaming de respostas via HTTP. Não confia na biblioteca Python
    ``llama-cpp-python`` (que pode não compilar neste ambiente).
    """

    def __init__(
        self,
        server_exe: Optional[str | Path] = None,
        model_path: Optional[str | Path] = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        n_ctx: int = DEFAULT_N_CTX,
        n_gpu_layers: int | str = DEFAULT_N_GPU_LAYERS,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        log_path: Optional[str | Path] = None,
        mmproj_path: Optional[str | Path] = None,
        mmproj_on_gpu: bool = False,
    ):
        # Optional transport for tests (httpx.MockTransport).
        self._transport = transport
        # The server's stdout/stderr go here, so a failed start can be diagnosed.
        self.log_path = Path(log_path) if log_path else None
        self._log_file = None
        # Serializes starts: concurrent callers wait instead of spawning a
        # second process on the same port.
        self._start_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._generation = 0
        self._starting = False
        self.server_exe = Path(server_exe or DEFAULT_SERVER_EXE)
        self.model_path = Path(model_path or DEFAULT_MODEL_PATH)
        self.mmproj_path = Path(mmproj_path) if mmproj_path else None
        self.mmproj_on_gpu = mmproj_on_gpu
        self.host = host
        self.port = port
        self.n_ctx = n_ctx
        self.n_gpu_layers = n_gpu_layers
        self._proc: Optional[subprocess.Popen] = None
        self._base_url = f"http://{host}:{port}"
        self._available = False
        self._init_error: Optional[str] = None

    @property
    def available(self) -> bool:
        return self._available

    @property
    def resident(self) -> bool:
        return self._available or self._starting

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def vision_projector(self) -> Path | None:
        if self.mmproj_path is not None:
            return self.mmproj_path if self.mmproj_path.is_file() else None
        if self.model_path.name == MODEL_NAME and self.model_path.is_file():
            for folder in (self.model_path.parent, _SETUP_MODELS):
                candidate = folder / PROJECTOR_NAME
                if candidate.is_file():
                    return candidate
        return None

    def status(self) -> dict:
        return {
            "available": self.available,
            "engine": "llama.cpp-server",
            "server_exe": str(self.server_exe),
            "server_exe_exists": self.server_exe.is_file(),
            "model_path": str(self.model_path),
            "model_exists": self.model_path.is_file(),
            "image_enabled": self.vision_projector is not None,
            "host": self.host,
            "port": self.port,
            "n_ctx": self.n_ctx,
            "n_gpu_layers": self.n_gpu_layers,
            "error": self._init_error,
            "base_url": self._base_url,
            "starting": self._starting,
            "log_path": str(self.log_path) if self.log_path else None,
        }

    # ------------------------------------------------------------------
    # Process lifecycle
    # ------------------------------------------------------------------

    def is_alive(self) -> bool:
        """Verifica se o servidor já está respondendo na porta."""
        try:
            r = httpx.get(f"{self._base_url}/v1/models", timeout=2.0)
            return r.status_code == 200
        except Exception:
            return False

    def build_args(self) -> List[str]:
        """Linha de comando do llama-server.

        ``--jinja`` ativa o template de chat do modelo, necessário para
        chamadas de ferramenta nativas (campo ``tools`` / ``tool_calls``).
        """
        args = [
            str(self.server_exe),
            "-m", str(self.model_path),
            "--host", self.host,
            "--port", str(self.port),
            "--ctx-size", str(self.n_ctx),
            "--jinja",
        ]
        projector = self.vision_projector
        if projector is not None:
            args.extend(("--mmproj", str(projector)))
            if not self.mmproj_on_gpu:
                args.append("--no-mmproj-offload")
        if str(self.n_gpu_layers).lower() != "auto":
            args.extend(("-ngl", str(self.n_gpu_layers)))
        return args

    def start_in_background(self, wait_seconds: int = 180) -> None:
        """Inicia o servidor numa thread, sem bloquear quem chamou."""
        with self._lifecycle_lock:
            if self.resident:
                return
            self._starting = True
            threading.Thread(
                target=self._start, args=(wait_seconds, self._generation),
                daemon=True, name="llama-server-start",
            ).start()

    def start(self, wait_seconds: int = 120) -> bool:
        """Inicia o llama-server.exe se ainda não estiver vivo.

        Bloqueante: aguarda até ``wait_seconds`` segundos pelo servidor ficar
        saudável. Em código async, chame via ``asyncio.to_thread``. Chamadas
        simultâneas esperam a que já está em andamento.
        Retorna True se o servidor estiver disponível ao final.
        """
        with self._lifecycle_lock:
            generation = self._generation
        return self._start(wait_seconds, generation)

    def _start(self, wait_seconds: int, generation: int) -> bool:
        with self._start_lock:
            with self._lifecycle_lock:
                if generation != self._generation:
                    return False
                self._starting = True
            try:
                return self._start_locked(wait_seconds, generation)
            finally:
                with self._lifecycle_lock:
                    if generation == self._generation:
                        self._starting = False

    def _open_log(self):
        if not self.log_path:
            return subprocess.DEVNULL
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = open(self.log_path, "ab")
            return self._log_file
        except OSError as exc:
            logger.warning("Não foi possível abrir o log do llama-server: %s", exc)
            return subprocess.DEVNULL

    def _close_log(self):
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None

    def set_n_ctx(self, n_ctx: int) -> bool:
        """Troca o tamanho do contexto.

        Retorna True quando um servidor iniciado por este cliente estava no ar
        e foi reiniciado (em segundo plano) com o novo ``--ctx-size``.
        """
        n_ctx = int(n_ctx)
        if n_ctx == self.n_ctx:
            return False
        self.n_ctx = n_ctx
        if not self.resident:
            return False
        logger.info("Reiniciando llama-server com --ctx-size %s", n_ctx)
        self.stop()
        self.start_in_background()
        return True

    def _listening_pids(self) -> set:
        """PIDs escutando na porta do servidor (Windows, via ``netstat``)."""
        if os.name != "nt":
            return set()
        try:
            return listening_pids(self.port, self.host)
        except Exception:
            return set()

    def _kill_orphan_on_port(self) -> bool:
        """Encerra o llama-server que ficou na porta de uma execução anterior.

        Um servidor deixado para trás (o app fechou à força, travou ou outro
        Victorique o abriu) pode continuar ocupado com pedidos antigos, então
        ele nunca é reaproveitado. Só mata processos cujo executável é o
        llama-server; qualquer outro programa na porta é deixado em paz.
        Retorna True quando algum foi encerrado e a porta ficou livre.
        """
        if os.name != "nt":
            return False
        victims = set()
        for pid in self._listening_pids():
            try:
                if stop_server_process(pid, "llama-server", self.server_exe.stem):
                    victims.add(pid)
            except (OSError, subprocess.SubprocessError):
                continue
        if not victims:
            return False
        # TerminateProcess is asynchronous: wait for the port to be released,
        # or the new server fails to bind it.
        for _ in range(40):
            if victims.isdisjoint(self._listening_pids()):
                return True
            time.sleep(0.25)
        logger.warning("llama-server antigo (PID %s) não liberou a porta %s",
                       ", ".join(victims), self.port)
        return False

    def _mark_ready(self, generation: int) -> bool:
        with self._lifecycle_lock:
            if generation != self._generation:
                return False
            self._available = True
            self._init_error = None
            return True

    def _start_locked(self, wait_seconds: int, generation: int) -> bool:
        if self._proc is not None:
            # The server this app started in this run: reuse it while it is
            # alive and answering (another caller may have just started it).
            if self._proc.poll() is None and self.is_alive():
                return self._mark_ready(generation)
            logger.warning("llama-server deste app parou de responder; reiniciando")
            with self._lifecycle_lock:
                if generation != self._generation:
                    return False
                self._stop_process()

        # Turning the AI on always starts a fresh server: one left on the port
        # by an earlier run may still be busy with old requests. It is only
        # closed when a new one can take its place.
        can_spawn = self.server_exe.is_file() and self.model_path.is_file()
        if can_spawn and self._kill_orphan_on_port():
            logger.info("llama-server antigo na porta %s encerrado; subindo um novo", self.port)
        elif self.is_alive():
            if os.environ.get("VICTORIQUE_RESTART_LOCAL_SERVERS") == "1":
                self._init_error = f"Não foi possível reiniciar o llama.cpp em {self._base_url}."
                logger.error(self._init_error)
                return False
            # It could not be replaced (another program on the port, no
            # permission, or no exe/model to start ours): use it, not fail.
            logger.warning(
                "Não foi possível reiniciar o servidor em %s; usando o que já está no ar",
                self._base_url,
            )
            return self._mark_ready(generation)

        if not self.server_exe.is_file():
            self._init_error = f"llama-server.exe não encontrado: {self.server_exe}"
            logger.error(self._init_error)
            return False

        if not self.model_path.is_file():
            self._init_error = f"Modelo GGUF não encontrado: {self.model_path}"
            logger.error(self._init_error)
            return False

        if self.mmproj_path and self.vision_projector is None:
            logger.warning("Projetor multimodal não encontrado: %s. O servidor será iniciado em modo texto.", self.mmproj_path)
        args = self.build_args()
        logger.info("Iniciando llama-server: %s", " ".join(args))

        with self._lifecycle_lock:
            if generation != self._generation:
                return False
            log = self._open_log()
            try:
                proc = self._proc = subprocess.Popen(
                    args,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except Exception as exc:
                self._close_log()
                self._init_error = f"Falha ao iniciar llama-server: {exc}"
                logger.error(self._init_error)
                return False

        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if self._proc is not proc:
                # stop() ran while the model loaded (mode switched, app closing).
                logger.info("Início do llama-server cancelado")
                return False
            if proc.poll() is not None:
                # Processo encerrou antes de ficar saudável.
                self._init_error = (
                    f"llama-server encerrou inesperadamente (código {proc.returncode})"
                    + (f"; veja {self.log_path}" if self.log_path else "")
                )
                logger.error(self._init_error)
                self._proc = None
                self._close_log()
                return False
            if self.is_alive():
                if not self._mark_ready(generation):
                    return False
                logger.info(
                    "llama-server saudável em %s após %.1fs",
                    self._base_url,
                    time.time() - (deadline - wait_seconds),
                )
                return True
            time.sleep(1.0)

        self._init_error = (
            f"llama-server não ficou saudável em {wait_seconds}s em {self._base_url}"
        )
        logger.error(self._init_error)
        with self._lifecycle_lock:
            if generation == self._generation:
                self._stop_process()
        return False

    def stop(self):
        """Para o servidor llama-server se foi iniciado por este cliente."""
        with self._lifecycle_lock:
            self._generation += 1
            self._starting = False
            self._stop_process()

    def _stop_process(self):
        # Cleared first, so a start still waiting for this process to load
        # sees it was cancelled instead of reporting a crash.
        proc, self._proc = self._proc, None
        self._available = False
        if proc is not None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Erro ao parar llama-server: %s", exc)
        self._close_log()

    # ------------------------------------------------------------------
    # HTTP API
    # ------------------------------------------------------------------

    async def list_models(self) -> List[Dict]:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(f"{self._base_url}/v1/models")
                if r.status_code == 200:
                    return r.json().get("data", [])
        except Exception as exc:  # pragma: no cover - network
            logger.debug("list_models falhou: %s", exc)
        return []

    @asynccontextmanager
    async def _chat_response(self, client: httpx.AsyncClient, payload: dict):
        """Retry context errors before streaming any part of a response."""
        messages = payload["messages"]
        history_start = int(bool(messages and messages[0]["role"] == "system"))
        user_turns = [i for i in range(history_start, len(messages)) if messages[i]["role"] == "user"]
        history_trimmed = False
        tool_results_compacted = False
        while True:
            async with client.stream(
                "POST", f"{self._base_url}/v1/chat/completions", json=payload
            ) as response:
                if response.status_code == 200:
                    yield response
                    return
                body = (await response.aread()).decode("utf-8", errors="replace")

            try:
                error = json.loads(body)
                context_exceeded = error["error"]["type"] == "exceed_context_size_error"
            except (ValueError, KeyError, TypeError):
                context_exceeded = False
            if response.status_code != 400 or not context_exceeded:
                raise RuntimeError(f"llama-server error ({response.status_code}): {body}")

            if len(user_turns) > 1:
                # Remove the oldest complete turns, preserving the current turn and its tool calls.
                drop = max(1, len(user_turns) // 2) if history_trimmed else 1
                user_turns = user_turns[drop:]
                payload["messages"] = messages[:history_start] + messages[user_turns[0]:]
                history_trimmed = True
                continue

            if not tool_results_compacted:
                current = payload["messages"]
                compacted = [
                    {**msg, "content": msg["content"][:1024] + "\n[resultado truncado]"}
                    if msg["role"] == "tool" and len(msg["content"]) > 1024 else msg
                    for msg in current
                ]
                if compacted != current:
                    payload["messages"] = compacted
                    tool_results_compacted = True
                    continue

            raise RuntimeError(
                "A mensagem e o contexto desta rodada ultrapassam o limite do llama.cpp. "
                "Reduza o texto ou os anexos, ou aumente o contexto nas preferências."
            )

    async def chat_stream(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        num_ctx: Optional[int] = None,
        max_tokens: int = 1024,
        tools: Optional[List[Dict]] = None,
        tool_calls_out: Optional[List[Dict]] = None,
        include_usage: bool = False,
        reasoning_budget: Optional[int] = None,
    ) -> AsyncGenerator[Union[str, ReasoningDelta, TokenUsage], None]:
        """Streaming de chat via llama-server (API compatível com OpenAI).

        Emite ``str`` para o texto da resposta e ``ReasoningDelta`` para o
        raciocínio interno (``reasoning_content``), que o chamador não deve
        misturar à resposta. Chamadas de ferramenta nativas são acumuladas e
        anexadas a ``tool_calls_out`` no formato interno
        ``{"id", "function": {"name", "arguments": dict}}``.
        """
        if not self.available:
            raise RuntimeError(
                "llama.cpp-server não disponível. Inicie com start() primeiro. "
                f"({self._init_error or 'sem servidor'})"
            )

        formatted: List[Dict[str, Any]] = []
        if system_prompt:
            formatted.append({"role": "system", "content": system_prompt})
        formatted.extend(to_openai_messages(messages))

        payload: Dict[str, Any] = {
            "model": model or str(self.model_path),
            "messages": formatted,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        if reasoning_budget is not None:
            payload["reasoning_budget"] = reasoning_budget
            payload["chat_template_kwargs"] = {"enable_thinking": reasoning_budget > 0}
        if include_usage:
            payload["stream_options"] = {"include_usage": True}

        pending_calls: Dict[int, Dict[str, Any]] = {}
        reasoning_chars = 0
        reasoning_limit_reached = False

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(600.0, connect=15.0),
            transport=self._transport,
        ) as client:
            if num_ctx and max_tokens > 0:
                last_user = next((msg for msg in reversed(messages) if msg["role"] == "user"), {})
                try:
                    payload = await fit_chat_payload(
                        client, self._base_url, payload, min(num_ctx, self.n_ctx),
                        last_user.get("attachment_previews"),
                    )
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    # Older servers may lack one of the tokenization endpoints.
                    logger.debug("Contagem prévia de contexto indisponível: %s", exc)
            async with self._chat_response(client, payload) as response:
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or [{}]
                    delta = choices[0].get("delta") or {}
                    if include_usage and choices[0].get("finish_reason"):
                        from app.models.events import FinishReason
                        yield FinishReason(choices[0]["finish_reason"])

                    reasoning = delta.get("reasoning_content")
                    if reasoning:
                        yield ReasoningDelta(reasoning)
                        reasoning_chars += len(reasoning)
                        if reasoning_budget and reasoning_chars >= reasoning_budget * 3:
                            reasoning_limit_reached = True
                            break
                    content = delta.get("content")
                    if content:
                        yield content
                    for part in delta.get("tool_calls") or []:
                        _merge_tool_call_delta(pending_calls, part)
                    if include_usage and isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                        counts = TokenUsage.from_counts(usage.get("prompt_tokens"), usage.get("completion_tokens"))
                        if counts is not None:
                            yield counts

        if reasoning_limit_reached and include_usage:
            from app.models.events import FinishReason
            yield FinishReason("reasoning_limit")

        if tool_calls_out is not None:
            for index in sorted(pending_calls):
                call = _finish_tool_call(pending_calls[index])
                if call:
                    tool_calls_out.append(call)

    async def generate_embeddings(
        self, text: str, model: Optional[str] = None
    ) -> List[float]:
        """llama-server pode não expor embeddings; retorna lista vazia se não suportar."""
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.post(
                    f"{self._base_url}/v1/embeddings",
                    json={"model": model or str(self.model_path), "input": text},
                )
                if r.status_code == 200:
                    data = r.json()
                    embs = data.get("data", [])
                    if embs:
                        return embs[0].get("embedding", [])
        except Exception as exc:  # pragma: no cover - network
            logger.debug("embeddings não suportado pelo llama-server: %s", exc)
        return []


# Instância global (configurada via variáveis de ambiente se presentes).
llama_cpp_server = LlamaCppServerClient(
    server_exe=os.environ.get("LLAMA_CPP_SERVER_EXE"),
    model_path=os.environ.get("LLAMA_CPP_MODEL_PATH"),
    mmproj_path=os.environ.get("LLAMA_CPP_MMPROJ"),
    mmproj_on_gpu=os.environ.get("LLAMA_CPP_MMPROJ_GPU") == "1",
    host=os.environ.get("LLAMA_CPP_HOST", DEFAULT_HOST),
    port=int(os.environ.get("LLAMA_CPP_PORT", str(DEFAULT_PORT))),
    n_ctx=int(os.environ.get("LLAMA_CPP_N_CTX", str(DEFAULT_N_CTX))),
    n_gpu_layers=DEFAULT_N_GPU_LAYERS,
    log_path=DATA_DIR / "llama-server.log",
)
