"""Per-person turn inspection and opt-in, private regression snapshots."""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import time
from typing import Any
import uuid
import zlib

from xiaomei_brain.llm.prompt_analysis import analyze_prompt_trace
from xiaomei_brain.memory.evidence import memory_ref
from xiaomei_brain.memory.scope import conversation_owner

from ..protocol import ErrorCode, build_error, build_response
from .turn_observations import concurrent_usage, work_report


def _messages(db, scope):
    messages, references = [], {}
    if db is None:
        return messages, references
    conn = db._get_conn()
    if not conversation_owner(conn, scope["person_id"], scope["session_id"]):
        raise ValueError("Turn not found")
    rows = conn.execute("""
        SELECT id, role, content, created_at, metadata, tool_call_id, tool_name
        FROM messages WHERE session_id=:session_id AND user_id=:person_id
        AND role IN ('user', 'assistant', 'tool')
        AND CASE WHEN json_valid(metadata) THEN
          coalesce(CASE WHEN role='user' THEN nullif(json_extract(metadata, '$.steered_into_turn_id'),'') END,
                   json_extract(metadata, '$.turn_id')) END = :turn_id ORDER BY id
    """, scope)
    for mid, role, text, timestamp, raw, call_id, name in rows:
        meta = json.loads(raw)
        if role == "assistant" and meta.get("tool_calls"):
            continue
        message = dict(id=mid, role=role, text=text, time=timestamp)
        if role == "tool":
            obs = meta.get("observation") or {}
            message.update(name=name, call_id=call_id, status=obs.get("status", "recorded"),
                           timing={k: obs[k] for k in ("started_at", "execution_at", "execution_ms",
                                   "approval_at", "approval_ms") if isinstance(obs.get(k), (int, float))},
                           duration_ms=meta.get("duration_ms"))
        messages.append(message)
        if role == "assistant":
            for m in meta.get("memory_references") or []:
                ref = memory_ref(m.get("id"), short=m.get("memory_layer") == "short_term")
                if ref:
                    references[ref] = dict(id=ref, summary=m.get("summary", ""),
                                           source=m.get("source"), shown=True, paths=["reference"])
    return messages, references


def _turn(living, scope):
    db = getattr(getattr(living, "agent", None), "conversation_db", None)
    messages, memories = _messages(db, scope)
    models = living.model_trace_store.list_records(**scope, limit=500)["items"]
    models.sort(key=lambda m: m["created_at"])
    vectors = []
    prep = None
    store = getattr(living, "vector_trace_store", None)
    if store:
        for item in reversed(store.list_records(**scope, limit=1000)["items"]):
            if item["source"] == "memory.window":
                meta = item["metadata"]
                prep = meta["prep"]
                memories = meta["rows"]
            else:
                vectors.append(item)
    # Legacy retrieval traces show matches, not decisions about context inclusion.
    if prep is None:
        for item in vectors:
            if item["source"] != "memory.recall":
                continue
            for m in item.get("candidates", []):
                ref = memory_ref(m.get("id"))
                if ref and ref not in memories:
                    memories[ref] = dict(id=ref, summary=m.get("name", ""), paths=["vector"],
                                         shown=False, reason="unverified", score=m.get("score"))
    if not (messages or models or vectors or prep):
        raise ValueError("No available records for this turn")
    activities = []
    activity_store = getattr(getattr(living, "_activity_service", None), "store", None)
    if activity_store:
        for row in activity_store.list(source_type="internal_processing", limit=500):
            if (row.origin_turn_id == scope["turn_id"] and row.person_id == scope["person_id"]
                    and row.origin_session_id == scope["session_id"]):
                activities.append(dict(title=row.title, summary=row.progress_summary, time=row.created_at))
    work = overlap = None
    try:
        work = work_report(db, scope, messages)
    except sqlite3.Error:
        pass  # No projection on pre-archive databases.
    try:
        overlap = concurrent_usage(getattr(living, "usage_store", None), scope, messages)
    except sqlite3.Error:
        pass  # Usage collection is optional.
    return dict(session_id=scope["session_id"], turn_id=scope["turn_id"], messages=messages,
                models=models, vectors=vectors, memories=list(memories.values()), prep=prep,
                activities=activities, work=work, overlap=overlap)


class TurnAnalysisMethods:
    def __init__(self, living: Any, identity_contexts: dict) -> None:
        self._living = living
        self._identities = identity_contexts

    @property
    def handlers(self):
        return {f"analysis.{name}": self._handler(name) for name in
                ("turn", "trace", "mark.save", "mark.list", "mark.delete")}

    def _handler(self, action):
        def handle(conn_id, req_id, params):
            person = getattr(self._identities.get(conn_id), "person_id", None)
            if not person:
                return build_error(req_id, ErrorCode.UNAUTHORIZED, "Verified identity required")
            store = getattr(self._living, "model_trace_store", None)
            if store is None:
                return build_error(req_id, ErrorCode.GATEWAY_NOT_READY, "Trace store not ready")
            try:
                result = self._dispatch(action, store, person, params)
            except ValueError as exc:
                return build_error(req_id, ErrorCode.INVALID_PARAMS, str(exc))
            return build_response(req_id, result=result)
        return handle

    def _dispatch(self, action, store, person, params):
        key = str(params.get("mark_id") or "")
        path = store.directory.parent / "turn-marks.sqlite3"
        fields = "id, session_id, turn_id, created_at, note, question"
        if action in ("mark.list", "mark.delete"):
            if not path.exists():
                return {"marks": []} if action == "mark.list" else {"removed": 0}
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.row_factory = sqlite3.Row
                if action == "mark.list":
                    rows = conn.execute(f"SELECT {fields} FROM marks WHERE person_id=? ORDER BY created_at DESC", (person,))
                    return {"marks": [dict(row) for row in rows]}
                removed = conn.execute("DELETE FROM marks WHERE person_id=? AND id=?", (person, key))
                return {"removed": removed.rowcount}

        scope = dict(person_id=person, session_id=str(params.get("session_id") or ""),
                     turn_id=str(params.get("turn_id") or ""))
        if not all(scope.values()):
            raise ValueError("Missing turn or session")
        note = str(params.get("note") or "").strip()
        if len(note) > 2000:
            raise ValueError("Note too long")
        where = "person_id=:person_id AND session_id=:session_id AND turn_id=:turn_id AND id=:id"
        bind = dict(scope, id=key)
        if key:
            if not path.exists():
                raise ValueError("Mark not found")
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.row_factory = sqlite3.Row
                if action == "mark.save":
                    changed = conn.execute(f"UPDATE marks SET note=:note WHERE {where}", dict(bind, note=note))
                    if not changed.rowcount:
                        raise ValueError("Mark not found")
                    return {"mark": dict(conn.execute(f"SELECT {fields} FROM marks WHERE {where}", bind).fetchone())}
                row = conn.execute(f"SELECT snapshot FROM marks WHERE {where}", bind).fetchone()
                if not row:
                    raise ValueError("Mark not found")
                report, calls = json.loads(zlib.decompress(row["snapshot"]))
        else:
            report = _turn(self._living, scope)
            calls = {}

        if action == "turn":
            return {"report": report}

        def read_call(trace_id):
            record = calls.get(trace_id) if key else store.get(trace_id)
            if not record or any(record.get(k) != v for k, v in scope.items()):
                raise ValueError("Trace unavailable")
            return record

        ids = [model["id"] for model in report["models"]]
        if action == "trace":
            trace_id = params.get("trace_id")
            if trace_id not in ids:
                raise ValueError("Trace unavailable")
            index = ids.index(trace_id)
            record = read_call(trace_id)
            previous = read_call(ids[index - 1]) if index else None
            return {"trace": dict(record, prompt_analysis=analyze_prompt_trace(record, previous))}

        # Capture server records, not client-supplied content. Notes never alter the snapshot.
        calls = {uid: read_call(uid) for uid in ids}
        snapshot = zlib.compress(json.dumps([report, calls], ensure_ascii=False).encode())
        question = next((m["text"][:180] for m in report["messages"] if m["role"] == "user"), "")
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("""CREATE TABLE IF NOT EXISTS marks (
                id TEXT PRIMARY KEY, person_id TEXT NOT NULL, session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL, created_at REAL NOT NULL, note TEXT NOT NULL,
                question TEXT NOT NULL, snapshot BLOB NOT NULL, UNIQUE(person_id,session_id,turn_id)
            )""")
            conn.execute("""INSERT INTO marks VALUES
                (:id,:person_id,:session_id,:turn_id,:created_at,:note,:question,:snapshot)
                ON CONFLICT(person_id,session_id,turn_id) DO UPDATE SET note=excluded.note
            """, dict(scope, id=uuid.uuid4().hex, note=note, created_at=time.time(),
                      question=question, snapshot=snapshot))
            row = conn.execute(f"""SELECT {fields} FROM marks WHERE person_id=:person_id
                                AND session_id=:session_id AND turn_id=:turn_id""", scope).fetchone()
            return {"mark": dict(row)}
