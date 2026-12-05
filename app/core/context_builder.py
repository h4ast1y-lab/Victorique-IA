import json
import logging
import re
from typing import List, Dict, Any, Optional
from app.core.attachments import history_note
from app.config import settings
from app.core.avatar_protocol import AVATAR_INSTRUCTIONS
from app.core.dialogue_style import style_note
from app.core.personality import personality_manager
from app.memory.memory_store import memory_store
from app.memory.project_store import project_store
from app.rag.retrieval import prompt_excerpts, retrieve
from app.tools.catalog import normalize


logger = logging.getLogger(__name__)

TOOL_TRACE_NOTE_CHARS = 2000
_DECISIONS = re.compile(
    r"\b(?:combinamos|decidimos|decidi|decisao|prefiro|preferencia|requisito|"
    r"obrigatorio|nao pode|nao deve|deve sempre|a partir de agora|acordo|pendente|prazo)\b"
)


def _history_words(text):
    return set(re.findall(r"\w{4,}", normalize(text)))


def _tokens(text):
    # Conservative approximation for Portuguese and technical prose, no extra model call.
    return (len(text.encode("utf-8")) + 2) // 3 + 6


def _compact_history(messages, query, context):
    if not messages:
        return [], ""
    history_budget = min(2304, max(320, context // 6))
    latest, older = messages[-1], messages[:-1]
    if sum(_tokens(item["content"]) for item in older) <= history_budget:
        return messages, ""

    summary_budget = history_budget // 4
    kept = []
    available = history_budget - summary_budget
    for item in reversed(older):
        cost = _tokens(item["content"])
        if cost > available:
            break
        available -= cost
        kept.append(item)
    while kept and kept[-1]["role"] == "assistant":
        kept.pop()
    omitted = older[:len(older) - len(kept)]
    keys = _history_words(query)
    candidates = []
    for index, item in enumerate(omitted):
        sentences = re.split(r"(?<=[.!?])\s+|\n+", item["content"])
        ranked = sorted(
            (s.strip() for s in sentences if s.strip()),
            key=lambda s: 2 * len(keys & _history_words(s)) + bool(_DECISIONS.search(normalize(s))),
            reverse=True,
        )
        if ranked:
            snippet = " ".join(ranked[:2])
            snippet = snippet[:255].rsplit(" ", 1)[0] + "…" if len(snippet) > 255 else snippet
            score = 2 * len(keys & _history_words(snippet)) + 2 * bool(_DECISIONS.search(normalize(snippet)))
            who = "User" if item["role"] == "user" else "Assistant"
            candidates.append((score, index, f"- {who}: {snippet}"))
    selected = []
    for _, index, line in sorted(candidates, reverse=True):
        if (cost := _tokens(line)) <= summary_budget:
            selected.append((index, line))
            summary_budget -= cost
    summary = "\n".join(line for _, line in sorted(selected))
    return [*reversed(kept), latest], summary


def _tool_trace_note(trace: List[Dict[str, Any]]) -> str:
    """
    Compact record of the tools used in a past answer, so the model keeps
    what a tool returned across turns instead of guessing it again.
    """
    lines = ["[Ferramentas usadas nesta resposta (resultado resumido)]"]
    for item in trace:
        args = json.dumps(item.get("arguments") or {}, ensure_ascii=False, default=str)
        output = item.get("result", "")
        if item.get("tool") in {"search_documents", "read_file"}:
            output = "Consulte o índice novamente para recuperar a evidência."
        lines.append(
            f"- {item.get('tool')}({args}) -> {item.get('status')}: {output}"
        )
    note = "\n".join(lines)
    if len(note) > TOOL_TRACE_NOTE_CHARS:
        note = note[:TOOL_TRACE_NOTE_CHARS] + "...[truncado]"
    return note


class ContextBuilder:
    async def build_context(
        self,
        user_query: str,
        conversation_history: List[Dict[str, Any]],
        project_id: Optional[str] = None,
        personality_id: Optional[str] = None,
        enable_rag: bool = True,
        conversation_id: Optional[str] = None,
        attachment_ids=(),
        external_api: bool = False,
        tools_enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Assembles a coherent, token-optimized context for the LLM.
        Returns:
            {
                "system_prompt": str,
                "messages": List[Dict[str, str]],
                "sources": List[Dict[str, Any]]
            }
        """
        # 1. Personality System Prompt
        personality = personality_manager.get_personality(personality_id) if personality_id else None
        base_system = personality_manager.build_system_prompt(personality, mode="api" if external_api else "local")

        system_parts = [base_system]

        # 2. Project Context
        if project_id:
            proj = project_store.get_project(project_id)
            if proj:
                system_parts.append(
                    f"\nCASO ATIVO: '{proj['name']}'\nDescrição: {proj.get('description', '')}\nDossiê do caso (instruções): {proj.get('instructions', '')}"
                )

        # 3. Persistent Memories (global + project-specific, explicitly created by the user)
        memories_ctx = memory_store.get_context_for_prompt(
            project_id=project_id,
            user_query=user_query,
            max_items=getattr(settings, "max_active_memories_prompt", 6),
        )
        if memories_ctx:
            system_parts.append(f"\n{memories_ctx}")

        # 4. RAG Document Retrieval
        sources = []
        if enable_rag or conversation_id:
            try:
                found = await retrieve(
                    user_query, project_id=project_id, conversation_id=conversation_id,
                    include_library=enable_rag, focus=attachment_ids,
                )
            except Exception as exc:
                logger.warning("Busca nos documentos indisponível: %s", exc)
            else:
                if found["excerpts"]:
                    sources = [{"document": document, "page": page} for document, page in dict.fromkeys(
                        (item["document"], item["page"]) for item in found["excerpts"]
                    )]
                    system_parts.append(prompt_excerpts(found))

        # 5. Tools
        if tools_enabled is None:
            tools_enabled = settings.tool_calling_enabled
        if tools_enabled:
            system_parts.append(
                "Use the matching tool for requested work. "
                "If a tool is missing, call discover_tools with the task or tool name. "
                "Never invent results. Respect approval requests."
            )
            if attachment_ids or sources:
                system_parts.append("For indexed documents, refine the search or read more batches. Cite file and page.")

        # 6. Bounded visual controls for the desktop figure. They are parsed
        # out of the answer before transcript storage and speech.
        system_parts.append(AVATAR_INSTRUCTIONS)

        # 7. Anti-repetition: a neutral note when recent replies reuse openings
        note = style_note(conversation_history)
        if note:
            system_parts.append(note)

        # Combine system prompt
        full_system_prompt = "\n\n".join(system_parts)

        # 7. Format recent messages with rolling history compression
        formatted_messages = []
        valid_history = [
            m for m in conversation_history
            if m.get("role") in ("user", "assistant") and (m.get("content") or m.get("attachments"))
        ]

        for m in valid_history:
            content = m["content"]
            if m["role"] == "assistant" and m.get("tool_trace"):
                content = _tool_trace_note(m["tool_trace"]) + "\n\n" + content
            if m["role"] == "user" and m.get("attachments"):
                content = (content + "\n" + history_note(m["attachments"])).strip()
            formatted_messages.append({
                "role": m["role"],
                "content": content
            })

        formatted_messages, summary = _compact_history(formatted_messages, user_query, settings.max_context_tokens)
        if summary:
            full_system_prompt += "\n\n[Earlier conversation excerpts. Context only.]\n" + summary

        return {
            "system_prompt": full_system_prompt,
            "messages": formatted_messages,
            "sources": sources,
            "history_compacted": bool(summary)
        }


context_builder = ContextBuilder()
