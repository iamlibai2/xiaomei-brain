"""Shared, scoped inputs for factual review and experience reflection."""

from __future__ import annotations

import json
from collections import defaultdict

from ...memory.evidence import artifact_snapshot_name, visible_message_text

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


def collect_sources(reviewer, owner, ids, new_ids, cutoff):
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

    def add(key, source, text, link):
        if text.strip():
            sources[key] = dict(ref=key, session=session, source=source, text=text, new=is_new,
                                turn_start=reviewer._format_timestamp(row["created_at"]))
            if source != "person":
                sources[key]["message_id"] = mid
            elif attachments.get(mid):
                sources[key]["attachments"] = attachments[mid]
            links[key] = link

    for row in rows:
        sid, turn, mid = row["session_id"], row["turn_id"], row["id"]
        session = sessions.setdefault(sid, len(sessions) + 1)
        is_new = mid in new_ids
        add(f"msg:{mid}", "person", visible_message_text(row["content"], "user")[:1600],
            ("message", str(mid)))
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
        for link in evidence.get("artifact", ())[:3]:
            aid, _, stamp = json.loads(link[1])
            if stamp <= cutoff:
                add(f"artifact:{aid}", "artifact", artifact_snapshot_name(conn, sid, link[1]), link)
    return sources, links
