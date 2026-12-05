import json

import httpx
import pytest

from app.models.api_client import ApiClient, ApiConfiguration


def test_configuration_does_not_expose_the_key_or_reuse_it_on_another_host(tmp_path):
    pytest.importorskip("win32crypt")
    provider = ApiClient(tmp_path / "provider.json")
    public = provider.save(ApiConfiguration(url="https://provider.example/v1", model="vendor/model", key="test-key"))
    assert public["has_key"] and "key" not in public
    assert "test-key" not in provider.path.read_text(encoding="utf-8")
    assert provider.save(ApiConfiguration(url=public["url"], model="another"))["has_key"]
    assert not provider.save(ApiConfiguration(url="https://different.example/v1", model="another"))["has_key"]


async def test_custom_provider_streams_usage_and_assembled_tool_calls(tmp_path):
    requests = []

    def upstream(request):
        data = json.loads(request.content)
        requests.append(data)
        assert request.url.path == "/custom/chat/completions"
        if "stream_options" in data:
            return httpx.Response(400, json={"error": {"param": "stream_options"}})
        events = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1",
                "function": {"name": "calculate", "arguments": '{"expression":'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"1+1"}'}}]}}]},
            {"choices": [{"delta": {"content": "Resultado."}}]},
            {"choices": [], "usage": {"prompt_tokens": 31, "completion_tokens": 3}},
        ]
        stream = "".join("data: " + json.dumps(frame) + "\n\n" for frame in events) + "data: [DONE]\n\n"
        return httpx.Response(200, text=stream, headers={"Content-Type": "text/event-stream"})

    provider = ApiClient(tmp_path / "provider.json", httpx.MockTransport(upstream))
    provider.save(ApiConfiguration(url="http://127.0.0.1:1234/custom", model="alternate"))
    calls = []
    results = [item async for item in provider.chat_stream(
        [{"role": "user", "content": "Quanto?"}], tool_calls_out=calls, include_usage=True,
    )]
    assert results[0] == "Resultado."
    assert results[1].input_tokens == 31
    assert calls == [{"id": "call_1", "function": {"name": "calculate", "arguments": {"expression": "1+1"}}}]
    assert len(requests) == 2


def test_model_api_is_available_in_normal_chat(client, monkeypatch, tmp_path):
    from app import main
    pytest.importorskip("win32crypt")

    def upstream(request):
        payload = json.loads(request.content)
        assert payload["model"] == "api/test"
        assert request.headers["Authorization"] == "Bearer fixture-key"
        assert "tools" not in payload
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "A API respondeu."}}],
            "usage": {"prompt_tokens": 18, "completion_tokens": 3},
        })

    monkeypatch.setattr(main.api_client, "path", tmp_path / "provider.json")
    monkeypatch.setattr(main.api_client, "transport", httpx.MockTransport(upstream))
    response = client.put("/api/model-provider", json={
        "url": "https://example.test/v1", "model": "api/test", "tools": False, "key": "fixture-key",
    })
    assert response.is_success
    response = client.post("/api/chat", json={"backend": "api", "message": "Oi", "voice": {"route": "disabled"}})
    assert response.is_success and "A API respondeu." in response.text
    assert '"input_tokens": 18' in response.text
