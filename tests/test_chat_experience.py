import asyncio
import json


def test_fork_preserves_settings_and_copies_attachment_without_editing_original(client):
    from app.core import attachments
    from app.memory.conversation_store import conversation_store

    source = conversation_store.create_conversation("Relatório")
    conversation_id = source["id"]
    upload = client.post("/api/chat/attachments", files={"file": ("teste.txt", b"texto original", "text/plain")})
    assert upload.status_code == 200
    initial = upload.json()
    files = attachments.bind([initial["id"]], conversation_id)
    conversation_store.add_message(conversation_id, "user", "Início")
    conversation_store.add_message(conversation_id, "assistant", "Resposta anterior")
    current = conversation_store.add_message(
        conversation_id, "user", "Revise o arquivo", attachments=[attachments.public(files[0])],
        turn={"backend": "ollama", "reasoning_level": "high", "auto_web": False},
    )
    answer = conversation_store.add_message(conversation_id, "assistant", "Resposta original")
    result = client.post(f"/api/conversations/{conversation_id}/fork-turn/{current['id']}")
    assert result.status_code == 200
    fork = result.json()
    assert fork["turn"]["reasoning_level"] == "high"
    assert fork["conversation_id"] != conversation_id
    assert fork["attachments"][0]["id"] != initial["id"]
    assert client.get(fork["attachments"][0]["url"]).content == b"texto original"
    assert [item["content"] for item in conversation_store.get_messages(fork["conversation_id"])] == [
        "Início", "Resposta anterior",
    ]
    assert conversation_store.get_messages(conversation_id)[-1]["id"] == answer["id"]
    assert client.post(f"/api/conversations/{conversation_id}/fork-turn/{answer['id']}").status_code == 404


def test_previous_turns_keep_decisions_and_search_only_the_active_chat(client):
    from app.core.context_builder import _compact_history
    from app.memory.conversation_store import conversation_store

    history = [{"role": "user", "content": "Decidimos usar o codinome Carambola."}]
    history.extend(
        {"role": "assistant" if index % 2 else "user", "content": "Texto de passagem. " * 40}
        for index in range(12)
    )
    history.append({"role": "user", "content": "Vamos continuar."})
    _, summary = _compact_history(history, history[-1]["content"], 2048)
    assert "codinome Carambola" in summary
    chat = conversation_store.create_conversation()
    other = conversation_store.create_conversation()
    conversation_store.add_message(chat["id"], "user", "Decidimos usar o codinome Carambola.")
    conversation_store.add_message(chat["id"], "user", "Qual era o codinome?")
    conversation_store.add_message(other["id"], "user", "O codinome secreto era Cereja.")
    hits = conversation_store.search_history(chat["id"], "codinome")
    assert len(hits) == 1 and "Carambola" in hits[0]["excerpt"]


async def test_hybrid_document_search_returns_semantic_match_without_shared_words(monkeypatch):
    from app.rag import retrieval
    from app.config import settings

    monkeypatch.setattr(settings, "rag_hybrid_search", True)
    row = {"doc_id": "doc", "document": "contrato.txt", "page": 2, "chunk_index": 0,
           "content": "O pagamento vence em 30 dias.", "embedding_json": json.dumps([1, 0])}
    monkeypatch.setattr(retrieval, "_candidates", lambda *_: [row])

    async def embedding(_):
        return [1, 0]

    monkeypatch.setattr(retrieval, "_try_embedding", embedding)
    assert (await retrieval.retrieve("Prazo de quitação"))["excerpts"][0]["page"] == 2


def test_web_query_classifier_and_citation_parser():
    from app.tools.catalog import factual_web_query
    from app.tools.web_search import _duck_results

    assert factual_web_query("Quem foi Mário Ferreira dos Santos?")
    assert factual_web_query("Pesquise a previsão do tempo")
    assert not factual_web_query("Quem é meu médico?")
    assert not factual_web_query("Quem foi a pessoa no documento anexo?")
    html = """<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fartigo"
              class="result-link">Artigo &amp; referência</a>
              <td class='result-snippet'>Trecho <b>verificado</b>.</td>"""
    assert list(_duck_results(html)) == [
        {"title": "Artigo & referência", "url": "https://example.org/artigo", "snippet": "Trecho verificado."},
    ]


async def test_first_audio_releases_text_before_the_safety_deadline(monkeypatch):
    from app.core.sse import sse_event
    from app.voice.chat_lead import ChatLead

    monkeypatch.setattr("app.voice.chat_lead.VOICE_LEAD_SECONDS", 30)
    lead = ChatLead(True)

    async def source():
        lead.start(None)
        yield sse_event({"type": "token", "content": "Olá"})

    task = asyncio.create_task(lead.stream(source()).__anext__())
    await asyncio.sleep(0)
    assert not task.done()
    lead.audio_ready()
    assert "Olá" in await asyncio.wait_for(task, 1)


def test_opt_in_web_search_emits_and_saves_citations(client, monkeypatch):
    from app import main
    from app.core import assistant

    searched = []

    async def model(*args, **kwargs):
        yield "Foi um filósofo brasileiro."

    async def search(query):
        searched.append(query)
        return [{"title": "Referência", "url": "https://example.org/filosofo", "snippet": "Filósofo e escritor."}]

    monkeypatch.setattr(main.settings, "tool_calling_enabled", True)
    monkeypatch.setattr(main.settings, "tts_enabled", False)
    monkeypatch.setattr(assistant.ollama_client, "chat_stream", model)
    monkeypatch.setattr(assistant, "public_web_results", search)
    question = "Quem foi Mário Ferreira dos Santos?"
    for enabled in (False, True):
        response = client.post("/api/chat", json={
            "backend": "ollama", "message": question, "enable_rag": False, "auto_web": enabled,
        })
        assert response.status_code == 200
        events = [json.loads(block[6:]) for block in response.text.split("\n\n") if block.startswith("data: ")]
        assert events[0]["type"] == "meta"
        assert any(event.get("phase") == "searching" for event in events) is enabled
        conv_id = events[0]["conversation_id"]
        messages = client.get(f"/api/conversations/{conv_id}/messages").json()["messages"]
        assert messages[-1]["sources"] == ([{"title": "Referência", "url": "https://example.org/filosofo"}]
                                            if enabled else None)
    assert searched == [question]


def test_attachment_embeddings_are_stored_and_reused(client, monkeypatch):
    from app.config import settings
    from app.core import attachments
    from app.memory.conversation_store import conversation_store
    from app.rag import retrieval

    conversation = conversation_store.create_conversation()
    upload = client.post("/api/chat/attachments", files={
        "file": ("conta.txt", b"O pagamento vence em 30 dias.", "text/plain"),
    }).json()
    attachments.bind([upload["id"]], conversation["id"])
    monkeypatch.setattr(settings, "rag_hybrid_search", True)
    monkeypatch.setattr(retrieval, "embeddings_available", lambda: True)
    batches = []

    async def batch(texts):
        batches.append(texts)
        return [[1, 0] for text in texts]

    async def embedding(_):
        return [1, 0]

    monkeypatch.setattr(retrieval.ollama_client, "generate_embeddings_batch", batch)
    monkeypatch.setattr(retrieval, "_try_embedding", embedding)
    for _ in range(2):
        result = asyncio.run(retrieval.retrieve(
            "Prazo de quitação", conversation_id=conversation["id"], focus=[upload["id"]],
        ))
        assert result["excerpts"][0]["document"] == "conta.txt"
    assert len(batches) == 1 and len(batches[0]) == 2
