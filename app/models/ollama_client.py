import asyncio
from contextlib import asynccontextmanager
from ipaddress import ip_address
import json
import logging
import time
from typing import AsyncGenerator, Optional, List, Dict, Any
from urllib.parse import urlsplit
import httpx

from app.config import settings
from app.models.events import ReasoningDelta, TokenUsage

logger = logging.getLogger("ollama_client")

# Probes (health, model list) must answer fast: on Windows a refused connection
# to 127.0.0.1 alone takes about 2 s, and the UI asks every 30 s.
PROBE_TIMEOUT = httpx.Timeout(5.0, connect=2.0)
# Windows may take just over 2 s to report a refused local connection.
UNLOAD_TIMEOUT = httpx.Timeout(10.0, connect=4.0)
# After a failed connection, probes and embeddings skip Ollama for a while
# instead of paying that delay again on every message.
DOWN_SECONDS = 20.0
CHAT_KEEP_ALIVE = "45s"


def _model_key(model: str) -> str:
    model = model.lower()
    return model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"


class OllamaClient:
    def __init__(self, base_url: Optional[str] = None):
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self.timeout = httpx.Timeout(120.0, connect=10.0)
        self._down_until = 0.0
        host = urlsplit(self.base_url).hostname
        try:
            self.local = host == "localhost" or ip_address(host or "").is_loopback
        except ValueError:
            self.local = False
        self._chat_models: set[str] = set()

    async def unload_chat_models(self, *, keep: str | None = None) -> None:
        """Release runners requested by Victorique and wait for /api/ps to confirm."""
        targets = self._chat_models - ({_model_key(keep)} if keep else set())
        if not targets:
            return
        try:
            async with asyncio.timeout(15), httpx.AsyncClient(timeout=UNLOAD_TIMEOUT) as client:
                for name in sorted(targets):
                    response = await client.post(
                        f"{self.base_url}/api/generate", json={"model": name, "keep_alive": 0}
                    )
                    if response.status_code != 404:
                        response.raise_for_status()
                while True:
                    response = await client.get(f"{self.base_url}/api/ps")
                    response.raise_for_status()
                    running = {_model_key(model["name"]) for model in response.json().get("models", [])
                               if model.get("name")}
                    if not targets & running:
                        break
                    await asyncio.sleep(.2)
        except httpx.ConnectError:
            # The daemon may have already exited or been restarted.
            pass
        except (httpx.HTTPError, TimeoutError) as exc:
            raise RuntimeError("O Ollama ainda não confirmou a liberação do modelo anterior.") from exc
        self._chat_models.difference_update(targets)

    def _mark(self, reachable: bool) -> None:
        self._down_until = 0.0 if reachable else time.monotonic() + DOWN_SECONDS

    def recently_down(self) -> bool:
        """True while a recent connection attempt failed (cleared on success)."""
        return time.monotonic() < self._down_until

    async def get_version(self) -> Optional[str]:
        """Ollama's version, or None when it is not running."""
        if self.recently_down():
            return None
        try:
            async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
                resp = await client.get(f"{self.base_url}/api/version")
            if resp.status_code == 200:
                self._mark(True)
                return str(resp.json().get("version") or "")
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self._mark(False)
            logger.debug(f"Ollama healthcheck failed: {e}")
        except Exception as e:
            logger.debug(f"Ollama healthcheck failed: {e}")
        return None

    async def is_alive(self) -> bool:
        """Verifies if the Ollama service is reachable."""
        return await self.get_version() is not None

    async def list_models(self) -> List[Dict[str, Any]]:
        """Returns the list of locally available models."""
        if self.recently_down():
            return []
        try:
            async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
            if resp.status_code == 200:
                self._mark(True)
                return resp.json().get("models", [])
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self._mark(False)
            logger.info(f"Ollama indisponível ao listar modelos: {e}")
        except Exception as e:
            logger.error(f"Error listing models: {e}")
        return []

    async def pull_model_stream(self, model_name: str) -> AsyncGenerator[Dict[str, Any], None]:
        """Streams model download progress."""
        url = f"{self.base_url}/api/pull"
        payload = {"name": model_name, "stream": True}
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("POST", url, json=payload) as response:
                async for line in response.aiter_lines():
                    if line.strip():
                        try:
                            yield json.loads(line)
                        except json.JSONDecodeError:
                            continue

    @asynccontextmanager
    async def _chat_response(self, client, url, payload, model):
        key = _model_key(model)
        newly_tracked = self.local and key not in self._chat_models
        if newly_tracked:
            # An interrupted request may start loading before it sends headers.
            self._chat_models.add(key)
        try:
            async with client.stream("POST", url, json=payload) as response:
                if newly_tracked and response.status_code == 404:
                    self._chat_models.discard(key)
                yield response
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if newly_tracked:
                self._chat_models.discard(key)
            raise

    async def chat_stream(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        num_ctx: Optional[int] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_calls_out: Optional[List[Dict[str, Any]]] = None,
        include_usage: bool = False,
    ):
        """
        Sends a conversation to Ollama and streams the response tokens in real-time.
        Closing this generator closes the HTTP connection, which makes Ollama stop
        generating (best-effort cancellation supported by the local API).

        When `tools` is provided, any tool calls requested by the model are
        appended to `tool_calls_out` (normalized) and are NOT executed here.
        The caller is responsible for validating and running them.
        """
        model = model or settings.default_model
        temperature = temperature if temperature is not None else settings.temperature

        formatted_messages = []
        if system_prompt:
            formatted_messages.append({"role": "system", "content": system_prompt})
        formatted_messages.extend(messages)

        options = {
            "temperature": temperature,
            "num_ctx": num_ctx or settings.max_context_tokens,
        }
        if max_tokens:
            options["num_predict"] = max_tokens

        payload = {
            "model": model,
            "messages": formatted_messages,
            "stream": True,
            "options": options,
        }
        if settings.ollama_thinking is not None:
            payload["think"] = settings.ollama_thinking
        if tools:
            payload["tools"] = tools
        if self.local:
            await self.unload_chat_models(keep=model)
            payload["keep_alive"] = CHAT_KEEP_ALIVE

        url = f"{self.base_url}/api/chat"
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=15.0)) as client:
            async with self._chat_response(client, url, payload, model) as response:
                if response.status_code != 200:
                    err_body = await response.aread()
                    raise RuntimeError(f"Ollama error ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}")

                async for line in response.aiter_lines():
                    if line.strip():
                        try:
                            data = json.loads(line)
                            if not isinstance(data, dict):
                                continue
                            if data.get("error"):
                                raise RuntimeError(str(data["error"]))
                            msg = data.get("message") or {}
                            if not isinstance(msg, dict):
                                continue
                            thinking = msg.get("thinking")
                            if include_usage and isinstance(thinking, str) and thinking:
                                yield ReasoningDelta(thinking)
                            content = msg.get("content", "")
                            if content:
                                yield content

                            for raw_call in msg.get("tool_calls") or []:
                                if not isinstance(raw_call, dict):
                                    continue
                                function = raw_call.get("function") or {}
                                name = function.get("name")
                                if not name:
                                    continue
                                arguments = function.get("arguments")
                                if isinstance(arguments, str):
                                    try:
                                        arguments = json.loads(arguments)
                                    except json.JSONDecodeError:
                                        arguments = {"_raw": arguments}
                                if not isinstance(arguments, dict):
                                    arguments = {}
                                if tool_calls_out is not None:
                                    tool_calls_out.append({
                                        "function": {
                                            "name": name,
                                            "arguments": arguments,
                                        }
                                    })

                            if data.get("done", False):
                                if include_usage and data.get("done_reason"):
                                    from app.models.events import FinishReason
                                    yield FinishReason(data["done_reason"])
                                if include_usage:
                                    usage = TokenUsage.from_counts(data.get("prompt_eval_count"), data.get("eval_count"))
                                    if usage is not None:
                                        yield usage
                                break
                        except json.JSONDecodeError:
                            continue

    async def vision_capability(self, model: str) -> bool | None:
        """Return None when the runner cannot report model capabilities."""
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.post(f"{self.base_url}/api/show", json={"model": model})
            if response.status_code == 404:
                return False
            capabilities = response.json().get("capabilities") if response.is_success else None
        except (httpx.RequestError, ValueError):
            return None
        return "vision" in capabilities if isinstance(capabilities, list) else None

    async def generate_embeddings_batch(self, texts: list[str]) -> list[list[float]]:
        if self.recently_down():
            return []
        payload = {"model": settings.embedding_model, "input": texts}
        if self.local:
            payload["keep_alive"] = 0
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                response = await client.post(f"{self.base_url}/api/embed", json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            self._mark(False)
            return []
        except httpx.RequestError:
            return []
        if not response.is_success:
            return []
        return response.json().get("embeddings") or []

    async def generate_embeddings(self, text: str, model: Optional[str] = None) -> List[float]:
        """
        Generates dense vector embeddings using local Ollama model.
        """
        if self.recently_down():
            raise httpx.ConnectError("Ollama offline (verificado há pouco)")
        model = model or settings.embedding_model
        url = f"{self.base_url}/api/embeddings"
        payload = {"model": model, "prompt": text}
        if self.local:
            payload["keep_alive"] = 0

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            self._mark(False)
            raise
        self._mark(True)
        if resp.status_code == 200:
            data = resp.json()
            return data.get("embedding", [])
        raise RuntimeError(f"Failed to generate embeddings: {resp.text}")

ollama_client = OllamaClient()
