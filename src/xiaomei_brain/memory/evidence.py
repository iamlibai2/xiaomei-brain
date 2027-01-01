"""Read only the records linked to a memory, never nearby turns or files."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import PureWindowsPath
from datetime import datetime
from typing import Any

from .scope import MemoryScope
from .sources import VISIBLE_TOOL


MAX_REFS = 8
_MAX_SOURCES = 8
_MAX_TEXT = 1600
_MAX_VERSION_ROWS = 64
_MAX_BELIEFS = 24
_REF = re.compile(r"(m[01]:)?([1-9][0-9]{0,18})")


def resolve_evidence(
    raw: dict[str, Any],
    *,
    evidence_by_turn: dict[str, tuple[tuple[str, str], ...]] | None,
    sources: dict[str, list[tuple[str, str]]] | None = None,
) -> tuple[tuple[str, str], ...]:
    """The model selects sources; only server-resolved references can be stored."""
    requested = raw.get("evidence")
    if "evidence" in raw and (
        not isinstance(requested, list)
        or not all(isinstance(s, str) and s for s in requested)
    ):
        return ()
    if evidence_by_turn is not None:
        turns = raw.get("evidence_turn_ids")
        if not isinstance(turns, list) or not turns or any(
            not isinstance(t, str) or t not in evidence_by_turn for t in turns
        ):
            return ()
        sources = {}
        for turn in dict.fromkeys(turns):
            for speaker, mid in evidence_by_turn[turn]:
                kind = speaker.partition(":")[0] if speaker.startswith(("artifact:", "tool_result:")) else "message"
                sources.setdefault(speaker, []).append((kind, mid))
                sources.setdefault(f"{turn}/{speaker}", []).append((kind, mid))
    if not sources:
        return ()
    if requested is None:
        # Legacy actions: dialogue provenance only, never all tools or files.
        refs = [r for kind in ("person", "agent", "message") for r in sources.get(kind, ())]
    else:
        refs = []
        for selector in requested:
            matches = sources.get(selector, ())
            # A bare output kind is unambiguous only with one candidate.
            if not matches or (selector.rsplit("/", 1)[-1] not in {"person", "agent"} and len(matches) != 1):
                return ()
            refs.extend(matches)
    return tuple(dict.fromkeys(refs))


def quoted_source(refs, texts, quote):
    """A quote can narrow the selected turns, never search outside them."""
    if not isinstance(quote, str) or not quote.strip():
        return None
    matches = {ref for ref in refs if quote.strip() in texts.get(ref, "")}
    return next(iter(matches)) if len(matches) == 1 else None


def link_evidence(raw, statements, observations, evidence_by_turn):
    """Resolve alias/material links through the same batch handles as memories.

    Legacy aliases have only a quote. New links can name several real sources.
    Return the original message IDs, with the quoted row as the audit anchor.
    """
    texts = {**statements, **observations}
    if "evidence_turn_ids" in raw or "evidence" in raw:
        if not raw.get("evidence") or not evidence_by_turn:
            return ()
        refs = resolve_evidence(raw, evidence_by_turn=evidence_by_turn)
        if not refs or any(r not in texts for r in refs):
            return ()
    elif "quote" in raw:
        refs = ()
    else:
        return ()
    if "quote" in raw:
        match = quoted_source(refs or tuple(statements), texts, raw["quote"])
        if not match:
            return ()
        refs = (match, *refs)
    return tuple(dict.fromkeys(int(mid) for _, mid in refs))


def artifact_snapshot_name(conn: sqlite3.Connection, session_id: str, ref: str) -> str:
    """Return only the filename of the exact artifact revision from this session."""
    row = conn.execute(
        """SELECT name FROM artifact_revisions WHERE id=? AND turn_id=? AND updated_at=? AND session_id=?""",
        (*json.loads(ref), session_id),
    ).fetchone()
    return PureWindowsPath(str(row[0] or "")).name[:120] if row else ""


def format_memory_time(item: dict, *, include_formation_fallback=True) -> str:
    """Use the same labels in the review, dialogue and explicit recall."""
    def stamp(value):
        try:
            return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OSError, OverflowError):
            return ""

    labels = []
    for key, label in (("event_time", "发生于"), ("evidence_time", "证据时间")):
        start = stamp(item.get(key))
        end = stamp(item.get(key + "_end"))
        if start:
            labels.append(f"{label} {start}" + (f" 至 {end}" if end and end != start else ""))
    if include_formation_fallback and (formed := stamp(item.get("created_at"))):
        labels.append("形成于 " + formed)
    if not item.get("event_time") and labels:
        labels[-1] += "（发生时间未知）"
    return "；".join(labels) or "发生时间未知"


def memory_ref(memory_id: int | str | None, *, short: bool = False) -> str:
    """Format a database ID for the model and Desktop. Bare IDs historically meant long-term."""
    if not memory_id:
        return ""
    match = _REF.fullmatch(str(memory_id))
    if not match or int(match[2]) >= 2**63:
        return ""
    prefix = match[1] or ("m0:" if short else "m1:")
    return prefix + match[2]


def speaker_name(conn: sqlite3.Connection, owner: MemoryScope, session_id: str,
                 message_id: int | str) -> str:
    """A private speaker's name comes from the author of the cited message, not the model."""
    if owner.kind != "person" or owner.id.startswith("conversation:"):
        return ""
    # Older stand-alone memory databases have no identity directory.
    if conn.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
                       AND name IN ('persons','conversation_sessions')""").fetchone()[0] != 2:
        return ""
    row = conn.execute("""
        SELECT p.display_name FROM messages m
        JOIN conversation_sessions s ON s.session_id=m.session_id
        JOIN persons p ON p.person_id=m.user_id
        WHERE m.id=? AND m.session_id=? AND m.role='user' AND m.user_id=?
          AND s.scope_type='person' AND s.scope_id=m.user_id AND s.deleted_at IS NULL
    """, (message_id, session_id, owner.id)).fetchone()
    return row[0].strip() if row and row[0] != owner.id else ""


def history_owner(conn: sqlite3.Connection, person_id: str, session_id: str) -> str:
    """Only an active, bound conversation can access original records."""
    if not person_id or not session_id or MemoryScope.from_key(person_id).kind != "person":
        return ""
    row = conn.execute(
        "SELECT scope_type, scope_id FROM conversation_sessions "
        "WHERE session_id = ? AND deleted_at IS NULL", (session_id,),
    ).fetchone()
    if row and row[0] == "person" and row[1] == person_id and not person_id.startswith("conversation:"):
        return person_id
    if row and row[0] == "conversation" and row[1]:
        key = f"conversation:{row[1]}"
        if not person_id.startswith("conversation:") or person_id == key:
            return key
    return ""


# Both the summary and every intermediate row must belong to the caller.
# Shared knowledge grants no access to the private turns it was learned from.
# Historical versions remain available only for explicit evidence lookup.
_HISTORY = ("status='historical' AND ((nature='belief' AND state IN ('superseded','corrected'))"
            " OR (nature='event' AND state='corrected'))")
_LONG = f"((status='active' AND (valid_until IS NULL OR valid_until>:now)) OR ({_HISTORY}))"
_SHORT = _LONG
_SHORT_RECORDS = f"""
        SELECT value AS ref, 'short_term' AS layer, s.id
        FROM json_each(:refs) JOIN memories0 s ON s.id = substr(value, 4)
        WHERE value LIKE 'm0:%' AND s.scope_type = 'person' AND s.scope_id = :owner
          AND {_SHORT}
"""
_LONG_RECORDS = f"""
        SELECT value AS ref, 'long_term' AS layer, m.id
        FROM json_each(:refs) JOIN memories m ON m.id = substr(value, 4)
        WHERE value LIKE 'm1:%' AND m.scope_type = 'person' AND m.scope_id = :owner AND {_LONG}
        UNION ALL
        SELECT value, 'short_term', s.id
        FROM json_each(:refs) JOIN (SELECT * FROM memories WHERE {_LONG}) m ON m.id = substr(value, 4)
        JOIN memory_evidence_links p ON p.memory_layer = 'long_term' AND p.memory_id = m.id
        JOIN memories0 s ON s.id = p.evidence_id AND s.consolidated_memory_id = m.id
        WHERE value LIKE 'm1:%' AND m.scope_type = 'person' AND m.scope_id = :owner
          AND p.evidence_type = 'short_term_memory' AND s.status = 'consolidated'
          AND CAST(s.id AS TEXT) = p.evidence_id
          AND s.scope_type = m.scope_type AND s.scope_id = m.scope_id
"""
_LINK_QUERY = """
    SELECT r.ref, e.evidence_type, e.evidence_id, e.id AS link_id,
           CASE WHEN e.evidence_type = 'artifact' AND json_valid(e.evidence_id)
                THEN e.evidence_id END AS revision
    FROM ({records}) r JOIN memory_evidence_links e ON e.memory_layer = r.layer AND e.memory_id = r.id
    WHERE e.evidence_type IN ('message', 'context_message', 'tool_result', 'artifact')
"""
_LINKS = _LINK_QUERY.format(records=_SHORT_RECORDS + " UNION ALL " + _LONG_RECORDS)

# Artifacts can be overwritten. Match the precise row, turn and revision.
_SOURCE_JOINS = f"""
    LEFT JOIN messages m ON l.evidence_type IN ('message','context_message','tool_result')
        AND m.id = l.evidence_id AND CAST(m.id AS TEXT) = l.evidence_id
    LEFT JOIN artifact_revisions a ON l.evidence_type = 'artifact'
        AND json_array_length(l.revision) = 3
        AND a.id = json_extract(l.revision, '$[0]')
        AND a.turn_id = json_extract(l.revision, '$[1]') AND a.turn_id <> ''
        AND a.updated_at = json_extract(l.revision, '$[2]')
    JOIN conversation_sessions s ON s.session_id = COALESCE(m.session_id, a.session_id)
    WHERE s.deleted_at IS NULL AND (
        (s.scope_type = 'person' AND s.scope_id = :owner
            AND COALESCE(m.user_id, a.user_id) = :owner AND :group = 0)
        OR (s.scope_type = 'conversation' AND 'conversation:' || s.scope_id = :owner AND :group = 1)
    ) AND (
        a.id IS NOT NULL OR (
            trim(m.content, char(9,10,13,32)) <> '' AND (
                (l.evidence_type='context_message' AND m.role='user') OR
                (l.evidence_type = 'message' AND (
                    m.role = 'user' OR (m.role = 'assistant' AND CASE WHEN json_valid(m.metadata)
                        THEN COALESCE(json_array_length(m.metadata, '$.tool_calls'), 0) = 0 END)
                ))
                OR (l.evidence_type = 'tool_result' AND m.role = 'tool' AND {VISIBLE_TOOL})
            )
        )
    )
"""
_SOURCES = f"FROM ({_LINKS}) l {_SOURCE_JOINS}"
_SHORT_SOURCES = f"FROM ({_LINK_QUERY.format(records=_SHORT_RECORDS)}) l {_SOURCE_JOINS}"


def _sources_for(refs):
    # A new Agent may have direct short-term evidence before its long-term store exists.
    return _SHORT_SOURCES if all(ref.startswith("m0:") for ref in refs) else _SOURCES


_STATEMENT = """
    l.evidence_type='message' AND m.role='user'
    AND CASE WHEN json_valid(m.metadata)
        THEN COALESCE(json_extract(m.metadata,'$.status'),'completed')='completed' END
"""
_DOCUMENT = """
    l.evidence_type='tool_result'
    AND m.tool_name IN ('read_document','history_read','read_workspace_asset')
    AND CASE WHEN json_valid(m.content) THEN
        coalesce(json_extract(m.content,'$.error'),'') IN ('',0)
        AND coalesce(json_extract(m.content,'$.success'),1) <> 0
        AND (m.tool_name <> 'history_read' OR
             json_extract(m.content,'$.source') IN ('resource','artifact','attachment'))
    END
"""


def statement_backed_refs(conn, owner: MemoryScope, refs, cutoff) -> set[str]:
    """Direct, completed statements only, including evidence retained on promotion."""
    if not refs or owner.kind != "person":
        return set()
    rows = conn.execute(f"""
        SELECT DISTINCT l.ref {_sources_for(refs)}
        AND {_STATEMENT} AND m.created_at<=:cutoff
    """, dict(owner=owner.id, group=owner.id.startswith("conversation:"), now=time.time(),
              cutoff=cutoff, refs=json.dumps(list(refs))))
    return {r[0] for r in rows}


def document_backed_refs(conn, owner: MemoryScope, refs, now) -> set[str]:
    """Verify direct document citations, including those retained after promotion."""
    if not refs or owner.kind != "person":
        return set()
    rows = conn.execute(f"""
        SELECT DISTINCT l.ref {_sources_for(refs)}
        AND {_DOCUMENT} AND m.created_at<=:now
    """, dict(owner=owner.id, group=owner.id.startswith("conversation:"), now=now,
              refs=json.dumps(list(refs))))
    return {r[0] for r in rows}


def subject_readings(conn, owner: MemoryScope, ids, now):
    """Direct readings behind live beliefs. Follow promotion, never infer file ownership."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('memories0','memories')"
    )}
    if not ids or owner.kind != "person" or "memories0" not in tables:
        return []
    tiers = [("memories0", "m0")]
    if "memories" in tables:
        tiers.append(("memories", "m1"))
    queries = [f"""
        SELECT ms.subject_id, '{prefix}:'||m.id, m.basis, m.aspect
        FROM json_each(:ids) i JOIN memory_subjects ms ON ms.subject_id=i.value
        JOIN {table} m ON m.memory_uid=ms.memory_uid
        WHERE ms.retired_at IS NULL AND COALESCE(ms.role,'primary')='primary'
          AND m.scope_type='person' AND m.scope_id=:owner AND m.nature='belief'
          AND m.status='active' AND m.state='current' AND m.basis IS NOT 'calculated'
          AND (m.valid_from IS NULL OR m.valid_from<=:now)
          AND (m.valid_until IS NULL OR m.valid_until>:now)
    """ for table, prefix in tiers]
    params = dict(ids=json.dumps(list(ids)), owner=owner.id, now=now,
                  group=owner.id.startswith("conversation:"))
    by_ref = {ref: dict(sid=sid, memory_ref=ref, basis=basis, aspect=aspect)
              for sid, ref, basis, aspect in conn.execute(" UNION ALL ".join(queries), params)}
    if not by_ref:
        return []
    rows = conn.execute(f"""
        SELECT l.ref,m.id,
               CASE WHEN m.tool_name='history_read' THEN json_extract(m.content,'$.ref')
                    ELSE json_extract(m.content,'$.attachment_id') END
        {_sources_for(by_ref)}
        AND {_DOCUMENT} AND m.tool_name IN ('read_document','history_read')
        AND m.created_at<=:now
    """, dict(params, refs=json.dumps(list(by_ref))))
    return [dict(by_ref[ref], mid=mid, file_key=key)
            for ref, mid, key in rows if isinstance(key, str) and key]


def inference_backed_refs(conn, owner: MemoryScope, refs, now) -> set[str]:
    """Require all cited premises, not just one surviving message or document."""
    if not refs or owner.kind != "person":
        return set()
    links = _LINK_QUERY.format(records=_SHORT_RECORDS) if all(
        ref.startswith("m0:") for ref in refs) else _LINKS
    rows = conn.execute(f"""
        WITH cited AS ({links}), visible AS (
            SELECT l.ref,l.link_id,(({_STATEMENT}) OR ({_DOCUMENT})) AS direct
            FROM cited l {_SOURCE_JOINS}
            AND COALESCE(m.created_at,a.updated_at)<=:now
            AND (({_STATEMENT}) OR ({_DOCUMENT}) OR l.evidence_type='context_message'
                 OR m.role='assistant' OR a.id IS NOT NULL)
        )
        SELECT ref FROM visible GROUP BY ref
        HAVING COUNT(*)=(SELECT COUNT(*) FROM cited WHERE cited.ref=visible.ref)
           AND MAX(direct)
    """, dict(owner=owner.id, group=owner.id.startswith("conversation:"), now=now,
              refs=json.dumps(list(refs))))
    return {r[0] for r in rows}


def review_premises(conn, owner: MemoryScope, refs, candidates):
    """Resolve shown memories to originals, not another copy of a summary."""
    if not refs or any(candidates.get(r, {}).get("nature") not in ("event", "belief")
                       for r in refs):
        return ()
    now = time.time()
    if inference_backed_refs(conn, owner, refs, now) != set(refs):
        return ()
    return conn.execute(f"""
        SELECT DISTINCT l.evidence_type,l.evidence_id,COALESCE(m.created_at,a.updated_at) AS stamp
        {_sources_for(refs)}
        ORDER BY stamp,l.evidence_type,l.evidence_id
    """, dict(owner=owner.id, group=owner.id.startswith("conversation:"), now=now,
              refs=json.dumps(refs))).fetchall()


def shared_messages(conn, owner, refs, now):
    """Only direct evidence, not turns cited to resolve a reference."""
    if not refs:
        return []
    rows = conn.execute(f"""
        SELECT DISTINCT evidence_id FROM ({_LINKS})
        WHERE evidence_type='message' ORDER BY CAST(evidence_id AS INTEGER) DESC LIMIT 16
    """, dict(refs=json.dumps(refs), owner=owner.id, now=now))
    return [r[0] for r in rows]


def memories_from_messages(conn, owner, ids, *, kind="message"):
    """Reverse direct citations. A promoted memory keeps its original short links.

    Return historical IDs too: they prevent treating a retracted statement as
    unprocessed. Only live beliefs can be expanded by the recall window.
    """
    return conn.execute("""
        WITH requested(mid) AS (SELECT CAST(value AS TEXT) FROM json_each(:ids))
        SELECT i.mid, 'm0', m.id FROM requested i
        JOIN memory_evidence_links l ON l.memory_layer='short_term'
            AND l.evidence_type=:kind AND l.evidence_id=i.mid
        JOIN memories0 m ON m.id=l.memory_id AND m.scope_type='person' AND m.scope_id=:owner
        UNION
        SELECT i.mid, 'm1', m.id FROM requested i
        JOIN memory_evidence_links l ON l.memory_layer='long_term'
            AND l.evidence_type=:kind AND l.evidence_id=i.mid
        JOIN memories m ON m.id=l.memory_id AND m.scope_type='person' AND m.scope_id=:owner
        UNION
        SELECT i.mid, 'm1', p.memory_id FROM requested i
        JOIN memory_evidence_links l ON l.memory_layer='short_term'
            AND l.evidence_type=:kind AND l.evidence_id=i.mid
        JOIN memories0 s ON s.id=l.memory_id AND s.status='consolidated'
            AND s.scope_type='person' AND s.scope_id=:owner
        JOIN memory_evidence_links p ON p.memory_layer='long_term'
            AND p.evidence_type='short_term_memory' AND p.evidence_id=CAST(s.id AS TEXT)
            AND p.memory_id=s.consolidated_memory_id
        JOIN memories m ON m.id=p.memory_id AND m.scope_type=s.scope_type AND m.scope_id=s.scope_id
    """, dict(ids=json.dumps(list(ids)), owner=owner.id, kind=kind))


def episode_sources(conn, owner: MemoryScope, ref: str) -> list[sqlite3.Row]:
    """Direct and contextual citations of an already scoped episode, including promotion."""
    layer, mid = ("short_term" if ref.startswith("m0:") else "long_term"), int(ref[3:])
    return conn.execute("""
        WITH sources(layer,mid) AS (
            SELECT ?, ?
            UNION ALL
            SELECT 'short_term', s.id FROM memory_evidence_links p
            JOIN memories0 s ON s.id=p.evidence_id AND s.consolidated_memory_id=p.memory_id
            WHERE p.memory_layer=? AND p.memory_layer='long_term' AND p.memory_id=?
              AND p.evidence_type='short_term_memory' AND s.status='consolidated'
              AND s.scope_type=? AND s.scope_id=?
        )
        SELECT DISTINCT e.evidence_type, e.evidence_id
        FROM sources s JOIN memory_evidence_links e ON e.memory_layer=s.layer AND e.memory_id=s.mid
        WHERE e.evidence_type!='short_term_memory'
    """, (layer, mid, layer, mid, *owner)).fetchall()


def prior_statements(conn, owner: MemoryScope, refs: list[str], before: int) -> dict[str, dict]:
    """Only unique, authorised original statements behind selected prior episodes."""
    if not refs or owner.kind != "person" or conn.execute("""
        SELECT COUNT(*) FROM sqlite_master WHERE type='table'
        AND name IN ('memories','artifacts','conversation_sessions')
    """).fetchone()[0] != 3:
        return {}
    rows = conn.execute(f"""
        SELECT l.ref,m.id,m.session_id,m.content,m.created_at {_SOURCES}
          AND l.evidence_type='message' AND m.role='user' AND m.id<:before
        GROUP BY l.ref HAVING COUNT(DISTINCT m.id)=1
        ORDER BY m.id DESC
    """, dict(owner=owner.id, group=owner.id.startswith("conversation:"), now=time.time(),
              refs=json.dumps(refs), before=before))
    return {r["ref"]: dict(r) for r in rows}


_INTERNAL = re.compile(r"<(think|memory)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.I | re.S)


def visible_message_text(content: str, role: str) -> str:
    """Shared projection for conversation history and linked message evidence."""
    from ..llm.trace_store import sanitize_model_payload

    if role == "assistant":
        content = _INTERNAL.sub("", content)
    value = sanitize_model_payload(content)
    return value if isinstance(value, str) else "[二进制内容已省略]"


def _printed_rows(text: str, limit: int) -> str:
    """Only complete, bounded lists printed one per line, never the trailing log."""
    from ast import literal_eval
    from ..llm.trace_store import sanitize_model_payload

    rows = []
    remaining = limit
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if not line.startswith("[") or not line.endswith("]") or len(line) > 4096:
            break
        try:
            row = literal_eval(line)
            if not isinstance(row, list):
                break
            clean = json.dumps(sanitize_model_payload(row), ensure_ascii=False)
        except (SyntaxError, ValueError, TypeError, RecursionError, OverflowError):
            break
        rows.append(clean)
        remaining -= len(clean) + 1
        if remaining <= 0:
            break
    return "\n".join(rows)[:limit]


def tool_result_excerpt(content: str, tool_name: str, limit: int) -> tuple[str, bool]:
    """Project the same quotable output for reflection and subsequent evidence lookup."""
    from ..llm.trace_store import sanitize_model_payload

    if content.lstrip().startswith(("{", "[")):
        try:
            data = json.loads(content)
            if tool_name == "history_read" and isinstance(data, dict):
                # Identifications may have been withdrawn since this read.
                data.pop("subjects", None)
            if tool_name == "present_artifacts" and isinstance(data, dict):
                data = {k: data[k] for k in ("delivered", "count", "message", "error") if k in data}
            text = json.dumps(sanitize_model_payload(data), ensure_ascii=False)
        except (ValueError, RecursionError):
            # A command may print several separate rows. Never show raw broken JSON.
            return (_printed_rows(content, limit) if tool_name != "present_artifacts" else ""), True
    else:
        text = visible_message_text(content, "tool")
    return text[:limit], len(text) > limit


def _excerpt(content: str, role: str, tool_name: str, limit: int) -> tuple[str, bool]:
    if role == "tool":
        text, clipped = tool_result_excerpt(content, tool_name, limit)
        if not text and clipped:
            return "工具结果非完整 JSON，未展开。", True
        return text, clipped
    text = visible_message_text(content, role)
    return text[:limit], len(text) > limit


def _project(row: sqlite3.Row, *, group: bool, person_id: str, limit: int) -> dict | None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["stamp"]))
    if row["evidence_type"] == "artifact":
        item = {"source": "artifact", "name": row["name"], "updated_at": stamp,
                "artifact_id": row["artifact_id"]}
        if row["source_id"]:
            item["ref"] = f"source:{row['source_id']}"
        return item
    role = row["role"]
    source = {"user": "person", "assistant": "agent", "tool": "tool_result"}[role]
    text, clipped = _excerpt(row["content"], role, row["tool_name"], limit)
    if not text.strip():
        return None
    prefix = "tool" if role == "tool" else "msg"
    item = {"source": source, "time": stamp, "text": text, "ref": f"{prefix}:{row['mid']}"}
    if row["evidence_type"] == "context_message":
        item["purpose"] = "指代依据，非本次告知"
    if clipped:
        item["truncated"] = True
    if source == "tool_result":
        item["tool"] = row["tool_name"]
    if source == "person":
        if group:
            item["speaker"] = "当前发言人" if row["user_id"] == person_id else "群内其他发言人"
        else:
            name = (row["speaker_name"] or "").strip()
            item["speaker"] = name if name and name != row["user_id"] else "当前发言人"
    return item


def read_evidence(conn: sqlite3.Connection, person_id: str, session_id: str, refs: list[str]) -> dict:
    """Bounded lookup by memory ID. Missing and inaccessible refs look identical."""
    if not isinstance(refs, list) or not 1 <= len(refs) <= MAX_REFS:
        return {"error": f"refs 应为记忆编号数组，一次可查 1 至 {MAX_REFS} 条。"}
    results = {}
    for raw in refs:
        ref = memory_ref(raw) if isinstance(raw, str) else ""
        if not ref:
            return {"error": 'refs 请原样使用记忆编号，例如 ["m0:10","m1:5"]。'}
        results[ref] = {"ref": ref, "sources": []}
    owner = history_owner(conn, person_id, session_id)
    if owner:
        params = dict(owner=owner, group=owner.startswith("conversation:"), now=time.time(),
                      refs=json.dumps(list(results)))
        _collect(conn, params, person_id, results)
        _collect_changes(conn, params, results)
    for item in results.values():
        if not item["sources"]:
            item["note"] = "未找到可回查的原始证据，不能据此确认原话。"
    response = {"memories": list(results.values())}
    if owner:
        ids = {int(s["ref"][4:]) for item in results.values() for s in item["sources"]
               if s["source"] == "person" and "purpose" not in s}
        tools = {int(s["ref"][5:]) for item in results.values() for s in item["sources"]
                 if s["source"] == "tool_result"}
        evolution = statement_evolution(conn, MemoryScope.from_key(owner), ids,
                                        params["now"], person_id=person_id, tool_ids=tools)
        if evolution:
            response["evolution"] = evolution
    return response


_VERSIONS = f"""
    SELECT id, 'm0:' || id AS ref, memory_uid AS uid, state, basis, nature, content, aspect
    FROM memories0 WHERE scope_type='person' AND scope_id=:owner
      AND nature IN ('belief','event') AND {_SHORT}
    UNION ALL
    SELECT id, 'm1:' || id, memory_uid, state, basis, nature, content, aspect
    FROM memories WHERE scope_type='person' AND scope_id=:owner
      AND nature IN ('belief','event') AND {_LONG}
"""


def _statement_versions(conn, owner, ids, now, tool_ids):
    """Seed from every belief citing the statement, including historical ones.

    Follow only recorded forward revisions. A shared message does not make
    two claims equivalent, nor does it grant access to a different owner.
    """
    seeds = [(int(mid), f"{tier}:{key}") for mid, tier, key in
             memories_from_messages(conn, owner, ids)]
    if tool_ids:
        seeds.extend((int(mid), f"{tier}:{key}") for mid, tier, key in
                     memories_from_messages(conn, owner, tool_ids, kind="tool_result"))
    if not seeds:
        return []
    return conn.execute(f"""
        WITH RECURSIVE versions AS NOT MATERIALIZED ({_VERSIONS}),
        roots AS (
            SELECT json_extract(i.value,'$[0]') AS mid, v.uid
            FROM json_each(:seeds) i JOIN versions v
              ON v.id=substr(json_extract(i.value,'$[1]'),4)
             AND v.ref=json_extract(i.value,'$[1]')
            WHERE v.nature='belief' AND v.basis IS NOT 'calculated'
        ), walk(uid) AS (
            SELECT uid FROM roots
            UNION
            SELECT n.uid FROM walk w JOIN memory_links l ON l.target_uid=w.uid
            JOIN versions n ON n.uid=l.source_uid
            WHERE l.relation IN ('corrects','supersedes')
              AND n.nature='belief' AND n.basis IS NOT 'calculated'
        )
        SELECT v.ref,v.state,v.basis,v.aspect,v.content,r.mid,p.ref AS previous,l.relation
        FROM walk w JOIN versions v ON v.uid=w.uid
        LEFT JOIN roots r ON r.uid=v.uid
        LEFT JOIN memory_links l ON l.source_uid=v.uid
          AND l.relation IN ('corrects','supersedes') AND l.target_uid IN (SELECT uid FROM walk)
        LEFT JOIN versions p ON p.uid=l.target_uid
        ORDER BY l.relation IS NULL AND v.state NOT IN ('corrected','superseded'),
                 r.mid, v.ref
        LIMIT {_MAX_VERSION_ROWS + 1}
    """, dict(owner=owner.id, now=now, seeds=json.dumps(seeds))).fetchall()


def statement_evolution(conn, owner: MemoryScope, ids, now, *, person_id="", tool_ids=()) -> dict:
    """A read-only projection for already visible original statements.

    Verify each later statement separately. Do not turn a deleted source,
    a pointer used for pronoun resolution or a reply into new evidence.
    """
    if (not ids and not tool_ids) or owner.kind != "person":
        return {}
    rows = _statement_versions(conn, owner, ids, now, tool_ids)
    if not rows:
        return {}
    partial = len(rows) > _MAX_VERSION_ROWS
    rows = rows[:_MAX_VERSION_ROWS]
    refs = list(dict.fromkeys(r["ref"] for r in rows))
    group = owner.id.startswith("conversation:")
    sources = conn.execute(f"""
        SELECT l.ref,m.id AS mid,m.user_id,m.role,m.tool_name,m.created_at AS stamp,
               substr(m.content,1,16384) AS content,l.evidence_type,
               (SELECT display_name FROM persons WHERE person_id=m.user_id) AS speaker_name
        {_SOURCES} AND m.created_at<=:now AND (
            (l.evidence_type='message' AND m.role='user' AND CASE WHEN json_valid(m.metadata)
                THEN COALESCE(json_extract(m.metadata,'$.status'),'completed')='completed' END)
            OR (l.evidence_type='tool_result' AND m.role='tool'
                AND m.tool_name IN ('read_document','history_read','read_workspace_asset'))
        )
        GROUP BY l.ref,m.id ORDER BY m.id DESC
    """, dict(owner=owner.id, group=group, now=now, refs=json.dumps(refs)))
    by_ref = {}
    for source in sources:
        by_ref.setdefault(source["ref"], {})[source["mid"]] = source

    beliefs, later = {}, {}
    for row in rows:
        ref, mid = row["ref"], row["mid"]
        visible = by_ref.get(ref, {})
        if not visible or (mid is not None and mid not in visible):
            continue
        if ref not in beliefs:
            if len(beliefs) >= _MAX_BELIEFS:
                partial = True
                break
            text = visible_message_text(row["content"], "user")
            beliefs[ref] = dict(state=row["state"], basis=row["basis"], aspect=row["aspect"],
                                content=text[:300], sources=[])
            partial |= len(text) > 300
        item = beliefs[ref]
        if row["previous"] in by_ref:
            item.setdefault("replaces", {})[row["previous"]] = row["relation"]
        if mid is not None:
            prefix = "tool" if visible[mid]["role"] == "tool" else "msg"
            key = f"{prefix}:{mid}"
            if key not in item["sources"]:
                item["sources"].append(key)
        elif not item["sources"]:
            source = next(iter(visible.values()))
            prefix = "tool" if source["role"] == "tool" else "msg"
            key = f"{prefix}:{source['mid']}"
            item["sources"].append(key)
            if key not in later and source["mid"] not in ids and source["mid"] not in tool_ids:
                if len(later) >= _MAX_SOURCES:
                    partial = True
                    continue
                entry = _project(source, group=group, person_id=person_id, limit=600)
                if entry:
                    later[key] = entry
    if not beliefs:
        return {}
    result = {"beliefs": beliefs}
    if later:
        result["later_statements"] = list(later.values())
    if partial:
        result["truncated"] = True
    return result


def _collect_changes(conn: sqlite3.Connection, params: dict, results: dict) -> None:
    """One hop, by stable identity. Return references, never copy a related message."""
    rows = conn.execute(f"""
        WITH versions AS NOT MATERIALIZED ({_VERSIONS})
        SELECT v.ref, v.nature, v.state, v.basis, l.relation, l.reason, n.ref AS other, v.uid=l.source_uid AS is_new
        FROM json_each(:refs) q JOIN versions v ON v.id=substr(q.value,4) AND v.ref=q.value
        LEFT JOIN memory_links l ON (l.source_uid=v.uid OR l.target_uid=v.uid)
             AND l.relation IN ('supersedes','corrects','conflicts')
        LEFT JOIN versions n ON n.uid=CASE WHEN v.uid=l.source_uid THEN l.target_uid ELSE l.source_uid END
        WHERE v.nature='belief' OR (l.relation='corrects' AND n.nature='event')
        ORDER BY l.created_at DESC
    """, params)
    for row in rows:
        item = results[row["ref"]]
        if not item["sources"]:
            continue
        item["state"] = row["state"] or "active"
        if row["basis"] == "inferred":
            item["basis"] = "inferred"
            item["note"] = "这是推断；所列原始资料是推断依据，不等于直接确认了结论。"
        if row["nature"] == "event" and row["state"] == "corrected":
            item["note"] = "历史经历，原概括有误，已按当时证据校正。"
        elif row["state"] in ("superseded", "corrected"):
            item["note"] = "历史认知，已被替代或纠正，不能当作当前事实。"
        elif row["basis"] == "calculated":
            item["state"] = "historical"
            item["note"] = "历史计算，仅供回查；回答现状时需按有效依据重算。"
        if row["other"] and len(item.get("changes", [])) < MAX_REFS:
            side = "old" if row["is_new"] else "new"
            change = {"relation": row["relation"], side: row["other"]}
            if row["reason"]:
                change["reason"] = row["reason"]
            item.setdefault("changes", []).append(change)


def _collect(conn: sqlite3.Connection, params: dict, person_id: str, results: dict) -> None:
    # Rank identifiers first: don't sort/copy potentially large tool outputs.
    rows = conn.execute(f"""
        SELECT r.*, m.user_id, m.role, m.tool_name, substr(m.content,1,16384) AS content,
               a.name, a.artifact_id, a.source_id, p.display_name AS speaker_name
        FROM (
            SELECT l.ref, l.evidence_type, m.id AS mid, a.id AS aid,
                   COALESCE(m.created_at, a.updated_at) AS stamp,
                   row_number() OVER (
                       PARTITION BY l.ref ORDER BY COALESCE(m.created_at, a.updated_at) DESC,
                       MAX(l.link_id) DESC
                   ) AS n
            {_SOURCES}
            GROUP BY l.ref, l.evidence_type, l.evidence_id
        ) r LEFT JOIN messages m ON m.id = r.mid
        LEFT JOIN artifact_revisions a ON a.id = r.aid AND a.updated_at = r.stamp
        LEFT JOIN persons p ON :group=0 AND m.role='user' AND p.person_id=m.user_id
        WHERE r.n <= :limit ORDER BY r.n
    """, {**params, "limit": _MAX_SOURCES + 1})
    remaining = {ref: 12000 // len(results) for ref in results}
    for row in rows:
        ref = row["ref"]
        result = results[ref]
        if row["n"] > _MAX_SOURCES or remaining[ref] <= 0:
            result["truncated"] = True
            continue
        entry = _project(row, group=params["group"], person_id=person_id,
                         limit=min(_MAX_TEXT, remaining[ref]))
        if entry:
            if row["role"] == "user":
                files = conn.execute("""
                    SELECT id,name FROM source_files WHERE message_id=? AND kind='attachment'
                    ORDER BY id LIMIT 12
                """, (row["mid"],)).fetchall()
                if files:
                    entry["attachments"] = [{"ref": f"source:{f['id']}", "name": f["name"]}
                                            for f in files]
            remaining[ref] -= len(entry.get("text", ""))
            result["sources"].append(entry)
