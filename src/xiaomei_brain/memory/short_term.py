"""Durable memories awaiting consolidation.

Short-term memories are compact interpretations of recent experience.  They
are not copies of conversation messages and they are deliberately kept out of
the long-term vector index until consolidation. Age affects ranking, not access.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass
from typing import Any, Iterable

from xiaomei_brain.base.sqlite_store import SQLiteStore
from .evolution import (Meaning, Revision, correct_episode, ensure_evolution_schema, reject_replay,
                        revise_belief, search_text)
from .recall import (complete_window, expand, follow_beliefs, independent_episodes,
                     object_order, prioritize, rank_chat_memories, rank_roots, recall_focus, recall_threads,
                     relevance, reply_only)
from .scope import MemoryScope, visible_sql
from . import subjects


@dataclass(frozen=True)
class ShortTermMemoryCandidate:
    content: str
    kind: str = "event"
    scope_type: str = "agent"
    scope_id: str = "global"
    person_id: str = ""
    session_id: str = ""
    confidence: float = 0.7
    importance: float = 0.5
    emotion_intensity: float = 0.0
    structured_value: dict[str, Any] | None = None
    evidence_refs: tuple[tuple[str, str], ...] = ()
    formation_source: str = "immediate"
    event_time: float | None = None
    event_time_end: float | None = None
    meaning: Meaning | None = None
    revisions: tuple[Revision, ...] = ()
    valid_until: float | None = None
    evidence_time: float | None = None
    evidence_time_end: float | None = None
    specified_scores: frozenset[str] | None = None


class ShortTermMemoryStore(SQLiteStore):
    """Durable, scoped short-term memories stored in the Agent brain DB."""

    ACTIVE = "active"
    CONSOLIDATED = "consolidated"
    EXPIRED = "expired"
    DISCARDED = "discarded"

    def __init__(self, db_path: str) -> None:
        super().__init__(db_path)
        self._init_tables()

    def _init_tables(self) -> None:
        conn = self._get_conn()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memories0 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL DEFAULT 'event',
                content TEXT NOT NULL,
                normalized_content TEXT NOT NULL,
                structured_value TEXT DEFAULT '{}',
                scope_type TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                scope_verified INTEGER NOT NULL DEFAULT 0,
                person_id TEXT DEFAULT '',
                session_id TEXT DEFAULT '',
                confidence REAL NOT NULL DEFAULT 0.7,
                importance REAL NOT NULL DEFAULT 0.5,
                emotion_intensity REAL NOT NULL DEFAULT 0.0,
                reinforcement_count INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'active',
                event_time REAL DEFAULT NULL,
                event_time_end REAL DEFAULT NULL,
                created_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                consolidated_memory_id INTEGER DEFAULT NULL,
                formation_source TEXT NOT NULL DEFAULT 'unknown'
            );

            CREATE TABLE IF NOT EXISTS memory_evidence_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_layer TEXT NOT NULL,
                memory_id INTEGER NOT NULL,
                evidence_type TEXT NOT NULL,
                evidence_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(memory_layer, memory_id, evidence_type, evidence_id)
            );

            CREATE TABLE IF NOT EXISTS memory0_embeddings (
                memory_id INTEGER PRIMARY KEY,
                content_hash TEXT NOT NULL,
                vector_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_short_term_scope
                ON memories0(scope_type, scope_id, status, expires_at);
            CREATE INDEX IF NOT EXISTS idx_short_term_person
                ON memories0(person_id, status, expires_at);
            CREATE INDEX IF NOT EXISTS idx_short_term_session
                ON memories0(session_id, status, expires_at);
            CREATE INDEX IF NOT EXISTS idx_memory_evidence_target
                ON memory_evidence_links(memory_layer, memory_id);
            CREATE INDEX IF NOT EXISTS idx_memory_evidence_source
                ON memory_evidence_links(memory_layer, evidence_type, evidence_id, memory_id);
            """
        )
        columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(memories0)").fetchall()
        }
        if "scope_verified" not in columns:
            # Old model-selected world/workspace rows are not evidence of permission.
            conn.execute("ALTER TABLE memories0 ADD COLUMN scope_verified INTEGER NOT NULL DEFAULT 0")
        if "formation_source" not in columns:
            conn.execute(
                "ALTER TABLE memories0 ADD COLUMN formation_source TEXT NOT NULL DEFAULT 'unknown'"
            )
        if "event_time" not in columns:
            conn.execute("ALTER TABLE memories0 ADD COLUMN event_time REAL DEFAULT NULL")
        if "event_time_end" not in columns:
            conn.execute("ALTER TABLE memories0 ADD COLUMN event_time_end REAL DEFAULT NULL")
        ensure_evolution_schema(conn, "memories0")
        if self._get_schema_version("short_subjects") < 1:
            subjects.ensure_subjects(conn, "memories0")
            self._set_schema_version("short_subjects", 1)
        else:
            subjects.ensure_roles(conn)
        if not any(r[1] == "synthesis_checked_at" for r in conn.execute("PRAGMA table_info(subjects)")):
            conn.execute("ALTER TABLE subjects ADD COLUMN synthesis_checked_at REAL")
        # Dream1's old synthesis_checked_at was a candidate scan, not a Dream2 review.
        conn.execute("""CREATE TABLE IF NOT EXISTS dream2_progress (
            subject_id INTEGER PRIMARY KEY REFERENCES subjects(id) ON DELETE CASCADE,
            considered_at REAL NOT NULL,
            reviewed_at REAL,
            through_ref TEXT
        )""")
        # A question for a later sleep, never an assertion or a memory search hit.
        conn.execute("""CREATE TABLE IF NOT EXISTS dream2_revisits (
            subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
            source_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
            reason TEXT NOT NULL,
            origin_at REAL NOT NULL,
            PRIMARY KEY (subject_id, source_id),
            CHECK (subject_id <> source_id)
        )""")
        messages_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'"
        ).fetchone()
        if messages_table and self._get_schema_version("short_evidence_time") < 1:
            self._backfill_evidence_times(conn, table="memories0", layer="short_term")
            self._set_schema_version("short_evidence_time", 1)
        conn.commit()

    @staticmethod
    def _backfill_evidence_times(conn: Any, *, table: str, layer: str) -> None:
        """Only timestamps from the cited rows are known. Never parse legacy prose."""
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_evidence_links'").fetchone():
            return
        promoted = ""
        if layer == "long_term" and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memories0'"
        ).fetchone():
            promoted = """
                UNION ALL
                SELECT p.memory_id,e.evidence_type,e.evidence_id
                FROM memory_evidence_links p
                JOIN memories0 s ON s.id=p.evidence_id AND s.consolidated_memory_id=p.memory_id
                JOIN memories m ON m.id=p.memory_id AND m.scope_type=s.scope_type AND m.scope_id=s.scope_id
                JOIN memory_evidence_links e ON e.memory_layer='short_term' AND e.memory_id=s.id
                WHERE p.memory_layer='long_term' AND p.evidence_type='short_term_memory'
                  AND s.status='consolidated'
            """
        # Earlier formation copied the exact source interval into event_time.
        # Move only that machine-generated interval; preserve independently set dates.
        automatic = ("t.formation_source IN ('immediate','turn_batch_review','dream_review')"
                     if layer == "short_term" else "t.source IN ('immediate','dream') AND t.memory_uid IS NOT NULL")
        copied = f"({automatic}) AND t.event_time=stamps.first AND t.event_time_end=stamps.last"
        conn.execute(f"""
            WITH links AS (
                SELECT memory_id,evidence_type,evidence_id
                FROM memory_evidence_links WHERE memory_layer=?
                {promoted}
            ), stamps AS (
                SELECT e.memory_id, MIN(m.created_at) AS first, MAX(m.created_at) AS last
                FROM links e JOIN messages m ON m.id=e.evidence_id
                WHERE e.evidence_type IN ('message','tool_result')
                GROUP BY e.memory_id
            )
            UPDATE {table} AS t
            SET evidence_time=stamps.first, evidence_time_end=stamps.last,
                event_time=CASE WHEN {copied} THEN NULL ELSE t.event_time END,
                event_time_end=CASE WHEN {copied} THEN NULL ELSE t.event_time_end END
            FROM stamps WHERE t.id=stamps.memory_id AND t.evidence_time IS NULL
        """, (layer,))

    @staticmethod
    def normalize_content(content: str) -> str:
        return "".join(str(content or "").strip().lower().split())


    def remember(self, candidate: ShortTermMemoryCandidate, *, embedder: Any = None) -> int:
        """Add a candidate or reinforce an exact scoped memory."""
        conn = self._get_conn()
        with subjects.writing(conn):
            memory_id, created = self._record_candidate(conn, candidate)
            if candidate.revisions:
                owner = MemoryScope(candidate.scope_type, candidate.scope_id)
                if candidate.meaning and candidate.meaning.nature == "event":
                    if not created or len(candidate.revisions) != 1 or candidate.formation_source != "turn_batch_review":
                        raise subjects.InvalidBinding("episode correction requires one new reviewed version")
                    correct_episode(conn, owner, memory_id, candidate.revisions[0])
                else:
                    dream_source = (candidate.evidence_refs[0] if candidate.formation_source == "dream_review"
                                    and len(candidate.evidence_refs) == 1 else None)
                    revise_belief(conn, owner, f"m0:{memory_id}", candidate.revisions,
                                  dream_source=dream_source)
        if created:
            meaning = candidate.meaning
            content = candidate.content.strip()
            text = search_text(content, meaning.subject, meaning.aspect) if meaning else content
            self._refresh_embedding(memory_id, text, embedder, source="memory.short_term.write")
        return memory_id

    def _record_candidate(self, conn, candidate: ShortTermMemoryCandidate) -> tuple[int, bool]:
        if candidate.scope_type != "session":  # Legacy session rows are never recalled.
            MemoryScope(candidate.scope_type, candidate.scope_id).checked()
        content = str(candidate.content or "").strip()
        normalized = self.normalize_content(content)
        if not normalized:
            raise ValueError("short-term memory content cannot be empty")

        now = time.time()
        meaning = candidate.meaning
        # An explicit replacement goes through the scoped version check in
        # this transaction, even if an earlier version had the same wording.
        replacing = (meaning and meaning.nature == "belief"
                     and any(r.relation in ("corrects", "supersedes") for r in candidate.revisions))
        if meaning and not replacing:
            reject_replay(conn, MemoryScope(candidate.scope_type, candidate.scope_id),
                          meaning, content, candidate.evidence_refs)
        matches = conn.execute(
            """SELECT id, memory_uid, confidence, importance, reinforcement_count,
                      event_time, event_time_end, valid_until
               FROM memories0
               WHERE scope_type = ? AND scope_id = ?
                 AND (scope_type = 'person' OR scope_verified = 1)
                 AND normalized_content = ? AND status = 'active'
                 AND nature IS ? AND subject IS ? AND aspect IS ? AND basis IS ?
                 AND (nature IS NOT 'belief' OR state = ?)
                 AND (valid_until IS NULL OR valid_until > ?)
               ORDER BY last_seen_at DESC""",
            (candidate.scope_type, candidate.scope_id, normalized,
             meaning.nature if meaning else None, meaning.subject if meaning else None,
             meaning.aspect if meaning else None, meaning.basis if meaning else None,
             meaning.state if meaning else None, now),
        )

        existing = matches.fetchone()
        owner = MemoryScope(candidate.scope_type, candidate.scope_id)
        if not meaning or meaning.nature != "belief":
            while existing and existing["valid_until"] != candidate.valid_until:
                existing = matches.fetchone()
        if existing and meaning and meaning.nature == "belief":
            while existing:
                if any(r.old == f"m0:{existing['id']}" for r in candidate.revisions):
                    # A revision is a new version even if its wording is identical.
                    existing = matches.fetchone()
                    continue
                if meaning.matches_binding(conn, owner, existing["memory_uid"]):
                    if existing["valid_until"] == candidate.valid_until:
                        break
                    if self.has_evidence(existing["id"], candidate.evidence_refs):
                        raise subjects.InvalidBinding("one source cannot assign two deadlines to the same claim")
                if (self.has_evidence(existing["id"], candidate.evidence_refs)
                        and meaning.same_occurrence(conn, owner, existing["memory_uid"])):
                    break
                existing = matches.fetchone()
        if meaning and meaning.nature == "event":
            # Replaying a batch can revisit an older episode with the same wording.
            while existing:
                if self.has_evidence(existing["id"], candidate.evidence_refs):
                    return int(existing["id"]), False
                existing = matches.fetchone()
        elif existing and meaning:
            if self.has_evidence(existing["id"], candidate.evidence_refs):
                return int(existing["id"]), False

        if existing:
            memory_id = int(existing["id"])
            self._reinforce(conn, memory_id, candidate, now)
        else:
            # Older schemas require expires_at. Zero means no TTL; neither old
            # nor new deadlines override status or an explicit valid_until.
            cur = conn.execute(
                """INSERT INTO memories0 (
                       kind, content, normalized_content, structured_value,
                       scope_type, scope_id, scope_verified, person_id, session_id,
                       confidence, importance, emotion_intensity,
                       reinforcement_count, status, created_at, last_seen_at,
                       expires_at, formation_source, event_time, event_time_end, valid_until,
                       evidence_time, evidence_time_end
                   ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 1, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    candidate.kind,
                    content,
                    normalized,
                    json.dumps(candidate.structured_value or {}, ensure_ascii=False),
                    candidate.scope_type,
                    candidate.scope_id,
                    candidate.scope_id if candidate.scope_type == "person" else "",
                    candidate.session_id,
                    candidate.confidence,
                    candidate.importance,
                    candidate.emotion_intensity,
                    now,
                    now,
                    0,
                    candidate.formation_source,
                    candidate.event_time,
                    candidate.event_time_end,
                    candidate.valid_until,
                    candidate.evidence_time,
                    candidate.evidence_time_end,
                ),
            )
            memory_id = int(cur.lastrowid)
            if meaning:
                columns = meaning.columns()
                conn.execute(
                    """UPDATE memories0 SET memory_uid=?, nature=?, basis=?, subject=?, aspect=?, state=?, belief_level=?,
                           valid_from=CASE WHEN ?='belief' THEN created_at END
                       WHERE id=?""",
                    (*columns, meaning.nature, memory_id),
                )
                meaning.bind(conn, owner, columns[0])

        self._link_evidence(conn, memory_id, candidate.evidence_refs)
        return memory_id, not existing

    def has_evidence(self, memory_id: int, refs: tuple[tuple[str, str], ...]) -> bool:
        if not refs:
            return False
        rows = self._get_conn().execute(
            """SELECT evidence_type, evidence_id FROM memory_evidence_links
               WHERE memory_layer='short_term' AND memory_id=?""", (memory_id,),
        )
        return set(refs).issubset(tuple(row) for row in rows)

    def get_active(self, memory_id: int) -> dict[str, Any] | None:
        """An explicit end of validity is independent of retention."""
        row = self._get_conn().execute(
            """SELECT * FROM memories0
               WHERE id = ? AND (scope_type = 'person' OR scope_verified = 1)
                 AND status = 'active' AND (valid_until IS NULL OR valid_until > ?)""",
            (int(memory_id), time.time()),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _reinforce(conn, memory_id, candidate, now):
        # An omitted score is not a new assessment. A reviewer can lower a score too.
        def score(name):
            if candidate.specified_scores is None or name in candidate.specified_scores:
                return getattr(candidate, name)
            return None

        conn.execute("""
            UPDATE memories0 SET reinforcement_count=reinforcement_count+1,
                formation_source=?, last_seen_at=?,
                confidence=COALESCE(?,confidence), importance=COALESCE(?,importance),
                emotion_intensity=COALESCE(?,emotion_intensity),
                evidence_time=COALESCE(MIN(evidence_time,?),evidence_time,?),
                evidence_time_end=COALESCE(MAX(evidence_time_end,?),evidence_time_end,?)
            WHERE id=? AND status='active'
        """, (candidate.formation_source, now, score("confidence"), score("importance"),
              score("emotion_intensity"), candidate.evidence_time, candidate.evidence_time,
              candidate.evidence_time_end, candidate.evidence_time_end, memory_id))

    def apply_action(
        self,
        candidate: ShortTermMemoryCandidate,
        *,
        operation: str,
        target_memory_id: int | None = None,
        embedder: Any = None,
    ) -> int:
        """Apply one validated short-term memory operation.

        ``UPDATE`` and ``MERGE`` replace the target with the complete content
        produced by the reviewer. ``REINFORCE`` keeps its wording and only
        strengthens recency/confidence. Scope changes are never accepted.
        """
        action = str(operation or "ADD").upper()
        if action == "ADD":
            return self.remember(candidate, embedder=embedder)
        if action not in {"UPDATE", "MERGE", "REINFORCE", "DELETE"}:
            raise ValueError(f"unsupported short-term memory operation: {action}")
        if target_memory_id is None:
            raise ValueError(f"{action} requires target_memory_id")
        existing = self.get_active(int(target_memory_id))
        if not existing:
            raise ValueError("target short-term memory is not active")
        if (
            existing.get("scope_type") != candidate.scope_type
            or existing.get("scope_id") != candidate.scope_id
        ):
            raise ValueError("target short-term memory is outside the current scope")

        conn = self._get_conn()
        now = time.time()
        if action == "DELETE":
            conn.execute(
                """UPDATE memories0 SET status = 'discarded', last_seen_at = ?
                   WHERE id = ? AND status = 'active'""",
                (now, int(target_memory_id)),
            )
            conn.execute(
                "DELETE FROM memory0_embeddings WHERE memory_id = ?",
                (int(target_memory_id),),
            )
        else:
            content = str(existing.get("content") or "")
            normalized = str(existing.get("normalized_content") or "")
            kind = str(existing.get("kind") or candidate.kind)
            structured_value = str(existing.get("structured_value") or "{}")
            if action in {"UPDATE", "MERGE"}:
                content = str(candidate.content or "").strip()
                normalized = self.normalize_content(content)
                kind = candidate.kind or kind
                structured_value = json.dumps(
                    candidate.structured_value or {},
                    ensure_ascii=False,
                )
            if action in {"UPDATE", "MERGE"}:
                conn.execute("""
                    UPDATE memories0 SET kind=?,content=?,normalized_content=?,structured_value=?,
                        event_time=?,event_time_end=?
                    WHERE id=? AND status='active'
                """, (kind, content, normalized, structured_value, candidate.event_time,
                      candidate.event_time_end, target_memory_id))
            self._reinforce(conn, target_memory_id, candidate, now)
        self._link_evidence(conn, int(target_memory_id), candidate.evidence_refs)
        conn.commit()
        if action in {"UPDATE", "MERGE"}:
            self._refresh_embedding(
                int(target_memory_id),
                content,
                embedder,
                source="memory.short_term.update",
            )
        return int(target_memory_id)

    def find_similar(
        self,
        query: str,
        *,
        scope_type: str,
        scope_id: str,
        embedder: Any = None,
        query_vector: list[float] | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Find active candidates after strict scope filtering.

        The shared embedding service is preferred. A deterministic lexical
        score remains available for tests and temporary embedding failures.
        """
        rows = self._get_conn().execute(
            """SELECT * FROM memories0
               WHERE scope_type = ? AND scope_id = ?
                 AND (scope_type = 'person' OR scope_verified = 1)
                 AND status = 'active' AND (valid_until IS NULL OR valid_until > ?)
                 AND basis IS NOT 'calculated'
               ORDER BY last_seen_at DESC LIMIT 80""",
            (scope_type, scope_id, time.time()),
        ).fetchall()
        items = [dict(row) for row in rows]
        if not items:
            return []

        normalized_query = self.normalize_content(query)
        query_chars = set(normalized_query)
        lexical_scores = []
        for item in items:
            chars = set(self.normalize_content(search_text(item["content"], item["subject"], item["aspect"])))
            overlap = len(query_chars & chars)
            lexical_scores.append(overlap / max(1, len(query_chars | chars)))

        semantic_scores: list[float] | None = None
        if callable(embedder) or query_vector:
            try:
                cached = self._cached_vectors(items)
                missing = [item for item in items if int(item["id"]) not in cached]
                if missing and callable(embedder):
                    texts = [search_text(m["content"], m["subject"], m["aspect"]) for m in missing]
                    vectors = self._call_embedder(embedder, texts, source="memory.short_term.index")
                    if len(vectors) == len(missing):
                        for item, text, vector in zip(missing, texts, vectors):
                            memory_id = int(item["id"])
                            self._store_embedding(memory_id, text, vector)
                            cached[memory_id] = vector
                active_query_vector = query_vector
                if active_query_vector is None and callable(embedder):
                    query_vectors = self._call_embedder(
                        embedder,
                        [query],
                        source="memory.short_term.review",
                    )
                    active_query_vector = query_vectors[0] if query_vectors else None
                if active_query_vector is not None:
                    semantic_scores = [
                        self._cosine_similarity(active_query_vector, cached.get(int(item["id"]), []))
                        for item in items
                    ]
            except Exception:
                semantic_scores = None

        ranked: list[tuple[float, dict[str, Any]]] = []
        for index, item in enumerate(items):
            lexical = lexical_scores[index]
            semantic = semantic_scores[index] if semantic_scores is not None else lexical
            score = semantic * 0.85 + lexical * 0.15
            item["similarity"] = score
            ranked.append((score, item))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return [item for score, item in ranked[: max(1, min(int(limit), 20))] if score >= 0.12]

    @staticmethod
    def _content_hash(content: str) -> str:
        return hashlib.sha256(str(content or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _call_embedder(embedder: Any, texts: list[str], *, source: str) -> list[list[float]]:
        try:
            return list(embedder(texts, source=source) or [])
        except TypeError:
            # Keep compatibility with lightweight test and extension embedders.
            return list(embedder(texts) or [])

    def _refresh_embedding(
        self,
        memory_id: int,
        content: str,
        embedder: Any,
        *,
        source: str,
    ) -> None:
        if not callable(embedder):
            return
        try:
            vectors = self._call_embedder(embedder, [content], source=source)
            if vectors:
                self._store_embedding(memory_id, content, vectors[0])
        except Exception:
            # Memory persistence must not fail only because embedding is temporarily unavailable.
            return

    def _store_embedding(self, memory_id: int, content: str, vector: Any) -> None:
        values = [float(value) for value in vector]
        if not values:
            return
        conn = self._get_conn()
        conn.execute(
            """INSERT INTO memory0_embeddings (memory_id, content_hash, vector_json, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(memory_id) DO UPDATE SET
                   content_hash = excluded.content_hash,
                   vector_json = excluded.vector_json,
                   updated_at = excluded.updated_at""",
            (
                int(memory_id),
                self._content_hash(content),
                json.dumps(values, separators=(",", ":")),
                time.time(),
            ),
        )
        conn.commit()

    def _cached_vectors(self, items: list[dict[str, Any]]) -> dict[int, list[float]]:
        if not items:
            return {}
        ids = [int(item["id"]) for item in items]
        rows = self._get_conn().execute(
            "SELECT memory_id, content_hash, vector_json FROM memory0_embeddings "
            "WHERE memory_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        contents = {int(item["id"]): item for item in items}
        cached: dict[int, list[float]] = {}
        for row in rows:
            memory_id = int(row["memory_id"])
            item = contents[memory_id]
            text = search_text(item["content"], item["subject"], item["aspect"])
            # Previous versions embedded the body alone. It is still usable
            # while the content matches; recall never re-encodes stored rows.
            if row["content_hash"] not in {self._content_hash(text), self._content_hash(item["content"])}:
                continue
            try:
                vector = json.loads(str(row["vector_json"]))
                if isinstance(vector, list) and vector:
                    cached[memory_id] = [float(value) for value in vector]
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        return cached

    @staticmethod
    def _cosine_similarity(left: Any, right: Any) -> float:
        try:
            if len(left) != len(right):
                return 0.0
            dot = sum(float(a) * float(b) for a, b in zip(left, right))
            left_norm = math.sqrt(sum(float(value) ** 2 for value in left))
            right_norm = math.sqrt(sum(float(value) ** 2 for value in right))
            if not left_norm or not right_norm:
                return 0.0
            return max(-1.0, min(1.0, dot / (left_norm * right_norm)))
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _link_evidence(
        conn: Any,
        memory_id: int,
        evidence_refs: Iterable[tuple[str, str]],
    ) -> None:
        now = time.time()
        for evidence_type, evidence_id in evidence_refs:
            if not evidence_type or not evidence_id:
                continue
            conn.execute(
                """INSERT OR IGNORE INTO memory_evidence_links
                   (memory_layer, memory_id, evidence_type, evidence_id, created_at)
                   VALUES ('short_term', ?, ?, ?, ?)""",
                (memory_id, evidence_type, str(evidence_id), now),
            )

    def recall(
        self,
        query: str,
        *,
        person_id: str,
        session_id: str = "",
        agent_scope_id: str = "global",
        limit: int = 8,
        now: float | None = None,
        query_vector: list[float] | None = None,
        include_calculated: bool = False,
    ) -> list[dict[str, Any]]:
        """Recall active memories after deterministic scope filtering."""
        cutoff = time.time() if now is None else float(now)
        if not person_id:
            return []
        # Older callers pass agent_scope_id; it cannot grant additional visibility.
        clauses = visible_sql()
        owner = MemoryScope.from_key(person_id)
        rows = self._get_conn().execute(
            f"""SELECT * FROM memories0
                WHERE ({clauses}) AND status = 'active' AND (valid_until IS NULL OR valid_until > ?)
                  AND (scope_type = 'person' OR scope_verified = 1)
                  AND (? OR basis IS NOT 'calculated')
                ORDER BY last_seen_at DESC, id DESC""",
            (*owner, cutoff, include_calculated),
        ).fetchall()

        conn = self._get_conn()
        items = [dict(row) for row in rows]
        excluded = reply_only(conn, items, short=True)
        items = [m for m in items if m["id"] not in excluded]
        matches = subjects.mentions(conn, owner, query)
        items = expand(conn, owner, matches.ids, query, items, short=True, now=cutoff,
                       include_calculated=include_calculated)
        extra, _ = follow_beliefs(conn, items, now=cutoff)
        items.extend(extra)
        # Score every visible candidate before selecting objects.
        cached = self._cached_vectors(items) if query_vector is not None else {}
        for item in items:
            match = relevance(query, item)
            item["text_match"] = match
            vector = cached.get(item["id"])
            if vector and query_vector is not None and len(vector) == len(query_vector):
                similarity = self._cosine_similarity(query_vector, vector)
                if math.isfinite(similarity):
                    item["semantic_match"] = similarity
                    match += (1 - match) * max(0.0, similarity) * 0.5
            age_hours = max(0.0, cutoff - float(item["last_seen_at"])) / 3600.0
            recency = 1.0 / (1.0 + age_hours / 24.0)
            score = (
                match * 0.55
                + float(item["importance"]) * 0.2
                + float(item["confidence"]) * 0.15
                + recency * 0.1
            )
            item["score"] = score
            item["structured_value"] = json.loads(item.get("structured_value") or "{}")
        items.sort(key=lambda m: m["score"], reverse=True)
        subjects.describe(conn, items)
        ids = rank_roots(owner, matches, items, []).ids
        size = max(1, min(int(limit), 20))
        ranked = prioritize(object_order(items, ids, query, seeds=True))
        if not ids:
            return ranked[:size]
        episodes = independent_episodes(items, owner)[:size - 1]
        reserved = {m["id"] for m in episodes}
        other = [m for m in ranked if m["id"] not in reserved
                 and (m["nature"] != "event" or m.get("subjects") or m.get("conclusions"))]
        return other[:size - len(episodes)] + episodes

    def recall_threads(self, thread_refs, *, person_id, query):
        return recall_threads(self._get_conn(), thread_refs, person_id=person_id, query=query)

    def recall_focus(self, refs, recent, permanent, *, person_id, query, session_id, turn_id, before_id):
        return recall_focus(self._get_conn(), refs, recent, permanent, person_id=person_id, query=query,
                            session_id=session_id, turn_id=turn_id, before_id=before_id)

    def rank_chat_memories(self, primary, focused, *, query, focus, channels, seeds):
        """Use the same two vectors for expanded facets and direct matches. No new embeddings."""
        vectors = {}
        inputs = channels.get("query_vector"), channels.get("focus_vector")
        if any(v is not None for v in inputs):
            vectors = self._cached_vectors([m for m in primary + focused if m.get("memory_uid")
                                            and m.get("memory_layer") == "short_term"])
        matches = [{m["memory_uid"]: m["semantic_match"] for m in group
                    if m.get("memory_uid") and "semantic_match" in m}
                   for group in (channels.get("user", []), seeds + channels.get("focus", []))]

        def semantic(row):
            uid = row["memory_uid"]
            cached = vectors.get(row["id"]) if row["memory_layer"] == "short_term" else None
            return tuple(self._cosine_similarity(cached, vector) if cached and vector is not None
                         else scores.get(uid, row.get("semantic_match", 0) if index == 0 else 0)
                         for index, (vector, scores) in enumerate(zip(inputs, matches)))

        return rank_chat_memories(primary, focused, query=query, focus=focus, semantic=semantic)

    def complete_window(self, recent, permanent, query, *, person_id=None, query_vector=None, subject_ref="",
                        include_calculated=False, session_id="", turn_id="", before_id=None, clues=None,
                        chat=False, attention=None):
        def score_facets(items):
            vectors = self._cached_vectors(items)
            for item in items:
                if item["id"] in vectors:
                    item["semantic_match"] = self._cosine_similarity(vectors[item["id"]], query_vector)

        return complete_window(self._get_conn(), recent, permanent, query, person_id=person_id,
                               subject_ref=subject_ref, include_calculated=include_calculated,
                               session_id=session_id, turn_id=turn_id, before_id=before_id, clues=clues, chat=chat,
                               attention=attention,
                               rank_extra=score_facets if query_vector is not None else None)

    @staticmethod
    def finish_promotion(conn, item: dict, long_term_id: int) -> None:
        """Switch tiers and attach the original sources inside the destination transaction."""
        changed = conn.execute(
            """UPDATE memories0
               SET status = 'consolidated', consolidated_memory_id = ?
               WHERE id = ? AND status = 'active' AND memory_uid IS ?
                 AND scope_type = ? AND scope_id = ? AND last_seen_at = ?
                 AND (valid_until IS NULL OR valid_until > ?)""",
            (long_term_id, item["id"], item["memory_uid"], item["scope_type"],
             item["scope_id"], item["last_seen_at"], time.time()),
        )
        if changed.rowcount != 1:
            raise subjects.InvalidBinding("source changed during consolidation")
        conn.execute(
            """INSERT OR IGNORE INTO memory_evidence_links
               (memory_layer, memory_id, evidence_type, evidence_id, created_at)
               VALUES ('long_term', ?, 'short_term_memory', ?, ?)""",
            (long_term_id, str(item["id"]), time.time()),
        )

    def list_active(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._get_conn().execute(
            """SELECT * FROM memories0 WHERE status = 'active'
               AND (valid_until IS NULL OR valid_until > ?)
               ORDER BY last_seen_at DESC LIMIT ?""",
            (time.time(), max(1, min(int(limit), 500))),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_for_person(self, person_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
        """The personal memory panel only shows memories owned by this Person."""
        rows = self._get_conn().execute(
            """SELECT * FROM memories0
               WHERE scope_type = 'person' AND scope_id = ?
                 AND status = 'active' AND (valid_until IS NULL OR valid_until > ?)
               ORDER BY last_seen_at DESC LIMIT ?""",
            (person_id, time.time(), max(1, min(int(limit), 100)),),
        ).fetchall()
        return [dict(row) for row in rows]
