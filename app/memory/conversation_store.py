import uuid
import json
import shutil
import re
from app.tools.catalog import normalize
from datetime import datetime
from typing import List, Dict, Optional, Any
from app.memory.database import get_connection

class ConversationStore:
    def create_conversation(
        self,
        title: str = "Nova Conversa",
        project_id: Optional[str] = None,
        personality_id: Optional[str] = None
    ) -> Dict[str, Any]:
        conv_id = str(uuid.uuid4())
        now = datetime.now().isoformat()
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO conversations (id, title, project_id, personality_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (conv_id, title, project_id, personality_id, now, now)
            )
        return self.get_conversation(conv_id)

    def get_conversation(self, conv_id: str) -> Optional[Dict[str, Any]]:
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            if row:
                return dict(row)
        return None

    def list_conversations(self, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with get_connection() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT * FROM conversations WHERE project_id = ? ORDER BY updated_at DESC",
                    (project_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM conversations ORDER BY updated_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def update_title(self, conv_id: str, new_title: str) -> bool:
        # Same clock and format as create/add_message (local ISO), or the
        # "ORDER BY updated_at" of the sidebar mixes UTC "YYYY-MM-DD HH:MM:SS"
        # with local "YYYY-MM-DDTHH:MM:SS" and sorts renamed chats wrongly.
        with get_connection() as conn:
            cur = conn.execute(
                "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                (new_title, datetime.now().isoformat(), conv_id)
            )
            return cur.rowcount > 0

    def delete_conversation(self, conv_id: str) -> bool:
        with get_connection() as conn:
            cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
            return cur.rowcount > 0

    def get_claude_session(self, conversation_id: str) -> Optional[str]:
        """Claude Code session id this conversation resumes (claude-code mode)."""
        with get_connection() as conn:
            row = conn.execute(
                "SELECT claude_session_id FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            return row["claude_session_id"] if row else None

    def set_claude_session(self, conversation_id: str, session_id: Optional[str]) -> None:
        with get_connection() as conn:
            conn.execute(
                "UPDATE conversations SET claude_session_id = ? WHERE id = ?",
                (session_id, conversation_id),
            )

    def get_codex_thread(self, conversation_id: str) -> Optional[str]:
        """Codex thread this conversation resumes (codex mode)."""
        with get_connection() as conn:
            row = conn.execute(
                "SELECT codex_thread_id FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            return row["codex_thread_id"] if row else None

    def set_codex_thread(self, conversation_id: str, thread_id: Optional[str]) -> None:
        with get_connection() as conn:
            conn.execute(
                "UPDATE conversations SET codex_thread_id = ? WHERE id = ?",
                (thread_id, conversation_id),
            )

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        sources: Optional[List[Dict[str, Any]]] = None,
        tool_trace: Optional[List[Dict[str, Any]]] = None,
        reasoning: Optional[str] = None,
        reasoning_seconds: Optional[float] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        turn: Optional[dict] = None,
    ) -> Dict[str, Any]:
        msg_id = str(uuid.uuid4())
        now = datetime.now().isoformat()
        sources_json = json.dumps(sources, ensure_ascii=False) if sources else None
        tool_trace_json = (
            json.dumps(tool_trace, ensure_ascii=False, default=str) if tool_trace else None
        )
        reasoning = reasoning or None
        if reasoning is None:
            reasoning_seconds = None
        attachments = [
            {k: a.get(k) for k in ("id", "name", "kind", "mime", "size", "url")}
            for a in attachments or []
        ] or None
        attachments_json = json.dumps(attachments, ensure_ascii=False) if attachments else None

        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO messages
                    (id, conversation_id, role, content, sources_json, tool_trace_json,
                     reasoning, reasoning_seconds, attachments_json, turn_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msg_id, conversation_id, role, content, sources_json, tool_trace_json,
                 reasoning, reasoning_seconds, attachments_json, json.dumps(turn) if turn else None, now)
            )
            # Update parent conversation timestamp
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (now, conversation_id)
            )

        return {
            "id": msg_id,
            "conversation_id": conversation_id,
            "role": role,
            "content": content,
            "sources": sources,
            "tool_trace": tool_trace,
            "reasoning": reasoning,
            "reasoning_seconds": reasoning_seconds,
            "attachments": attachments,
            "created_at": now
        }

    def get_messages(self, conversation_id: str, limit: Optional[int] = 100) -> List[Dict[str, Any]]:
        """Most recent ``limit`` messages in chronological order (None = all)."""
        if limit is None or limit <= 0:
            limit = -1  # SQLite: no limit
        with get_connection() as conn:
            # Take the most recent N messages, then present them chronologically.
            rows = conn.execute(
                """
                SELECT id, conversation_id, role, content, sources_json,
                       tool_trace_json, reasoning, reasoning_seconds, attachments_json,
                       turn_json, created_at
                FROM messages
                WHERE conversation_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (conversation_id, limit)
            ).fetchall()
            rows = list(reversed(rows))

            messages = []
            for r in rows:
                item = dict(r)
                if item.get("sources_json"):
                    try:
                        item["sources"] = json.loads(item["sources_json"])
                    except json.JSONDecodeError:
                        item["sources"] = None
                else:
                    item["sources"] = None
                del item["sources_json"]
                raw_trace = item.pop("tool_trace_json", None)
                try:
                    item["tool_trace"] = json.loads(raw_trace) if raw_trace else None
                except json.JSONDecodeError:
                    item["tool_trace"] = None
                raw_attachments = item.pop("attachments_json", None)
                try:
                    item["attachments"] = json.loads(raw_attachments) if raw_attachments else None
                except json.JSONDecodeError:
                    item["attachments"] = None
                raw_turn = item.pop("turn_json", None)
                item["turn"] = json.loads(raw_turn) if raw_turn else None
                messages.append(item)
            return messages

    def fork_turn(self, conversation_id: str, message_id: str) -> dict:
        """Copy the history before a user turn and its attachments into a new chat."""
        from app.core import attachments
        target = str(uuid.uuid4())
        now = datetime.now().isoformat()
        copied = {}
        created_files = []
        try:
            with get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conversation = conn.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
                rows = conn.execute(
                    "SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at, rowid",
                    (conversation_id,),
                ).fetchall()
                cutoff = next((i for i, row in enumerate(rows) if row["id"] == message_id and row["role"] == "user"), None)
                if conversation is None or cutoff is None:
                    raise ValueError("Mensagem de usuário não encontrada nesta conversa.")
                title = f"{conversation['title'][:105]} (variação)"
                conn.execute(
                    """INSERT INTO conversations (id, title, project_id, personality_id, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (target, title, conversation["project_id"], conversation["personality_id"], now, now),
                )
                for i, row in enumerate(rows[:cutoff + 1]):
                    public_files = []
                    for info in json.loads(row["attachments_json"] or "[]"):
                        original_id = info["id"]
                        if original_id not in copied:
                            original = conn.execute(
                                "SELECT * FROM chat_attachments WHERE id=? AND conversation_id=?",
                                (original_id, conversation_id),
                            ).fetchone()
                            if original is None:
                                raise ValueError("Um anexo da mensagem já não está disponível.")
                            new = dict(original, id=uuid.uuid4().hex, conversation_id=target)
                            path = attachments.path_of(new)
                            if path.parent != attachments.ATTACH_DIR / new["id"]:
                                raise ValueError("Caminho do anexo inválido.")
                            path.parent.mkdir(parents=True)
                            created_files.append(path)
                            shutil.copy2(attachments.path_of(dict(original)), path)
                            conn.execute(
                                """INSERT INTO chat_attachments (id, conversation_id, name, stored_name, kind, mime, size, created_at)
                                   VALUES (:id, :conversation_id, :name, :stored_name, :kind, :mime, :size, :created_at)""",
                                new,
                            )
                            conn.execute(
                                """INSERT INTO chat_document_chunks (attachment_id, chunk_index, page_number, content, embedding_json)
                                   SELECT ?, chunk_index, page_number, content, embedding_json FROM chat_document_chunks
                                   WHERE attachment_id=?""",
                                (new["id"], original_id),
                            )
                            copied[original_id] = attachments.public(new)
                        public_files.append(copied[original_id])
                    if i == cutoff:
                        turn = json.loads(row["turn_json"] or "{}")
                        return {"conversation_id": target, "message": row["content"], "attachments": public_files,
                                "project_id": conversation["project_id"], "personality_id": conversation["personality_id"],
                                "turn": turn}
                    fields = dict(row, id=str(uuid.uuid4()), conversation_id=target,
                                  attachments_json=json.dumps(public_files) if public_files else None)
                    conn.execute(
                        """INSERT INTO messages (id, conversation_id, role, content, sources_json, tool_trace_json,
                                                 reasoning, reasoning_seconds, attachments_json, turn_json, created_at)
                           VALUES (:id, :conversation_id, :role, :content, :sources_json, :tool_trace_json,
                                   :reasoning, :reasoning_seconds, :attachments_json, :turn_json, :created_at)""",
                        fields,
                    )
        except Exception:
            for path in created_files:
                try:
                    path.unlink(missing_ok=True)
                    path.parent.rmdir()
                except OSError:
                    pass
            raise

    def search_history(self, conversation_id: str, query: str) -> list[dict]:
        """Return short, relevant excerpts from this conversation only."""
        words = set(re.findall(r"\w{3,}", normalize(query[:400]))) - {
            "que", "qual", "quais", "como", "uma", "dos", "das", "para", "sobre",
        }
        if not conversation_id or not words:
            return []
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT id, role, content FROM messages WHERE conversation_id=? ORDER BY created_at DESC, rowid DESC",
                (conversation_id,),
            ).fetchall()
        hits = []
        for index, row in enumerate(rows[1:]):
            sentences = re.split(r"(?<=[.!?])\s+|\n+", row["content"])
            best_score, best = max(
                ((len(words & set(re.findall(r"\w{3,}", normalize(line)))), line)
                 for line in sentences),
                default=(0, ""),
            )
            if best_score:
                hits.append((-best_score, index, {"role": row["role"], "excerpt": best.strip()[:360]}))
        return [item for _, _, item in sorted(hits)[:4]]

    def search_conversations(
        self, query: str, project_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        # % and _ typed by the user are literal text, not wildcards.
        escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        q = f"%{escaped}%"
        with get_connection() as conn:
            if project_id:
                rows = conn.execute(
                    """
                    SELECT DISTINCT c.id, c.title, c.updated_at
                    FROM conversations c
                    LEFT JOIN messages m ON c.id = m.conversation_id
                    WHERE (c.title LIKE ? ESCAPE '!' OR m.content LIKE ? ESCAPE '!') AND c.project_id = ?
                    ORDER BY c.updated_at DESC
                    """,
                    (q, q, project_id)
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT DISTINCT c.id, c.title, c.updated_at
                    FROM conversations c
                    LEFT JOIN messages m ON c.id = m.conversation_id
                    WHERE (c.title LIKE ? ESCAPE '!' OR m.content LIKE ? ESCAPE '!') AND c.project_id IS NULL
                    ORDER BY c.updated_at DESC
                    """,
                    (q, q)
                ).fetchall()
            return [dict(r) for r in rows]

    def export_conversation(self, conversation_id: str, export_format: str = "json") -> str:
        conv = self.get_conversation(conversation_id)
        if not conv:
            raise ValueError("Conversation not found")
        messages = self.get_messages(conversation_id, limit=None)  # the whole chat

        if export_format == "json":
            return json.dumps({"conversation": conv, "messages": messages}, indent=2, ensure_ascii=False)
        elif export_format == "md":
            lines = [f"# {conv['title']}\n*Criada em: {conv['created_at']}*\n\n---\n"]
            for m in messages:
                author = "👤 Usuário" if m["role"] == "user" else "🤖 Assistente"
                lines.append(f"### {author}\n{m['content']}\n")
                if m.get("attachments"):
                    names = ", ".join(a.get("name", "?") for a in m["attachments"])
                    lines.append(f"*Anexos: {names}*\n")
                if m.get("sources"):
                    lines.append("\n**Fontes consultadas:**")
                    for s in m["sources"]:
                        if s.get("url"):
                            lines.append(f"- {s.get('title') or 'Fonte na web'} — {s['url']}")
                        else:
                            lines.append(f"- *{s.get('document', 'Documento')}* (pág. {s.get('page', '?')})")
                    lines.append("\n")
            return "\n".join(lines)
        else:
            # Plain text
            lines = [f"{conv['title']}\nData: {conv['created_at']}\n{'='*40}\n"]
            for m in messages:
                author = "Usuário" if m["role"] == "user" else "Assistente"
                lines.append(f"[{author}]: {m['content']}\n")
                if m.get("attachments"):
                    lines.append("  (anexos: " + ", ".join(a.get("name", "?") for a in m["attachments"]) + ")\n")
            return "\n".join(lines)

conversation_store = ConversationStore()
