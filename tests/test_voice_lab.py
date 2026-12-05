def test_voice_sample_uses_selected_reference(client, monkeypatch):
    from app import main
    class Voice:
        available = True
        def audio(self, text, language, emotion):
            assert (text, language, emotion) == ("こんにちは", "ja", "séria")
            return b"RIFFtest"
    monkeypatch.setattr(main, "tts_engine", Voice())
    monkeypatch.setattr(main.settings, "tts_enabled", True)
    response = client.post("/api/tts/audio", json={"text":"こんにちは", "language":"ja", "emotion":"séria"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.content == b"RIFFtest"


def test_empty_voice_request_is_rejected(client):
    assert client.post("/api/tts/audio", json={"text":""}).status_code == 422


def test_voice_disabled(client, monkeypatch):
    from app import main
    monkeypatch.setattr(main.settings, "tts_enabled", False)
    assert client.post("/api/tts/audio", json={"text":"Olá"}).status_code == 503


def test_saved_demo_is_available_with_synthesis_disabled(client, monkeypatch, test_data_dir):
    from app import main
    voice_dir = test_data_dir / "voice"
    voice_dir.mkdir(exist_ok=True)
    demo = voice_dir / "victorique.wav"
    demo.write_bytes(b"RIFF demo")
    monkeypatch.setattr(main.settings, "tts_enabled", False)
    try:
        assert client.get("/api/tts/status").json()["demo_available"]
        assert client.get("/api/tts/demo").content == b"RIFF demo"
    finally:
        demo.unlink()


def test_chatterbox_reuses_existing_references_without_writing_profiles(monkeypatch, tmp_path):
    from app.voice import provider
    from app.voice.profiles import LEGACY_PROFILE_ID, ProfileStore

    voice = tmp_path / "voice"
    references = voice / "references"
    references.mkdir(parents=True)
    for name in ("normal.wav", "explicação.wav"):
        (references / name).touch()
    profiles = ProfileStore(voice / "profiles.json")
    monkeypatch.setattr(provider.tts_engine, "identity_store", profiles)
    monkeypatch.setattr(provider, "DATA_DIR", tmp_path)
    chatter = provider.tts_engine.providers[1]
    monkeypatch.setattr(chatter, "status", lambda: {
        "available": True, "capabilities": {"languages": ["pt", "ja"]},
    })
    options = provider.SpeechOptions(language="pt", route="chatterbox",
                                     profile_id=LEGACY_PROFILE_ID, emotion="explicação")
    (_, _, profile), = provider.tts_engine._candidates(options, require_enabled=False)
    assert profile.reference == "explicação.wav"
    assert profiles.public()[0]["id"] == LEGACY_PROFILE_ID
    assert not profiles.path.exists()


def test_chat_reads_final_response_once_with_selected_language(client, monkeypatch):
    from app import main
    monkeypatch.setattr("app.voice.chat_lead.VOICE_LEAD_SECONDS", 0)

    spoken = []

    async def chat(**options):
        assert options["managed_voice"]
        assert options["conversation_language"] == "ja"
        yield main.sse_event({"type": "token", "content": "こんにちは"})
        yield main.sse_event({"type": "done", "content": "こんにちは", "message_id": "voice-test"})

    def speak(text, options, response_id):
        spoken.append((text, options.language, response_id))

    monkeypatch.setattr(main.assistant_engine, "chat_stream", chat)
    monkeypatch.setattr(main.settings, "tts_enabled", True)
    monkeypatch.setattr(main.settings, "tts_speak_responses", True)
    monkeypatch.setattr(main.tts_engine, "speak_async", speak)
    response = client.post("/api/chat", json={"message": "Olá", "conversation_language": "ja",
                                              "voice": {"language": "ja", "interrupt": False}})
    assert response.status_code == 200
    assert spoken == [("こんにちは", "ja", "voice-test")]


def test_chat_queues_the_first_sentence_before_text_finishes(client, monkeypatch):
    from app import main
    monkeypatch.setattr("app.voice.chat_lead.VOICE_LEAD_SECONDS", 0)

    first = "O primeiro trecho da resposta já está pronto."
    last = "Este é o trecho final"
    queued = []

    class Speech:
        def append(self, text):
            queued.append(text)

        def finish(self):
            queued.append("finished")

        def cancel(self):
            queued.append("cancelled")

    async def chat(**options):
        yield main.sse_event({"type": "reasoning", "content": "Raciocínio privado.", "voice": True})
        yield main.sse_event({"type": "token", "content": first})
        assert queued == [first]
        yield main.sse_event({"type": "usage", "input_tokens": 123, "output_tokens": 40})
        yield main.sse_event({"type": "done", "content": first + " " + last, "message_id": "voice-test"})

    def speak(first_part, options, response_id):
        queued.append(first_part)
        return Speech()

    monkeypatch.setattr(main.assistant_engine, "chat_stream", chat)
    monkeypatch.setattr(main.settings, "tts_enabled", True)
    monkeypatch.setattr(main.settings, "tts_speak_responses", True)
    monkeypatch.setattr(main.tts_engine, "speak_stream", speak)
    response = client.post("/api/chat", json={"message": "Olá", "voice": {"interrupt": False}})
    assert response.status_code == 200
    assert queued == [first, last, "finished"]
    assert '"output_tokens": 40' in response.text



def test_ollama_releases_vram_only_after_the_reply_and_only_under_pressure(client, monkeypatch):
    from app import main

    first = "O primeiro trecho já pode entrar na fila."
    for pressure in (True, False):
        order = []
        gates = []

        class Speech:
            def finish(self):
                order.append("speech finished")

        def speak(text, options, response_id):
            assert text == first
            gates.append(options.ollama_released)
            assert not gates[0].is_set()
            order.append("queued")
            return Speech()

        async def chat(**options):
            yield main.sse_event({"type": "token", "content": first})
            assert order == ["queued"]
            yield main.sse_event({"type": "done", "content": first, "message_id": "answer"})
            order.append("chat finished")

        async def unload():
            assert not gates[0].is_set()
            order.append("unloaded")

        monkeypatch.setattr("app.voice.chat_lead.VOICE_LEAD_SECONDS", 0)
        monkeypatch.setattr(main.ollama_client, "local", True)
        monkeypatch.setattr(main.ollama_client, "unload_chat_models", unload)
        monkeypatch.setattr(main.assistant_engine, "chat_stream", chat)
        monkeypatch.setattr(main.settings, "tts_enabled", True)
        monkeypatch.setattr(main.settings, "tts_speak_responses", True)
        monkeypatch.setattr(main.tts_engine, "can_share_ollama_gpu", lambda options: True)
        monkeypatch.setattr(main.tts_engine, "ollama_gpu_pressure", lambda: pressure)
        monkeypatch.setattr(main.tts_engine, "speak_stream", speak)
        response = client.post("/api/chat", json={"message": "Olá", "backend": "ollama",
                                                 "voice": {"route": "omnivoice", "interrupt": False}})
        assert response.status_code == 200
        assert order == ["queued", "speech finished", "chat finished"] + (["unloaded"] if pressure else [])
        assert gates[0].is_set()


def test_authorization_finishes_any_speech_already_queued(client, monkeypatch):
    from app import main
    queued = []
    class Speech:
        future = None
        def append(self, text):
            queued.append(("append", text))
        def finish(self):
            queued.append("finished")
        def cancel(self):
            queued.append("cancelled")
    async def chat(**kwargs):
        yield main.sse_event({"type": "token", "content": "Entendi a tarefa."})
        yield main.sse_event({"type": "authorization_required", "tool": "write_file"})
        yield main.sse_event({"type": "done", "content": "Entendi a tarefa.", "pending_action_id": "123"})
    def start(first, options, response_id):
        queued.append(("start", first))
        return Speech()
    monkeypatch.setattr(main.assistant_engine, "chat_stream", chat)
    monkeypatch.setattr(main.settings, "tts_enabled", True)
    monkeypatch.setattr(main.settings, "tts_speak_responses", True)
    monkeypatch.setattr(main.tts_engine, "speak_stream", start)
    monkeypatch.setattr("app.voice.chat_lead.VOICE_LEAD_SECONDS", 0)
    result = client.post("/api/chat", json={"message": "Teste", "voice": {"interrupt": False}})
    assert result.status_code == 200
    assert queued == [("start", "Entendi a tarefa."), "finished"]


async def test_voice_lead_holds_only_the_start_and_keeps_consuming(monkeypatch):
    import asyncio
    from app.core.sse import sse_event
    from app.voice.chat_lead import ChatLead

    monkeypatch.setattr("app.voice.chat_lead.VOICE_LEAD_SECONDS", .04)
    lead = ChatLead(True)
    progressed = asyncio.Event()

    async def source():
        yield sse_event({"type": "meta"})
        lead.start(None)
        yield sse_event({"type": "token", "content": "primeiro"})
        progressed.set()
        yield sse_event({"type": "token", "content": "segundo"})

    started = asyncio.get_running_loop().time()
    stream = lead.stream(source())
    assert "meta" in await anext(stream)
    await asyncio.wait_for(progressed.wait(), 1)
    assert "primeiro" in await anext(stream)
    assert asyncio.get_running_loop().time() - started >= .04
    assert "segundo" in await anext(stream)
    assert [part async for part in stream] == []


def test_spoken_copy_excludes_nested_and_unclosed_thought():
    from app.voice.speech_text import normalize, streaming_boundary

    text = ("Texto público. <PENSAMENTO>Comentário privado. "
            "<think>Outro raciocínio.</think></PENSAMENTO> Final público. "
            "<analysis>Reflexão sem fechamento.")
    assert normalize(text) == "Texto público. Final público."
    assert normalize("<pensamento>Somente raciocínio.") == ""
    assert streaming_boundary("<pensamento>Esta frase privada tem pontuação. ") == 0


def test_streaming_crosses_completed_markup_and_excludes_private_text():
    from app.voice.speech_text import normalize, streaming_boundary, sentences
    text = "<think>Segredo.</think> [fonte](https://example.com) A resposta está pronta. Continuação"
    boundary = streaming_boundary(text)
    assert boundary > 0
    spoken = normalize(text[:boundary])
    assert "Segredo" not in spoken and "A resposta está pronta." in spoken
    assert normalize("1. Valor de R$ 1.500,50. 🌟") == "Valor de 1500 reais e 50 centavos."
    assert sentences("1. Primeiro item. 2. Outro.") == ["1. Primeiro item.", "2. Outro."]


def test_cancelling_synthesis_does_not_close_resident_engine():
    import pytest
    from threading import Event
    from app.voice.provider import tts_engine
    from app.voice.runtime import AudioError
    class Provider:
        device = "CPU"
        closed = 0
        def close(self):
            self.closed += 1
    provider = Provider()
    cancel = Event()
    with pytest.raises(AudioError) as error:
        with tts_engine._inference(provider, cancel, 5) as internal:
            cancel.set()
            assert internal.wait(2)
    assert error.value.code == "cancelled" and provider.closed == 0
    tts_engine.resources.active = None


def test_japanese_numeric_segment_does_not_invoke_translation(monkeypatch):
    from threading import Event
    from app.voice.provider import SpeechOptions, tts_engine
    from app.voice.translation import LocalTranslationProvider
    async def forbidden(*args, **kwargs):
        raise AssertionError("Não precisa traduzir números.")
    monkeypatch.setattr(LocalTranslationProvider, "translate", forbidden)
    assert tts_engine._prepare("2026!", SpeechOptions(language="ja"), Event()) == ["2026!"]


def test_voice_cache_is_opt_in_and_honors_size_and_expiry(tmp_path):
    import os
    import time
    from app.voice.cache import AudioCache

    cache = AudioCache(tmp_path, max_bytes=20, ttl_seconds=10)
    key = "a" * 64
    cache.store(key, b"RIFF preview", approved_recurring=False)
    assert cache.lookup(key, approved_recurring=True) is None
    cache.store(key, b"RIFF preview", approved_recurring=True)
    path = cache.lookup(key, approved_recurring=True)
    assert path.read_bytes() == b"RIFF preview"
    assert cache.lookup(key, approved_recurring=False) is None
    old = time.time() - 20
    os.utime(path, (old, old))
    assert cache.lookup(key, approved_recurring=True) is None
    assert cache.cleanup()["removed"] == 1
    cache.store(key, b"RIFF" + b"x" * 20, approved_recurring=True)
    assert cache.lookup(key, approved_recurring=True) is None


def test_synthesis_timeout_emits_an_error_without_cancelling_the_queue():
    import pytest
    from app.voice.provider import tts_engine
    from app.voice.runtime import AudioError

    class SlowProvider:
        def close(self):
            pass

    def slow(cancel):
        with tts_engine._inference(SlowProvider(), cancel, timeout=.01) as inference_cancel:
            assert inference_cancel.wait(2)
            assert not cancel.is_set()

    future = tts_engine.queue.submit(slow, response_id="synthesis-deadline")
    with pytest.raises(AudioError) as error:
        future.result(timeout=5)
    assert error.value.code == "timeout"


def test_omnivoice_cli_waits_for_configured_watchdog_and_reports_model_state(monkeypatch, tmp_path):
    import subprocess
    from threading import Event
    from app.voice import omnivoice
    from app.voice.runtime import VoiceProfile

    engine = omnivoice.OmniVoiceProvider()
    engine.device = "CPU"
    monkeypatch.setattr(engine, "_flags", lambda path: {"--model", "--codec", "--lang", "--steps", "--device"})
    calls = []
    output = tmp_path / "speech.wav"

    class Process:
        returncode = None
        def poll(self):
            return self.returncode
        def communicate(self, payload, timeout):
            calls.append(payload)
            if len(calls) <= 3:
                raise subprocess.TimeoutExpired("test", timeout)
            output.write_bytes(b"RIFF fake")
            self.returncode = 0
            return b"", b""
    class Worker:
        def __init__(self, *args, **kwargs):
            self.process = Process()
        def close(self):
            pass

    monkeypatch.setattr(omnivoice, "OwnedProcess", Worker)
    # Time advancing beyond the former hard-coded 120-second limit does not abort.
    clock = iter([0, 200, 400, 600, 800])
    monkeypatch.setattr(omnivoice, "monotonic", lambda: next(clock, 1000))
    result = engine._cli_wav("Olá.", VoiceProfile(), Event(), omnivoice.OmniOptions(), output, None)
    assert result == b"RIFF fake"
    assert calls == [b"Ol\xc3\xa1.", None, None, None]
    assert engine.status()["model_state"] == "unloaded"


def test_omnivoice_cli_failure_reports_exit_without_exposing_speech(monkeypatch, tmp_path):
    from threading import Event
    import pytest
    from app.voice import omnivoice
    from app.voice.runtime import AudioError, VoiceProfile

    engine = omnivoice.OmniVoiceProvider()
    engine.device = "CPU"
    monkeypatch.setattr(engine, "_flags", lambda path: {"--model", "--codec", "--lang", "--steps", "--device"})
    class Worker:
        def __init__(self, *args, **kwargs):
            self.process = self
            self.returncode = 7
        def poll(self):
            return self.returncode
        def communicate(self, payload, timeout):
            return b"", "segredo da transcrição".encode()
        def close(self):
            pass
    monkeypatch.setattr(omnivoice, "OwnedProcess", Worker)
    with pytest.raises(AudioError) as error:
        engine._cli_wav("texto pessoal", VoiceProfile(), Event(), omnivoice.OmniOptions(), tmp_path / "out.wav", None)
    assert "código 7" in str(error.value)
    assert "segredo" not in str(error.value) and "texto pessoal" not in str(error.value)


def test_loaded_omnivoice_is_kept_across_idle_and_memory_reclamation():
    from threading import Event
    from app.voice.provider import TTSProviderManager
    from app.voice.runtime import AudioResourceManager

    class Model:
        name = "omnivoice.cpp"
        def __init__(self):
            self.closed = 0
        def close(self):
            self.closed += 1

    resources = AudioResourceManager()
    resources.idle_seconds = 0
    model = Model()
    with resources.use(model, Event()):
        pass
    resources.unload_idle()
    TTSProviderManager._reclaim_inactive(type("Manager", (), {"resources": resources})())
    assert resources.active is model and model.closed == 0
    resources.close()
    assert model.closed == 1



def test_omnivoice_auto_reserves_vram_without_counting_resident_weights_twice(tmp_path):
    from types import SimpleNamespace
    from app.voice.resources import ResourceScheduler

    model = tmp_path / "model.gguf"
    codec = tmp_path / "codec.gguf"
    for path in (model, codec):
        with path.open("wb") as file:
            file.truncate(64 * 1024**2)
    provider = SimpleNamespace(device="Auto", model=model, codec=codec, active_device=None)
    sample = {"vram_total": 6 * 1024**3}
    scheduler = ResourceScheduler(sample=lambda: sample)
    try:
        sample["vram_used"] = sample["vram_total"] - 800 * 1024**2
        assert scheduler.reserve_tts_model(provider, keep_llm=True) == "CPU"
        provider.active_device = "Vulkan0"
        assert scheduler.reserve_tts_model(provider, keep_llm=True) == "Vulkan0"
        sample["vram_used"] = sample["vram_total"] - 600 * 1024**2
        assert scheduler.reserve_tts_model(provider, keep_llm=True) == "CPU"
        sample.clear()
        assert scheduler.reserve_tts_model(provider) == "CPU"
    finally:
        scheduler.shutdown.set()


def test_voice_overlap_samples_memory_before_first_admission():
    from app.voice.resources import ResourceScheduler

    scheduler = ResourceScheduler(sample=lambda: {"ram_available": 3 * 1024**3})
    try:
        scheduler.active.add("llm")
        assert scheduler.try_acquire("tts_overlap")
        assert "tts_overlap" in scheduler.active
    finally:
        scheduler.shutdown.set()


def test_omnivoice_evicts_old_reference_before_registering_another(monkeypatch, tmp_path):
    from threading import Event
    import httpx
    from app.voice import omnivoice
    from app.voice.runtime import VoiceProfile

    directory = tmp_path / "voice/references"
    directory.mkdir(parents=True)
    (directory / "sample.wav").write_bytes(b"reference")
    monkeypatch.setattr(omnivoice, "DATA_DIR", tmp_path)
    provider = omnivoice.OmniVoiceProvider()
    provider.url = "http://127.0.0.1:8888"
    provider.registered.update((f"profile-{index}", None) for index in range(16))
    requests = []
    def handler(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(200, json={"status": "ok"})
    monkeypatch.setattr(provider, "_client", lambda timeout: httpx.Client(transport=httpx.MockTransport(handler)))
    profile = VoiceProfile(reference="sample.wav", reference_transcript="Olá", authorized_reference=True)
    name = provider._voice_name(profile, Event())
    assert requests[0] == ("DELETE", "/v1/audio/voices/profile-0")
    assert requests[1] == ("POST", "/v1/audio/voices")
    assert name in provider.registered and len(provider.registered) == 16


def test_playback_failure_remains_an_error_when_cleanup_sets_cancel():
    from concurrent.futures import Future
    from threading import Event
    from app.voice.events import AudioEvents
    from app.voice.runtime import AudioError, PlaybackQueue

    events = AudioEvents()
    queue = PlaybackQueue(events)
    token = Event()
    future = Future()
    queue.job_ids[token] = "broken-output"
    queue.pending = 1
    events.emit("speech_queued", "broken-output")
    events.emit("synthesis_started", "broken-output")
    token.set()
    future.set_exception(AudioError("device", "Saída de áudio indisponível."))
    try:
        queue._finished(future, token)
        status = events.snapshot(after=0)
        assert status["events"][-1]["event"] == "speech_error"
        assert not status["queued"] and not status["generating"]
        assert queue.last_error["code"] == "device"
    finally:
        queue.close()


def test_preview_uses_omnivoice_without_enabling_chat_voice(client, monkeypatch):
    from app import main

    def synthesize(text, *, options, preview):
        assert text == "Bom dia."
        assert preview
        assert (options.route, options.profile_id, options.language) == ("omnivoice", "omnivoice-local", "pt")
        return b"RIFF test"

    monkeypatch.setattr(main.settings, "tts_enabled", False)
    monkeypatch.setattr(main.tts_engine, "audio", synthesize)
    answer = client.post("/api/voice/omnivoice/preview", json={"text": "Bom dia."})
    assert answer.status_code == 200
    assert answer.content == b"RIFF test"


def test_preview_respects_selected_omnivoice_profile(client, monkeypatch):
    from app import main

    current = main.audio_settings.current.model_copy(update={
        "route": "omnivoice", "profile_id": "perfil-privado",
    })
    monkeypatch.setattr(main.audio_settings, "current", current)

    def synthesize(text, *, options, preview):
        assert preview
        assert options.profile_id == "perfil-privado"
        return b"RIFF test"

    monkeypatch.setattr(main.tts_engine, "audio", synthesize)
    assert client.post("/api/voice/omnivoice/preview", json={"text": "Bom dia."}).status_code == 200


def test_remove_selected_omnivoice_profile_preserves_the_sample(client, monkeypatch, tmp_path):
    from app import main
    from app.voice.profiles import ENGINES, Identity, ProfileStore, Reference

    store = ProfileStore(tmp_path / "profiles.json")
    ref = tmp_path / "references" / "sample.wav"
    ref.parent.mkdir()
    ref.write_bytes(b"sample")
    identity = Identity(
        id="remove-selected", name="Teste", provider="omnivoice", model=ENGINES["omnivoice"][0],
        languages=["pt"], neutral=Reference(audio=ref.name, transcript="Teste", authorized=True),
    )
    store.save(identity)
    monkeypatch.setattr(main.tts_engine, "identity_store", store)
    monkeypatch.setattr(main.audio_settings, "path", tmp_path / "settings.json")
    monkeypatch.setattr(main.audio_settings, "current", main.audio_settings.current.model_copy(
        update={"enabled": False, "route": "omnivoice", "profile_id": identity.id},
    ))
    monkeypatch.setattr(main.audio_settings, "apply_flags", lambda value: None)
    removed = client.delete(f"/api/voice/profiles/{identity.id}")
    assert removed.status_code == 200
    assert identity.id not in store.all() and ref.read_bytes() == b"sample"
    assert main.audio_settings.current.profile_id == main.OMNIVOICE_PROFILE_ID
    assert client.delete(f"/api/voice/profiles/{main.OMNIVOICE_PROFILE_ID}").status_code == 400


def test_installer_runs_only_after_explicit_request(client, monkeypatch):
    from threading import Event
    from app import main
    from app.voice import install

    started, release = Event(), Event()
    job = install.VoiceInstallation()

    def installation(component, report):
        assert component == "omnivoice"
        report("Testando download", 8, 10)
        started.set()
        assert release.wait(3)

    monkeypatch.setattr(main, "voice_installation", job)
    monkeypatch.setattr(install, "install_component", installation)
    assert client.post("/api/voice/installation", json={"component": "omnivoice"}).status_code == 400
    assert client.post("/api/voice/installation", json={"component": "external", "authorized": True}).status_code == 422
    assert not started.is_set()
    assert client.post("/api/voice/installation", json={"component": "omnivoice", "authorized": True}).status_code == 202
    try:
        assert started.wait(2)
        assert client.get("/api/voice/installation").json()["received"] == 8
        assert client.post("/api/voice/installation", json={"component": "whisper", "authorized": True}).status_code == 409
    finally:
        release.set()


def test_import_transcribes_the_converted_reference(client, monkeypatch, tmp_path):
    from pathlib import Path
    import wave
    from app import main

    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    monkeypatch.setattr(main.settings, "tts_enabled", False)
    monkeypatch.setattr(main.settings, "stt_enabled", False)
    sample = tmp_path / "original.wav"
    with wave.open(str(sample), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 24000)
    seen = []

    def transcribe(path, *, language, model_id, cancel):
        converted = Path(path)
        assert converted.parent == tmp_path / "voice/references"
        assert converted != sample
        assert language == "auto"
        with wave.open(str(converted), "rb") as wav:
            assert (wav.getnchannels(), wav.getframerate()) == (1, 16000)
        seen.append(converted.name)
        return "A primeira edição está na biblioteca."

    monkeypatch.setattr(main.stt_engine, "transcrever_arquivo", transcribe)
    body = {"path": str(sample), "provider": "omnivoice", "authorized": True, "confirmed": True}
    assert client.post("/api/voice/profiles/prepare-import", json=body).status_code == 200
    assert seen == []
    response = client.post("/api/voice/profiles/import-reference", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert seen == [result["destination"]]
    assert result["transcript"] == "A primeira edição está na biblioteca."
    assert result["transcription_error"] is None


def test_reference_transcription_can_be_retried_after_whisper_failure(client, monkeypatch, tmp_path):
    import wave
    from app import main

    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    monkeypatch.setattr(main.settings, "tts_enabled", False)
    sample = tmp_path / "original.wav"
    with wave.open(str(sample), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 16000)

    def unavailable(*args, **kwargs):
        raise main.AudioError("whisper_unavailable", "Modelo ausente.")

    monkeypatch.setattr(main.stt_engine, "transcrever_arquivo", unavailable)
    body = {"path": str(sample), "provider": "omnivoice", "authorized": True, "confirmed": True}
    imported = client.post("/api/voice/profiles/import-reference", json=body)
    assert imported.status_code == 200
    result = imported.json()
    assert result["transcript"] is None
    assert "Whisper indisponível" in result["transcription_error"]
    entries = client.get("/api/voice/profiles/imported-references").json()["references"]
    name = result["destination"]
    assert [entry["name"] for entry in entries] == [name]

    seen = []

    def transcribe(path, **kwargs):
        seen.append(path)
        return "Transcrição recuperada."

    monkeypatch.setattr(main.stt_engine, "transcrever_arquivo", transcribe)
    endpoint = "/api/voice/profiles/transcribe-reference"
    assert client.post(endpoint, json={"name": name}).status_code == 400
    assert client.post(endpoint, json={"name": "../original.wav", "authorized": True}).status_code == 400
    assert not seen
    response = client.post(endpoint, json={"name": name, "authorized": True})
    assert response.json() == {"transcript": "Transcrição recuperada."}
    assert len(seen) == 1

