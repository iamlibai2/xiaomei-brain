"""Read-only projections for the two turn views. Never infer a citation from prose."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import PureWindowsPath
import sqlite3

from xiaomei_brain.memory import history
from xiaomei_brain.memory.evidence import memory_ref


def _items(value):
    return (v for v in value if isinstance(v, dict)) if isinstance(value, list) else ()


def _result(step):
    if step.get("status") not in {"recorded", "completed"}:
        return {}
    try:
        result = json.loads(step["text"])
    except (ValueError, TypeError, RecursionError):
        return {}
    if isinstance(result, dict) and not result.get("error") and result.get("success") is not False:
        return result
    return {}


def _name(value):
    return PureWindowsPath(value).name[:320] if isinstance(value, str) else ""


def _read_refs(tool, data):
    # A history hit, file header, previous/next link or attachment name is not a read.
    if tool == "history_read":
        doc = data.get("document")
        if data.get("interpretation") or data.get("text") or (
            isinstance(doc, dict) and doc.get("content") and not doc.get("error")
        ):
            yield data, None
    elif tool == "memory_evidence":
        for memory in _items(data.get("memories")):
            for source in _items(memory.get("sources")):
                if source.get("text"):
                    yield source, memory


def _visible_reads(conn, params, pending):
    kinds = dict(msg="message", group="group_message", tool="tool_result", source="source_file")
    links = set()
    for ref in pending:
        prefix, _, key = ref.partition(":")
        if prefix in kinds and key.isdecimal() and len(key) <= 19:
            links.add((kinds[prefix], key))
    visible = set(history.visible_originals(conn, params, links, 2**63 - 1).values())
    return [pending[ref] for ref in pending if ref in visible]


def _document_ref(conn, scope, attachment, before):
    """The attachment may originate in an earlier turn of this same session."""
    if not isinstance(attachment, str) or not attachment:
        return ""
    rows = conn.execute("""
        SELECT f.id, m.metadata FROM source_files f JOIN messages m ON m.id=f.message_id
        WHERE f.session_id=:session_id AND f.user_id=:person_id AND f.kind='attachment'
          AND f.attachment_id=:attachment AND m.id<:before AND m.role='user'
          AND m.session_id=:session_id AND m.user_id=:person_id AND json_valid(m.metadata)
        LIMIT 2
    """, dict(scope, attachment=attachment, before=before)).fetchall()
    if len(rows) != 1:
        return ""
    row, = rows
    # A reference to an editable output may have read its current contents
    # rather than the ingress snapshot. Its exact version is unknown.
    metadata = json.loads(row["metadata"])
    if any(item.get("source_artifact") for item in _items(metadata.get("attachments"))
           if item.get("id") == attachment):
        return ""
    return f"source:{row['id']}"


def work_report(db, scope, messages):
    """Project only observed actions for this identity, session and turn."""
    if db is None:
        return None
    conn = db._get_conn()
    try:
        params = history.access(conn, scope["person_id"], scope["session_id"], "")
    except (ValueError, sqlite3.OperationalError):
        return None  # No active owner binding in older databases.
    files = []
    inputs = [m["id"] for m in messages if m["role"] == "user"]
    rows = conn.execute("""
        SELECT id, kind, name, presented, previous_id, digest IS NOT NULL AS archived
        FROM source_files WHERE session_id=:session_id AND user_id=:person_id AND
            (turn_id=:turn_id OR message_id IN (SELECT value FROM json_each(:inputs))) ORDER BY id
    """, dict(scope, inputs=json.dumps(inputs)))
    for row in rows:
        files.append(dict(ref=f"source:{row['id']}", name=_name(row["name"]), kind=row["kind"],
                          presented=bool(row["presented"]), archived=bool(row["archived"]),
                          revision=bool(row["previous_id"])))
    receipts = []
    if params["scope"] == "person" and history.has_receipts(conn):
        rows = conn.execute("""
            SELECT delivery_status, delivered_at FROM agent_activity_runs
            WHERE person_id=:person_id AND origin_session_id=:session_id AND origin_turn_id=:turn_id
              AND scope_type IN ('person', 'session') AND delivery_status IN ('delivered', 'not_delivered')
            ORDER BY updated_at
        """, scope)
        receipts = [dict(status=row[0], time=row[1]) for row in rows]

    pending, reads, checks = {}, [], []
    unresolved = set()
    for step in messages:
        tool = step.get("name")
        if step["role"] != "tool" or tool not in {
            "history_read", "memory_evidence", "read_document", "write_document"
        }:
            continue
        result = _result(step)
        for source, memory in _read_refs(tool, result):
            ref = source.get("ref")
            if isinstance(ref, str) and len(ref) < 40:
                entry = pending.setdefault(ref, dict(
                    ref=ref, name=_name(source.get("name")), kind=source.get("source"),
                    memories=[], times=0,
                ))
                key = memory.get("ref") if memory else ""
                if isinstance(key, str) and key and memory_ref(key) == key:
                    if key not in entry["memories"]:
                        entry["memories"].append(key)
                    if memory.get("state") == "pending":
                        unresolved.add(key)
                entry["times"] += 1
        if tool == "read_document" and result.get("content"):
            attachment = result.get("attachment_id")
            section = result.get("current_section")
            reads.append(dict(name=_name(result.get("name")), kind="document",
                              ref=_document_ref(conn, scope, attachment, step["id"]),
                              section=section if isinstance(section, str) else "", times=1))
        if tool == "write_document":
            validation = result.get("validation")
            if isinstance(validation, dict) and type(validation.get("valid")) is bool:
                checks.append(dict(name=_name(result.get("output_name")), valid=validation["valid"]))
    if pending:
        reads.extend(_visible_reads(conn, params, pending))
    visible = {ref for read in reads for ref in read.get("memories", [])}
    return dict(files=files, reads=reads, checks=checks, receipts=receipts,
                unresolved=sorted(unresolved & visible))


def concurrent_usage(store, scope, messages):
    """Completion stamps are local; infer only overlaps with this person's other calls."""
    if store is None:
        return None
    start = next((m["time"] for m in messages if m["role"] == "user"), None)
    end = next((m["time"] for m in reversed(messages) if m["role"] == "assistant"), None)
    if not start or not end or start >= end:
        return None
    with closing(store._connect()) as conn:
        rows = conn.execute("""
            SELECT category, created_at, latency_ms FROM llm_usage
            WHERE person_id=:person_id AND NOT (turn_id=:turn_id AND session_id=:session_id)
              AND created_at>:start AND created_at-latency_ms/1000.0<:end AND latency_ms>0
            ORDER BY created_at LIMIT 51
        """, dict(scope, start=start, end=end))
        return [dict(category=r[0], end=r[1], duration_ms=r[2]) for r in rows]
