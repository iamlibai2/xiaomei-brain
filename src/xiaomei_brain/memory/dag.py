"""DAG Summary Graph: hierarchical conversation summaries.

Implements the persistent side of hierarchical conversation summaries:
- Complete Turns become leaf summaries
- Leaf summaries accumulate into higher-level summaries
- Source message IDs remain traceable and expandable

Token pressure and Turn selection deliberately live in agent.context_compactor.
All summaries are stored in the SQLite summaries table (shared brain.db).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xiaomei_brain.base.sqlite_store import SQLiteStore
from xiaomei_brain.llm.usage import usage_context
from xiaomei_brain.prompts import DAG_SUMMARIZE_PROMPT, DAG_PROMOTE_PROMPT

logger = logging.getLogger(__name__)


@dataclass
class DAGNode:
    """A node in the DAG summary graph."""

    id: int
    session_id: str
    user_id: str = "global"
    parent_id: int | None = None
    depth: int = 0              # 0=leaf, 1=mid, 2+=higher
    content: str = ""
    token_count: int = 0
    message_ids: list[int] = field(default_factory=list)  # source message IDs (leaf)
    child_ids: list[int] = field(default_factory=list)    # child summary IDs (non-leaf)
    time_start: float = 0.0
    time_end: float = 0.0
    created_at: float = 0.0


class DAGSummaryGraph(SQLiteStore):
    """DAG-based hierarchical summary system.

    Persistence lifecycle:
    1. ContextCompactor selects a prefix of completed Turns
    2. DAG stores that prefix as a leaf summary
    3. Enough sibling summaries are promoted to a higher-level summary
    4. Context assembly uses higher summaries plus fresh original Turns
    """

    PROMOTE_THRESHOLD = 4       # number of same-depth nodes before promoting

    @classmethod
    def for_agent(cls, agent_id: str, llm_client=None) -> "DAGSummaryGraph":
        """为指定 agent 创建 DAG 实例（标准路径）。"""
        from pathlib import Path
        path = Path.home() / ".xiaomei-brain" / agent_id / "memory" / "brain.db"
        return cls(str(path), llm_client=llm_client)

    def __init__(self, db_path: str | Path, llm_client=None) -> None:
        super().__init__(db_path)
        self.llm = llm_client
        self._init_tables()

    def _init_tables(self) -> None:
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL DEFAULT 'global',
                parent_id INTEGER DEFAULT NULL,
                depth INTEGER NOT NULL DEFAULT 0,
                content TEXT NOT NULL,
                token_count INTEGER DEFAULT 0,
                message_ids TEXT DEFAULT '[]',
                child_ids TEXT DEFAULT '[]',
                time_start REAL DEFAULT 0,
                time_end REAL DEFAULT 0,
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_summaries_session
                ON summaries(session_id, depth);
            CREATE INDEX IF NOT EXISTS idx_summaries_parent
                ON summaries(parent_id);

            CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts
                USING fts5(content, content='summaries', content_rowid='id');

            CREATE TRIGGER IF NOT EXISTS summaries_ai AFTER INSERT ON summaries
            BEGIN
                INSERT INTO summaries_fts(rowid, content)
                VALUES (new.id, new.content);
            END;

            CREATE TRIGGER IF NOT EXISTS summaries_ad AFTER DELETE ON summaries
            BEGIN
                INSERT INTO summaries_fts(summaries_fts, rowid, content)
                VALUES ('delete', old.id, old.content);
            END;
        """)
        conn.commit()

        self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        current = self._get_schema_version("dag")

        if current < 1:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(summaries)")}
            if "user_id" not in cols:
                logger.info("[DAG] 迁移 v0→v1: summaries 表添加 user_id 列")
                conn.execute("ALTER TABLE summaries ADD COLUMN user_id TEXT NOT NULL DEFAULT 'global'")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_summaries_user ON summaries(user_id, created_at)")
            self._set_schema_version("dag", 1)
            conn.commit()
            logger.info("[DAG] 迁移完成: v0 → v1")

    def compact(
        self,
        session_id: str,
        message_ids: list[int],
        messages_content: list[dict[str, Any]],
        user_id: str = "global",
    ) -> DAGNode | None:
        """Compress specified messages into a leaf summary.

        Args:
            session_id: Session identifier.
            message_ids: IDs of messages to compress.
            messages_content: List of message dicts with 'role' and 'content'.
            user_id: User identifier (for cross-session query).

        Returns:
            The created DAGNode, or None if LLM not available.
        """
        if not messages_content:
            return None

        # Format messages for LLM summarization
        formatted = self._format_messages_for_summary(messages_content)

        # Generate summary
        if self.llm:
            summary_text = self._llm_summarize(formatted)
        else:
            # Fallback: simple truncation
            summary_text = self._simple_summarize(formatted)

        if not summary_text:
            return None

        # Calculate time range
        times = [m.get("created_at", time.time()) for m in messages_content]
        time_start = min(times) if times else time.time()
        time_end = max(times) if times else time.time()

        # Estimate tokens
        from ..base.message_utils import estimate_tokens
        token_count = estimate_tokens(summary_text)

        # Store in database
        conn = self._get_conn()
        cur = conn.execute(
            """INSERT INTO summaries
               (session_id, user_id, parent_id, depth, content, token_count,
                message_ids, child_ids, time_start, time_end, created_at)
               VALUES (?, ?, NULL, 0, ?, ?, ?, '[]', ?, ?, ?)""",
            (
                session_id,
                user_id,
                summary_text,
                token_count,
                json.dumps(message_ids),
                time_start,
                time_end,
                time.time(),
            ),
        )
        conn.commit()

        node = DAGNode(
            id=cur.lastrowid,
            session_id=session_id,
            user_id=user_id,
            depth=0,
            content=summary_text,
            token_count=token_count,
            message_ids=message_ids,
            time_start=time_start,
            time_end=time_end,
            created_at=time.time(),
        )

        logger.info(
            "Created leaf summary #%d: %d messages → %d tokens",
            node.id, len(message_ids), token_count,
        )

        # Check if we should promote
        self._check_promote(session_id, user_id)

        return node

    def promote(self, session_id: str, user_id: str = "global") -> DAGNode | None:
        """Promote leaf/mid-level summaries to a higher level."""
        conn = self._get_conn()

        # Find orphan nodes (no parent) at the lowest depth with enough siblings
        for depth in range(10):  # max depth check
            rows = conn.execute(
                """SELECT * FROM summaries
                   WHERE session_id = ? AND parent_id IS NULL AND depth = ?
                   ORDER BY created_at ASC""",
                (session_id, depth),
            ).fetchall()

            if len(rows) < self.PROMOTE_THRESHOLD:
                break  # not enough to promote at this depth

            # Take the oldest batch
            batch = rows[:self.PROMOTE_THRESHOLD]
            child_ids = [r["id"] for r in batch]
            contents = [
                "<summary time_start=\"{}\" time_end=\"{}\">\n{}\n</summary>".format(
                    datetime.fromtimestamp(float(r["time_start"])).strftime("%Y-%m-%d %H:%M:%S"),
                    datetime.fromtimestamp(float(r["time_end"])).strftime("%Y-%m-%d %H:%M:%S"),
                    r["content"],
                )
                for r in batch
            ]

            # Summarize the batch
            if self.llm:
                combined = "\n\n---\n\n".join(contents)
                summary_text = self._llm_summarize(combined, DAG_PROMOTE_PROMPT)
            else:
                summary_text = self._simple_summarize("\n".join(contents))

            if not summary_text:
                continue

            from ..base.message_utils import estimate_tokens
            token_count = estimate_tokens(summary_text)

            time_start = min(r["time_start"] for r in batch)
            time_end = max(r["time_end"] for r in batch)

            # Create parent node
            new_depth = depth + 1
            cur = conn.execute(
                """INSERT INTO summaries
                   (session_id, user_id, parent_id, depth, content, token_count,
                    message_ids, child_ids, time_start, time_end, created_at)
                   VALUES (?, ?, NULL, ?, ?, ?, '[]', ?, ?, ?, ?)""",
                (
                    session_id,
                    user_id,
                    new_depth,
                    summary_text,
                    token_count,
                    json.dumps(child_ids),
                    time_start,
                    time_end,
                    time.time(),
                ),
            )
            parent_id = cur.lastrowid

            # Update children's parent_id
            for cid in child_ids:
                conn.execute(
                    "UPDATE summaries SET parent_id = ? WHERE id = ?",
                    (parent_id, cid),
                )

            conn.commit()

            logger.info(
                "Promoted %d depth-%d summaries → depth-%d summary #%d",
                len(batch), depth, new_depth, parent_id,
            )

            return self._row_to_node(conn.execute(
                "SELECT * FROM summaries WHERE id = ?", (parent_id,)
            ).fetchone())

        return None

    def get_higher_summaries(
        self, session_id: str = "", user_id: str = "global", max_tokens: int = 2000,
    ) -> list[DAGNode]:
        """Get the highest-level summaries for context assembly.

        Collects all orphan summaries across all depths for the given user,
        optionally filtered by session_id. Ranks them by importance
        (depth weight + recency + content richness), then fills the
        token budget with the highest-scoring ones.

        Args:
            session_id: Optional session filter. If empty, queries across all sessions.
            user_id: User identifier for cross-session query.
            max_tokens: Token budget for summaries.
        """
        import math
        conn = self._get_conn()

        # Collect orphan summaries — filtered by user_id + global.
        if session_id:
            rows = conn.execute(
                """SELECT * FROM summaries
                   WHERE session_id = ? AND parent_id IS NULL
                     AND (user_id = ? OR user_id = 'global')
                   ORDER BY depth DESC""",
                (session_id, user_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM summaries
                   WHERE parent_id IS NULL
                     AND (user_id = ? OR user_id = 'global')
                   ORDER BY depth DESC""",
                (user_id,),
            ).fetchall()

        if not rows:
            return []

        now = time.time()
        candidates: list[tuple[float, DAGNode]] = []

        for r in rows:
            node = self._row_to_node(r)
            # Composite score: depth weight + recency + content richness
            hours_ago = max(0, (now - node.created_at) / 3600)
            recency = 1.0 / (1.0 + hours_ago)           # 0..1, newer = higher
            content_score = math.log(node.token_count + 1) / 10  # richer = higher
            depth_weight = node.depth * 0.3              # higher depth = broader context
            score = depth_weight + recency + content_score
            candidates.append((score, node))

        # Sort by score descending
        candidates.sort(key=lambda x: x[0], reverse=True)

        result: list[DAGNode] = []
        used_tokens = 0

        for _score, node in candidates:
            if used_tokens + node.token_count <= max_tokens:
                result.append(node)
                used_tokens += node.token_count

        return result

    def expand(self, summary_id: int) -> list[dict[str, Any]]:
        """Expand a summary node to get child content.

        For leaf nodes: returns original messages.
        For non-leaf: returns child summaries.
        """
        conn = self._get_conn()
        node = self._row_to_node(conn.execute(
            "SELECT * FROM summaries WHERE id = ?", (summary_id,)
        ).fetchone())

        if node is None:
            return []

        if node.depth == 0:
            # Leaf: return original messages
            message_ids = node.message_ids
            if not message_ids:
                return [{"role": "system", "content": node.content}]

            placeholders = ",".join("?" * len(message_ids))
            rows = conn.execute(
                f"SELECT * FROM messages WHERE id IN ({placeholders})",
                message_ids,
            ).fetchall()
            return [dict(r) for r in rows]
        else:
            # Non-leaf: return child summaries
            child_ids = node.child_ids
            if not child_ids:
                return [{"summary_id": node.id, "content": node.content}]

            placeholders = ",".join("?" * len(child_ids))
            rows = conn.execute(
                f"SELECT * FROM summaries WHERE id IN ({placeholders})",
                child_ids,
            ).fetchall()
            return [dict(r) for r in rows]

    def search(
        self, keyword: str, limit: int = 10, session_id: str | None = None,
    ) -> list[DAGNode]:
        """Search summaries by keyword (LIKE for CJK).

        Args:
            keyword: 搜索关键词
            limit: 返回数量上限
            session_id: 可选，按 session 过滤（为空则搜所有 session）
        """
        import re
        conn = self._get_conn()
        has_cjk = any("\u4e00" <= c <= "\u9fff" for c in keyword)

        # Validate session_id to prevent SQL injection in FTS5 query path
        safe_sid = None
        if session_id:
            if re.fullmatch(r"[\w\-\s]+", session_id):
                safe_sid = session_id
            else:
                logger.warning("[DAG] Invalid session_id '%s', ignoring filter", session_id)

        # Split keyword into terms and search each (OR logic) to avoid
        # requiring consecutive substring match when multiple terms are given.
        terms = keyword.split()
        if len(terms) == 1:
            terms_like = [f"%{keyword}%"]
        else:
            terms_like = [f"%{t}%" for t in terms]

        # Build WHERE clause: (content LIKE term1) OR (content LIKE term2) ...
        if safe_sid:
            like_clauses = " OR ".join(["content LIKE ?"] * len(terms_like))
            where_clause = f"WHERE ({like_clauses}) AND session_id = ?"
            params = terms_like + [safe_sid]
        else:
            like_clauses = " OR ".join(["content LIKE ?"] * len(terms_like))
            where_clause = f"WHERE {like_clauses}"
            params = list(terms_like)

        if has_cjk:
            rows = conn.execute(
                f"SELECT * FROM summaries {where_clause} ORDER BY created_at DESC LIMIT ?",
                params + [limit],
            ).fetchall()
        else:
            try:
                if safe_sid:
                    fts_where = f"WHERE summaries_fts MATCH ? AND session_id = '{safe_sid}'"
                else:
                    fts_where = "WHERE summaries_fts MATCH ?"
                rows = conn.execute(
                    f"""SELECT s.* FROM summaries s
                       JOIN summaries_fts fts ON s.id = fts.rowid
                       {fts_where}
                       ORDER BY rank LIMIT ?""",
                    [f'"{keyword}"', limit],
                ).fetchall()
            except Exception:
                rows = conn.execute(
                    f"SELECT * FROM summaries {where_clause} ORDER BY created_at DESC LIMIT ?",
                    params + [limit],
                ).fetchall()

        return [self._row_to_node(r) for r in rows]

    def get_unsummarized_messages(
        self, session_id: str, limit: int = 20,
        since: float | None = None,
    ) -> list[dict[str, Any]]:
        """Get messages not yet covered by any leaf summary.

        Args:
            since: If set, only return messages with created_at >= since (UNIX timestamp).
        """
        conn = self._get_conn()

        # Get all message IDs that are already in summaries
        summarized_ids = set()
        rows = conn.execute(
            "SELECT message_ids FROM summaries WHERE session_id = ? AND depth = 0",
            (session_id,),
        ).fetchall()
        for r in rows:
            ids = json.loads(r["message_ids"])
            summarized_ids.update(ids)

        # Build time filter
        time_clause = ""
        time_params: list[Any] = []
        if since is not None:
            time_clause = " AND created_at >= ?"
            time_params = [since]

        # Get recent messages not in summaries
        if summarized_ids:
            placeholders = ",".join("?" * len(summarized_ids))
            rows = conn.execute(
                f"""SELECT * FROM messages
                    WHERE session_id = ? AND id NOT IN ({placeholders}){time_clause}
                    ORDER BY created_at ASC LIMIT ?""",
                [session_id] + list(summarized_ids) + time_params + [limit],
            ).fetchall()
        else:
            rows = conn.execute(
                f"""SELECT * FROM messages
                   WHERE session_id = ?{time_clause}
                   ORDER BY created_at ASC LIMIT ?""",
                [session_id] + time_params + [limit],
            ).fetchall()

        return [dict(r) for r in rows]

    def filter_compressed_messages(
        self, messages: list[dict[str, Any]], session_id: str,
    ) -> list[dict[str, Any]]:
        """从消息列表中剔除已被 DAG 摘要压缩的消息。

        保证 tool_calls + tool 配对完整性：
        如果 assistant(tool_calls) 被压缩，它后面的 tool 消息也一起移除。

        Args:
            messages: 原始消息列表（来自 self.messages）
            session_id: 会话 ID

        Returns:
            仅保留未压缩的消息列表
        """
        if not messages:
            return messages

        # 获取所有已被摘要覆盖的消息 ID（从 summaries 表直接查询）
        conn = self._get_conn()
        summary_rows = conn.execute(
            "SELECT message_ids FROM summaries WHERE session_id = ? AND depth = 0",
            (session_id,),
        ).fetchall()
        all_summarized_ids: set[int] = set()
        for r in summary_rows:
            all_summarized_ids.update(json.loads(r["message_ids"]))

        if not all_summarized_ids:
            return messages  # 没有任何摘要，全保留

        # 输入消息中需要检查的 ID 列表
        input_ids = [m["id"] for m in messages if m.get("id") is not None]
        if not input_ids:
            return messages

        # 只标记那些确认在摘要中的消息 ID 为"已压缩"
        summarized_ids = {mid for mid in input_ids if mid in all_summarized_ids}

        if not summarized_ids:
            return messages  # 输入消息都不在摘要中，全保留

        # 收集被压缩的 assistant 的 tool_call_ids（用于配对保护）
        compressed_tool_call_ids: set[str] = set()
        for m in messages:
            if m.get("id") in summarized_ids:
                if m.get("role") == "assistant" and m.get("tool_calls"):
                    for tc in m["tool_calls"]:
                        tc_id = tc.get("id", "")
                        if tc_id:
                            compressed_tool_call_ids.add(tc_id)

        result = []
        for m in messages:
            msg_id = m.get("id")
            # 无 id 的消息不在 DB 中，保留（新构造的 system 指令等）
            if msg_id is None:
                result.append(m)
                continue
            # reasoning_content 消息：确认在摘要中才移除
            if m.get("reasoning_content"):
                if msg_id in summarized_ids:
                    continue
                result.append(m)
                continue
            # 确认在摘要中的才移除（而非"不在 unsummarized_ids 中"）
            if msg_id in summarized_ids:
                continue
            # tool 消息：如果它所属的 assistant 被压缩了，也移除
            if m.get("role") == "tool" and m.get("tool_call_id") in compressed_tool_call_ids:
                continue
            result.append(m)

        return result


    # ── Internal ────────────────────────────────────────────────

    def _check_promote(self, session_id: str, user_id: str = "global") -> None:
        """Check and promote if enough orphan nodes exist."""
        conn = self._get_conn()
        for depth in range(10):
            count = conn.execute(
                """SELECT COUNT(*) FROM summaries
                   WHERE session_id = ? AND parent_id IS NULL AND depth = ?""",
                (session_id, depth),
            ).fetchone()[0]
            if count >= self.PROMOTE_THRESHOLD:
                self.promote(session_id, user_id)
            else:
                break

    def _format_messages_for_summary(self, messages: list[dict]) -> str:
        """Format complete Turns, including tool intent and execution facts."""
        lines: list[str] = []
        current_turn_id = ""
        for m in messages:
            role = m.get("role", "unknown")
            content = m.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False, default=str)
            metadata = m.get("metadata")
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (TypeError, json.JSONDecodeError):
                    metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            turn_id = str(m.get("turn_id") or metadata.get("turn_id") or "")
            if turn_id and turn_id != current_turn_id:
                lines.append(f"\n<Turn {turn_id}>")
                current_turn_id = turn_id
            try:
                timestamp = datetime.fromtimestamp(float(m.get("created_at"))).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            except (TypeError, ValueError, OSError, OverflowError):
                timestamp = "time-unknown"
            if role == "tool":
                tool_name = m.get("tool_name", "tool")
                tool_call_id = str(m.get("tool_call_id") or "")
                duration_ms = metadata.get("duration_ms")
                facts = f" id={tool_call_id}" if tool_call_id else ""
                if duration_ms is not None:
                    facts += f" duration_ms={duration_ms}"
                lines.append(f"[{timestamp} tool result: {tool_name}{facts}] {content[:1000]}")
            elif role == "assistant":
                tool_calls = m.get("tool_calls") or metadata.get("tool_calls") or []
                if tool_calls:
                    rendered_calls: list[str] = []
                    for call in tool_calls:
                        call_data = call if isinstance(call, dict) else {}
                        function = call_data.get("function", {})
                        if not isinstance(function, dict):
                            function = {}
                        name = function.get("name") or call_data.get("name") or "tool"
                        arguments = function.get("arguments") or call_data.get("arguments") or "{}"
                        if not isinstance(arguments, str):
                            arguments = json.dumps(arguments, ensure_ascii=False, default=str)
                        rendered_calls.append(f"{name}({arguments[:500]})")
                    lines.append(f"[{timestamp} assistant tool calls] " + "; ".join(rendered_calls))
                if content.strip():
                    lines.append(f"[{timestamp} assistant] {content[:2000]}")
            else:
                label = m.get("user_id") or m.get("user_display_name") or role
                lines.append(f"[{timestamp} {label}] {content[:2000]}")
        return "\n".join(lines)

    @usage_context(category="compaction")
    def _llm_summarize(self, formatted: str, prompt_template: str | None = None) -> str | None:
        """Use LLM to generate a summary.

        Args:
            formatted: Formatted message content to summarize.
            prompt_template: Optional prompt template (defaults to DAG_SUMMARIZE_PROMPT).
        """
        if not self.llm:
            return None

        try:
            template = prompt_template or DAG_SUMMARIZE_PROMPT
            prompt = template.format(content=formatted)
            response = self.llm.chat(
                messages=[{"role": "user", "content": prompt}],
                tools=None,
            )
            return (response.content or "").strip() or None
        except Exception as e:
            logger.error("LLM summarization failed: %s", e)
            return None

    def _simple_summarize(self, formatted: str) -> str:
        """Fallback: simple truncation-based summary."""
        # Keep first 800 chars as summary
        if len(formatted) <= 800:
            return formatted
        return formatted[:800] + "..."

    def _row_to_node(self, row: sqlite3.Row | None) -> DAGNode | None:
        """Convert a database row to DAGNode."""
        if row is None:
            return None
        return DAGNode(
            id=row["id"],
            session_id=row["session_id"],
            user_id=row["user_id"] if "user_id" in row.keys() else "global",
            parent_id=row["parent_id"],
            depth=row["depth"],
            content=row["content"],
            token_count=row["token_count"],
            message_ids=json.loads(row["message_ids"]),
            child_ids=json.loads(row["child_ids"]),
            time_start=row["time_start"],
            time_end=row["time_end"],
            created_at=row["created_at"],
        )
