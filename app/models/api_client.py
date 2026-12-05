"""User-configured endpoint implementing the Chat Completions protocol."""
from base64 import b64decode, b64encode
import json
import os
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, SecretStr, field_validator

from app.config import DATA_DIR
from app.models.events import ReasoningDelta, TokenUsage
from app.models.llama_cpp_server_client import (
    _finish_tool_call, _merge_tool_call_delta, to_openai_messages,
)


class ApiConfiguration(BaseModel):
    url: str = Field(min_length=1, max_length=1000)
    model: str = Field(min_length=1, max_length=240)
    key: SecretStr | None = Field(default=None, max_length=4096)
    tools: bool = True

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value):
        value = value.strip().rstrip("/")
        uri = urlsplit(value)
        if uri.port == 0:
            raise ValueError("Porta da API inválida.")
        loopback = uri.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not uri.hostname or uri.username is not None or uri.query or uri.fragment
                or "\\" in value or any(c.isspace() for c in value)
                or (uri.scheme != "https" and not (loopback and uri.scheme == "http"))):
            raise ValueError("Use HTTPS ou um endereço HTTP local, sem credenciais na URL.")
        if not uri.path.endswith("/chat/completions"):
            value += "/chat/completions"
        return value

    @field_validator("model")
    @classmethod
    def model_id(cls, value):
        if not value.strip() or any(ord(c) < 32 for c in value):
            raise ValueError("Informe o identificador do modelo no provedor.")
        return value.strip()


class ApiClient:
    def __init__(self, path: Path, transport=None):
        self.path = path
        self.transport = transport
        self.lock = RLock()

    def _load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def public(self):
        with self.lock:
            record = self._load()
        return {
            "url": record.get("url", ""), "model": record.get("model", ""),
            "tools": record.get("tools", True), "has_key": bool(record.get("protected_key")),
            "configured": bool(record.get("url") and record.get("model")),
        }

    def save(self, config: ApiConfiguration):
        with self.lock:
            record = self._load()
            key = record.get("protected_key") if record.get("url") == config.url else None
            if config.key is not None:
                value = config.key.get_secret_value().strip()
                if any(ord(char) < 32 or ord(char) > 126 for char in value):
                    raise ValueError("A chave de API contém caracteres inválidos.")
                if value:
                    import win32crypt
                    protected = win32crypt.CryptProtectData(value.encode(), "Victorique API", None, None, None, 1)
                    key = b64encode(protected).decode("ascii")
                else:
                    key = None
            payload = {"url": config.url, "model": config.model, "tools": config.tools, "protected_key": key}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, self.path)
            return self.public()

    async def chat_stream(self, messages, *, system_prompt=None, temperature=.7,
                          max_tokens=1024, tools=None, tool_calls_out=None, include_usage=False, **_):
        with self.lock:
            record = self._load()
        if not record.get("url") or not record.get("model"):
            raise RuntimeError("Configure a URL e o modelo em Configurações → Modelo e respostas.")
        headers = {}
        if key := record.get("protected_key"):
            import win32crypt
            try:
                _, secret = win32crypt.CryptUnprotectData(b64decode(key), None, None, None, 1)
            except Exception as exc:
                raise RuntimeError("A chave não pôde ser aberta. Salve-a novamente neste Windows.") from exc
            headers["Authorization"] = "Bearer " + secret.decode()

        formatted = to_openai_messages(messages)
        if system_prompt:
            formatted.insert(0, {"role": "system", "content": system_prompt})
        payload = {"model": record["model"], "messages": formatted, "stream": True,
                   "temperature": temperature, "max_tokens": max_tokens}
        if tools and record.get("tools", True):
            payload["tools"] = tools
        if include_usage:
            payload["stream_options"] = {"include_usage": True}
        pending = {}
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(180, connect=10), transport=self.transport, follow_redirects=False, trust_env=False,
        ) as client:
            while True:
                async with client.stream("POST", record["url"], headers=headers, json=payload) as response:
                    if not response.is_success:
                        status = response.status_code
                        if status in (400, 422):
                            # Retry only rejected options, before any generation has streamed.
                            body = (await response.aread())[:8192].decode(errors="replace").lower()
                            if "stream_options" in payload and ("stream_options" in body or "include_usage" in body):
                                del payload["stream_options"]
                                continue
                            if "max_tokens" in payload and "max_completion_tokens" in body:
                                payload["max_completion_tokens"] = payload.pop("max_tokens")
                                continue
                            if "temperature" in payload and "temperature" in body:
                                del payload["temperature"]
                                continue
                            if "tools" in payload and ("tool" in body or "function" in body):
                                raise RuntimeError("O provedor recusou ferramentas. Desative-as na configuração da API.")
                        raise RuntimeError(f"O provedor de IA retornou HTTP {status}. Confira a URL, a chave e o modelo.")
                    if "application/json" in response.headers.get("content-type", ""):
                        frame = json.loads(await response.aread())
                        for item in _decode(frame, pending, include_usage):
                            yield item
                    else:
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                break
                            try:
                                frame = json.loads(data)
                            except ValueError:
                                continue
                            for item in _decode(frame, pending, include_usage):
                                yield item
                    break
        if tool_calls_out is not None:
            for index in sorted(pending):
                if call := _finish_tool_call(pending[index]):
                    tool_calls_out.append(call)


def _decode(frame, pending, include_usage):
    if not isinstance(frame, dict) or frame.get("error"):
        raise RuntimeError("O provedor encerrou a resposta com erro.")
    choices = frame.get("choices") or []
    if choices:
        if include_usage and choices[0].get("finish_reason"):
            from app.models.events import FinishReason
            yield FinishReason(choices[0]["finish_reason"])
        message = choices[0].get("delta") or choices[0].get("message") or {}
        thinking = message.get("reasoning_content") or message.get("reasoning")
        if isinstance(thinking, str) and thinking:
            yield ReasoningDelta(thinking)
        if isinstance(content := message.get("content"), str) and content:
            yield content
        for index, call in enumerate(message.get("tool_calls") or []):
            _merge_tool_call_delta(pending, {"index": index, **call})
    usage = frame.get("usage")
    if include_usage and isinstance(usage, dict):
        if counts := TokenUsage.from_counts(usage.get("prompt_tokens"), usage.get("completion_tokens")):
            yield counts


api_client = ApiClient(DATA_DIR / "model-api.json")
