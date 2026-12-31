"""Shared, scoped inputs for factual review and experience reflection."""

from __future__ import annotations

import json
import re
from collections import defaultdict

from ...memory import history
from ...memory.evidence import artifact_snapshot_name, tool_result_excerpt, visible_message_text
from ...memory.sources import VISIBLE_TOOL

# Only completed statements from an active, owned conversation. A group has
# its own owner key; the speaking person's private memories are not included.
_MESSAGES = """
    SELECT m.id,m.user_id,m.session_id,m.role,m.content,m.created_at,
           CASE WHEN s.scope_type='conversation' THEN 'conversation:'||s.scope_id
                ELSE s.scope_id END AS owner
    FROM messages m JOIN conversation_sessions s ON s.session_id=m.session_id
    WHERE s.deleted_at IS NULL AND m.role='user' AND m.created_at<=:cutoff
      AND trim(m.content)<>'' AND s.scope_id<>''
      AND ((s.scope_type='person' AND s.scope_id=m.user_id
            AND s.scope_id NOT IN ('global','system') AND s.scope_id NOT LIKE 'conversation:%')
           OR s.scope_type='conversation')
      AND CASE WHEN json_valid(m.metadata)
               THEN COALESCE(json_extract(m.metadata,'$.status'),'completed')='completed' END
"""


_OPERATION_FIELDS = {
    "action", "operation", "method", "command", "path", "paths", "file", "filename",
    "directory", "workdir", "cwd", "name", "format", "ref", "id", "range", "version",
}
_PRIVATE_ARGUMENT = re.compile(
    r"authorization|bearer\s|cookie|password|passwd|secret|token|api[_-]?key|private[_-]?key"
    r"|://|(?:^|\s)-(?:u|p)\s|(?:sk-|ghp_)[\w-]{16,}|[A-Za-z0-9+/]{160,}", re.I,
)


def _call_preview(raw):
    """Bounded operation and target fields only. Never replay arbitrary bodies or malformed input."""
    from ...llm.trace_store import sanitize_model_payload

    if not isinstance(raw, str) or len(raw) > 16384:
        return None
    try:
        args = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(args, dict):
        return None
    preview = {}
    remaining = 600
    for key, value in args.items():
        if key not in _OPERATION_FIELDS and not key.endswith(("_path", "_id", "_name")):
            continue
        if isinstance(value, list) and all(isinstance(s, str) for s in value):
            value = json.dumps(value, ensure_ascii=False)
        if not isinstance(value, (str, int, float)) or _PRIVATE_ARGUMENT.search(key + " " + str(value)):
            continue
        value = sanitize_model_payload(str(value), key=key)
        if not isinstance(value, str) or len(key) + 8 >= remaining:
            continue
        remaining -= len(key) + 8
        preview[key] = value if len(value) <= remaining else value[:remaining - 1] + "…"
        remaining -= len(preview[key])
    return preview or None


def _work_results(conn, sid, tools, cutoff, limit):
    """Pair a result with its call, never the adjacent message or the whole assistant turn."""
    rows = conn.execute(f"""
        SELECT m.id, m.tool_name, m.content,
               substr(json_extract(c.value,'$.function.arguments'),1,16385) AS arguments
        FROM messages m
        JOIN messages a ON a.session_id=m.session_id AND a.user_id=m.user_id
          AND a.role='assistant' AND a.id<m.id AND a.created_at<=:cutoff
          AND CASE WHEN json_valid(a.metadata) THEN json_extract(a.metadata,'$.turn_id') END
              =json_extract(m.metadata,'$.turn_id')
        JOIN json_each(CASE WHEN json_valid(a.metadata) THEN a.metadata END, '$.tool_calls') c
          ON c.type='object' AND json_extract(c.value,'$.id')=m.tool_call_id
          AND json_extract(c.value,'$.function.name')=m.tool_name
        WHERE m.session_id=:sid AND m.id IN (SELECT value FROM json_each(:tools))
          AND m.role='tool' AND m.created_at<=:cutoff AND m.tool_call_id<>''
          AND m.tool_name NOT IN ('history_read','read_document','read_workspace_asset',
                                  'discover','skill_view')
          AND {VISIBLE_TOOL} AND length(m.content)<=16384
        GROUP BY m.id HAVING count(*)=1
        ORDER BY m.id DESC LIMIT :cap
    """, dict(sid=sid, tools=json.dumps(tools), cutoff=cutoff, cap=limit)).fetchall()
    for result in reversed(rows):
        name = result["tool_name"]
        text, clipped = tool_result_excerpt(result["content"], name, 400)
        if text.strip():
            yield str(result["id"]), name, text, clipped, _call_preview(result["arguments"])


def collect_sources(reviewer, owner, ids, new_ids, cutoff, *, include_work=False):
    """Resolve stored, visible excerpts from these exact turns, never from live paths."""
    db = reviewer.db
    conn = db._get_conn()
    rows = conn.execute(f"""
        SELECT s.*, COALESCE(NULLIF(json_extract(m.metadata,'$.steered_into_turn_id'),''),
                             json_extract(m.metadata,'$.turn_id')) AS turn_id
        FROM ({_MESSAGES}) s JOIN messages m ON m.id=s.id
        WHERE s.owner=:owner AND s.id IN (SELECT value FROM json_each(:ids))
        ORDER BY s.id
    """, dict(cutoff=cutoff, owner=owner.id, ids=json.dumps(ids))).fetchall()
    if len(rows) != len(ids):
        raise ValueError("source scope or visibility changed")
    attachments = defaultdict(list)
    for file in conn.execute("""
        SELECT f.message_id, f.id, f.name FROM source_files f
        JOIN messages m ON m.id=f.message_id AND m.session_id=f.session_id
        WHERE f.kind='attachment' AND f.message_id IN (SELECT value FROM json_each(:ids))
          AND (f.user_id=:owner OR :in_group) AND f.received_at<=:cutoff
        ORDER BY f.id LIMIT 36
    """, dict(ids=json.dumps(ids), owner=owner.id, in_group=owner.id.startswith("conversation:"), cutoff=cutoff)):
        attachments[file["message_id"]].append(dict(ref=f"source:{file['id']}", name=file["name"][:160]))
    sources, links = {}, {}
    turns = set()
    sessions = {}

    def add(key, source, text, link, **details):
        if text.strip():
            sources[key] = dict(ref=key, session=session, source=source, text=text, new=is_new,
                                turn_start=reviewer._format_timestamp(row["created_at"]), **details)
            if source != "person":
                sources[key]["message_id"] = mid
            elif attachments.get(mid):
                sources[key]["attachments"] = attachments[mid]
            links[key] = link

    for row in rows:
        sid, turn, mid = row["session_id"], row["turn_id"], row["id"]
        session = sessions.setdefault(sid, len(sessions) + 1)
        is_new = mid in new_ids
        statement = visible_message_text(row["content"], "user")
        add(f"msg:{mid}", "person", statement[:1600], ("message", str(mid)))
        if len(statement) > 1600 and f"msg:{mid}" in sources:
            sources[f"msg:{mid}"]["truncated"] = True
        if not turn or (sid, turn) in turns:
            continue
        evidence = db.get_turn_evidence(sid, turn, owner.id, include_outputs=True)
        turns.add((sid, turn))
        for link in evidence.get("agent", ()):
            reply = conn.execute("""
                SELECT content FROM messages WHERE id=? AND created_at<=?
            """, (link[1], cutoff)).fetchone()
            if reply:
                add(f"msg:{link[1]}", "agent", visible_message_text(reply[0], "assistant")[:800], link)
        tools = [ref for _, ref in evidence.get("tool_result", ())]
        if tools:
            for ref, excerpt in reviewer._read_observations(sid, tools):
                stamp = db.get_message_created_at(int(ref), sid)
                if stamp is not None and stamp <= cutoff:
                    add(f"tool:{ref}", "tool_result", json.loads(excerpt), ("tool_result", ref))
            if include_work and is_new:
                # Share a single batch allowance across turns. Old stream hints stay context only.
                limit = min(12, 36 // len(new_ids))
                for ref, name, text, clipped, args in _work_results(conn, sid, tools, cutoff, limit):
                    add(f"tool:{ref}", "tool_result", text, ("tool_result", ref),
                        tool=name, arguments=args, truncated=clipped)
        for link in evidence.get("artifact", ())[:3]:
            aid, _, stamp = json.loads(link[1])
            if stamp <= cutoff:
                add(f"artifact:{aid}", "artifact", artifact_snapshot_name(conn, sid, link[1]), link)
    return sources, links


def prior_evidence(reviewer, owner, session_id, missing, cutoff):
    """Bounded read-only originals. Never add these to the review cursor or write scope."""
    conn = reviewer.db._get_conn()
    params = history.access(conn, owner.id, session_id, "", expected_owner=owner.id)
    extra = {}
    # Bound the extra material, not the number of beliefs that can share it.
    for kind in ("message", "tool_result"):
        ids = [mid for tag, mid in missing if tag == kind][:16 - len(extra)]
        if not ids:
            continue
        query = (f"SELECT id, session_id, created_at, content FROM ({_MESSAGES}) WHERE owner=:identity"
                 if kind == "message" else
                 f"SELECT id, session_id, created_at FROM ({history._TOOLS}) WHERE created_at<=:cutoff")
        rows = conn.execute(f"""
            SELECT * FROM ({query}) WHERE id IN (SELECT value FROM json_each(:ids))
        """, dict(params, identity=owner.id, cutoff=cutoff, ids=json.dumps(ids)))
        for row in rows:
            mid = str(row["id"])
            if kind == "message":
                text = visible_message_text(row["content"], "user")
                key, source = f"msg:{mid}", "person"
            else:
                excerpt = next(reviewer._read_observations(row["session_id"], [mid]), None)
                if not excerpt:
                    continue
                text = json.loads(excerpt[1])
                key, source = f"tool:{mid}", "tool_result"
            if text.strip() and len(text) <= 1600:
                extra[(kind, mid)] = dict(ref=key, source=source, text=text,
                    time=reviewer._format_timestamp(row["created_at"]))
    return extra
