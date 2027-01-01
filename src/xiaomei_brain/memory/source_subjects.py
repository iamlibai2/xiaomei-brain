"""Scoped identifications of original materials, independent of memory rows."""

from __future__ import annotations

import json
import time

from . import history, subjects
from .evidence import link_evidence, subject_readings
from .scope import MemoryScope


def scope(params):
    key = params["owner"]
    if params["scope"] == "conversation":
        key = "conversation:" + key
    return MemoryScope.from_key(key)


# One material can have multiple identifying sources. Recheck every one;
# never report a tool's observation as a person's statement.
_LINKS = f"""
    WITH available AS NOT MATERIALIZED (
        SELECT id, 'msg:'||id AS ref FROM ({history._DIALOGUE}) WHERE role='user'
        UNION ALL SELECT id, 'tool:'||id FROM ({history._TOOLS})
    )
    SELECT f.*, s.id AS sid, s.name AS subject_name, l.evidence_id, m.ref AS proof,
           (SELECT json_group_array(v.ref) FROM json_each(l.evidence_ids) r
            JOIN available v ON v.id=r.value) AS proofs
    FROM ({history._FILES}) f
    JOIN source_subjects l ON l.source_id=f.id AND l.retired_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM json_each(l.evidence_ids) r
                        WHERE NOT EXISTS (SELECT 1 FROM available v WHERE v.id=r.value))
    JOIN subjects s ON s.id=l.subject_id AND s.scope_type='person' AND s.scope_id=:key
    JOIN available m ON m.id=l.evidence_id
"""


def _proof(row):
    refs = json.loads(row["proofs"])
    return dict(evidence=row["proof"], **({"evidence_refs": refs} if len(refs) > 1 else {}))


def visible(conn, params, where, **bindings):
    return conn.execute(_LINKS + " WHERE " + where,
                        dict(params, role="user", key=scope(params).id, **bindings))


def for_sources(conn, params, ids):
    if not ids:
        return {}
    result = {}
    for row in visible(conn, params, "f.id IN (SELECT value FROM json_each(:ids)) ORDER BY s.id",
                       ids=json.dumps(list(ids))):
        result.setdefault(row["id"], []).append({
            "subject_ref": f"s:{row['sid']}", "name": row["subject_name"],
            **_proof(row),
        })
    return result


def _paths(roots, edges):
    # An edge is a route to the actual attachment, never a new identification.
    paths = dict.fromkeys(roots)
    # If several paths point at one original, prefer direct evidence over inference.
    for edge in sorted(edges, key=lambda e: e["basis"] == "inferred"):
        src, dst = edge["src"], edge["dst"]
        other = dst if src in roots else src
        if other not in paths:
            paths[other] = {"from": f"s:{src}", "aspect": edge["aspect"],
                            "to": f"s:{dst}", "memory_ref": edge["ref"]}
            if edge["basis"] == "inferred":
                paths[other]["basis"] = "inferred"
    return paths


# A reread names the exact archive entry. read_document uses a session-local
# attachment ID instead. Never choose between occurrences by filename or recency.
_READING_MATCH = """
    (r.tool_name='history_read' AND 'source:'||f.id=r.file_key)
    OR (r.tool_name='read_document' AND f.kind='attachment'
        AND f.session_id=r.session_id AND f.attachment_id=r.file_key
        AND f.message_id<r.mid)
"""
_READINGS = f"""
    WITH reads AS (
        SELECT json_extract(r.value,'$.sid') AS sid, r.value AS citation, t.id AS mid,
               t.session_id, t.tool_name, json_extract(r.value,'$.file_key') AS file_key
        FROM json_each(:readings) r JOIN ({history._TOOLS}) t ON t.id=json_extract(r.value,'$.mid')
        WHERE (:before IS NULL OR t.id<:before)
    ), candidates AS (
        SELECT r.*, f.id AS fid, count(*) OVER (PARTITION BY r.citation) AS matches
        FROM reads r JOIN ({history._FILES}) f ON {_READING_MATCH}
    )
    SELECT f.*, s.id AS sid, s.name AS subject_name, c.mid AS evidence_id,
           'tool:'||c.mid AS proof, '[]' AS proofs, c.citation
    FROM candidates c JOIN source_files f ON f.id=c.fid
    JOIN subjects s ON s.id=c.sid AND s.scope_type='person' AND s.scope_id=:key
    WHERE c.matches=1 AND (:before IS NULL OR f.message_id IS NULL OR f.message_id<:before)
      AND NOT EXISTS (SELECT 1 FROM source_subjects old WHERE old.subject_id=s.id
                      AND old.source_id=f.id AND old.retired_at IS NOT NULL)
"""


def _materials(conn, params, paths, *, before=None, limit=None, offset=0):
    # Roots precede neighbours in paths. Pick one visible path per original
    # BEFORE paginating. Neither a shared filename nor a digest identifies a version.
    readings = subject_readings(conn, scope(params), paths, time.time())
    extra = f"UNION ALL SELECT * FROM ({_READINGS})" if readings else ""
    sql = f"""
        WITH candidates AS (
            SELECT links.*, t.key AS priority, t.key>=:root_count AS neighbour,
                   CASE WHEN citation IS NULL THEN 0
                        WHEN json_extract(citation,'$.basis')='inferred' THEN 2 ELSE 1 END AS rank
            FROM json_each(:targets) t JOIN (
                SELECT *, NULL AS citation FROM ({_LINKS}
                    WHERE (:before IS NULL OR
                           (m.id < :before AND (f.message_id IS NULL OR f.message_id < :before))))
                {extra}
            ) links ON links.sid=t.value
        ), ranked AS (
            SELECT *, row_number() OVER (PARTITION BY id ORDER BY
                   neighbour,rank,priority,evidence_id DESC,citation) AS choice FROM candidates
        )
    """
    if limit is not None:
        sql += """SELECT * FROM ranked WHERE choice=1
                  ORDER BY neighbour,rank,occurred_at DESC,id DESC LIMIT :size OFFSET :offset"""
    else:
        sql += """SELECT * FROM (
                    SELECT *, row_number() OVER (PARTITION BY sid ORDER BY rank,occurred_at DESC,id DESC) AS pos
                    FROM ranked WHERE choice=1
                  ) WHERE pos<=3 ORDER BY priority,pos"""
    return conn.execute(sql, dict(params, key=scope(params).id, role="user", before=before,
                                  readings=json.dumps(readings), root_count=sum(v is None for v in paths.values()),
                                  targets=json.dumps(list(paths)), size=limit, offset=offset))


def for_subject(conn, params, sid, *, offset=0, limit=8):
    from .recall import material_edges

    # Archives can be used independently of the memory stores.
    edges = ()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories0'").fetchone():
        edges = material_edges(conn, scope(params), [sid], time.time())
    paths = _paths([sid], edges)
    rows = _materials(conn, params, paths, limit=limit + 1, offset=offset).fetchall()
    files = []
    for row in rows[:limit]:
        via = paths[row["sid"]]
        item = dict(history.file_header(row), subject_ref=f"s:{row['sid']}",
                    subject_name=row["subject_name"], **_proof(row),
                    match="related" if via else "direct")
        if row["citation"]:
            citation = json.loads(row["citation"])
            item.update(match="evidence", memory_ref=citation["memory_ref"],
                        basis=citation["basis"], aspect=citation["aspect"])
        if via:
            item["via"] = via
        files.append(item)
    result = {"messages": files, "has_more": len(rows) > limit}
    if result["has_more"]:
        result["next_offset"] = offset + limit
    return result


def directory(conn, params, sids, before_id, *, edges=()):
    """Give a few original references per object, never file contents."""
    paths = _paths(sids, edges)
    items = {}
    for row in _materials(conn, params, paths, before=before_id):
        sid = row["sid"]
        key = sid, row["rank"]
        if key not in items:
            items[key] = dict(source_subject=f"s:{sid}", name=row["subject_name"], sources=[])
            if row["citation"]:
                items[key]["match"] = "evidence"
                items[key]["basis"] = json.loads(row["citation"])["basis"]
            if paths[sid]:
                items[key]["via"] = paths[sid]
        items[key]["sources"].append(f"source:{row['id']}")
    return list(items.values())


def review_readings(conn, batch, owner, outputs):
    """Map a tool message to its one visible original, independent of display order."""
    tools = [int(mid) for turn in outputs.values() for _, mid in turn.get("tool_result", ())]
    if not tools or not conn.execute("SELECT 1 FROM source_files LIMIT 1").fetchone():
        return {}
    try:
        params = history.access(conn, batch["person_id"], batch["session_id"], "",
                                expected_owner=owner.key)
    except ValueError:
        return {}
    return _reading_files(conn, params, tools, current=True)


def _reading_files(conn, params, tools, *, current):
    rows = conn.execute(f"""
        WITH reads AS (
            SELECT id AS mid, session_id, tool_name,
                   CASE WHEN tool_name='history_read' THEN json_extract(content,'$.ref')
                        ELSE json_extract(content,'$.attachment_id') END AS file_key
            FROM ({history._TOOLS})
            WHERE (:only_current=0 OR session_id=:current) AND id IN (SELECT value FROM json_each(:tools))
              AND tool_name IN ('history_read','read_document')
              AND CASE WHEN json_valid(content) THEN
                  coalesce(json_extract(content,'$.error'),'') IN ('',0)
                  AND coalesce(json_extract(content,'$.success'),1) <> 0 END
        )
        SELECT r.mid, f.id FROM reads r JOIN ({history._FILES}) f ON {_READING_MATCH}
        WHERE typeof(r.file_key)='text' AND r.file_key<>''
        GROUP BY r.mid HAVING count(*)=1
    """, dict(params, tools=json.dumps(list(tools)), only_current=current))
    return dict(rows)


def consulted_originals(conn, batch, owner, tools):
    """Resolve older document citations for orientation, never as this turn's observations."""
    if not tools or not conn.execute("SELECT 1 FROM source_files LIMIT 1").fetchone():
        return {}
    try:
        params = history.access(conn, batch["person_id"], batch["session_id"], "",
                                expected_owner=owner.key)
    except ValueError:
        return {}
    return _reading_files(conn, params, tools, current=False)


def review_materials(conn, batch, owner, objects, outputs, readings):
    """Expose identities, not file contents. A later turn can identify an old upload."""
    if not conn.execute("SELECT 1 FROM source_files LIMIT 1").fetchone():
        return {}
    try:
        params = history.access(conn, batch["person_id"], batch["session_id"], "",
                                expected_owner=owner.key)
    except ValueError:
        return {}
    messages = [m["id"] for m in batch["messages"] if m["role"] == "user"]
    read_turns = {readings[int(mid)]: tid for tid, turn in outputs.items()
                  for _, mid in turn.get("tool_result", ()) if int(mid) in readings}
    current = conn.execute(history._FILES + """
        AND ((f.session_id=:current AND (f.message_id IN (SELECT value FROM json_each(:messages))
             OR f.turn_id IN (SELECT value FROM json_each(:turns))))
             OR f.id IN (SELECT value FROM json_each(:refs)))
        ORDER BY f.id IN (SELECT value FROM json_each(:refs)) DESC, f.id LIMIT 64
    """, dict(params, messages=json.dumps(messages), turns=json.dumps(batch["turn_ids"]),
              refs=json.dumps(list(read_turns))))
    rows = {row["id"]: row for row in current}
    # Keep a small directory of earlier materials. Only a new statement can
    # establish a relationship; proximity and filenames do not authorize one.
    before = min(m["created_at"] for m in batch["messages"])
    previous = conn.execute(history._FILES + """
        AND f.received_at < :before ORDER BY f.received_at DESC,f.id DESC LIMIT 6
    """, dict(params, before=before))
    for row in previous:
        rows.setdefault(row["id"], row)
    if objects:
        related = visible(conn, params, """
            s.id IN (SELECT value FROM json_each(:ids)) AND f.received_at < :before
            ORDER BY f.received_at DESC,f.id DESC LIMIT 8
        """, ids=json.dumps([int(o["id"][2:]) for o in objects]), before=before)
        for row in related:
            rows.setdefault(row["id"], row)
    files = {}
    known = for_sources(conn, params, rows)
    positions = dict(conn.execute("""
        SELECT f.id, a.key+1 FROM source_files f JOIN messages m ON m.id=f.message_id
        JOIN json_each(CASE WHEN json_valid(m.metadata) THEN m.metadata END,'$.attachments') a
        WHERE f.id IN (SELECT value FROM json_each(?)) AND f.kind='attachment'
          AND CASE WHEN a.type='object' THEN json_extract(a.value,'$.id')=f.attachment_id END
    """, (json.dumps(list(rows)),)))
    for fid in sorted(rows):
        row = rows[fid]
        files[fid] = history.file_header(row)
        if fid in read_turns and (row["session_id"], row["turn_id"]) != (batch["session_id"], read_turns[fid]):
            files[fid]["revisited"] = read_turns[fid]
        if fid in positions:
            files[fid]["attached_to"] = f"msg:{row['message_id']} 附件{positions[fid]}"
    for fid, links in known.items():
        files[fid]["subjects"] = links
    return {entry["ref"]: entry for entry in files.values()}


def review_prompt(files, turns):
    if not files:
        return ""
    lines = []
    for ref, item in files.items():
        origin = item.get("attached_to", item["source"])
        if item.get("revisited") in turns:
            origin += " 重查于" + turns[item["revisited"]]
        names = [f'{s["subject_ref"]} {s["name"]}' for s in item.get("subjects", [])]
        linked = " 已关联：" + json.dumps(names, ensure_ascii=False) if names else ""
        name = json.dumps(item["name"][:120], ensure_ascii=False)
        lines.append(f'{ref} {item["time"]} {origin} {name}{linked}')
    return "\n【可辨认的部分资料，未核实内容】\n" + "\n".join(lines)


def apply_review(conn, owner, batch, files, objects, changes, *, evidence_by_turn, observations, readings):
    """One atomic set per identification. A failed correction keeps the old link."""
    if not changes:
        return 0, 0
    statements = {("message", str(m["id"])): m["content"] for m in batch["messages"] if m["role"] == "user"}
    allowed = {o["id"] for o in objects}
    allowed.update(s["subject_ref"] for f in files.values() for s in f.get("subjects", []))
    applied = rejected = 0
    for change in changes:
        try:
            if not isinstance(change, dict) or not change.get("evidence"):
                raise ValueError("missing link evidence")
            proof = link_evidence(change, statements, observations, evidence_by_turn)
            if not proof:
                raise ValueError("unresolvable evidence")
            # A person can independently identify another upload. With only
            # tool readings, a different original is not the one cited.
            if not any(("message", str(mid)) in statements for mid in proof):
                cited = {f"source:{readings[mid]}" for mid in proof if mid in readings}
                refs = change.get("sources")
                if not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in cited for ref in refs):
                    raise ValueError("reading does not identify this original")
            with subjects.writing(conn):
                params = history.access(conn, batch["person_id"], batch["session_id"], "",
                                        expected_owner=owner.key)
                applied += _identify(conn, params, owner, change, files, allowed, proof)
        except ValueError:
            rejected += 1
    return applied, rejected


def _identify(conn, params, owner, change, files, allowed, proof):
    mid = proof[0]
    refs = change.get("sources")
    if (not isinstance(refs, list) or not refs or len(refs) > len(files)
            or any(not isinstance(ref, str) or ref not in files for ref in refs)):
        raise ValueError("missing material")
    if not subjects.visible_link_evidence(conn, owner, proof):
        raise ValueError("source no longer visible")
    ids = [int(ref[7:]) for ref in dict.fromkeys(refs)]
    found = conn.execute(history._FILES + " AND f.id IN (SELECT value FROM json_each(:ids))",
                         dict(params, ids=json.dumps(ids)))
    if len(list(found)) != len(ids):
        raise ValueError("source no longer visible")
    op = change.get("operation")
    if op not in ("bind", "unbind", "correct"):
        raise ValueError("unknown operation")
    ref = change.get("subject_id", "")
    name = change.get("subject", "")
    if (not isinstance(ref, str) or not isinstance(name, str)
            or (ref and ref != "new" and ref not in allowed)):
        raise ValueError("unexposed subject")
    prior = change.get("old_subject_id") if op == "correct" else ref if op == "unbind" else None
    if op != "bind":
        if not isinstance(prior, str) or not all(
            any(s["subject_ref"] == prior for s in files[k].get("subjects", [])) for k in refs
        ):
            raise ValueError("old association was not shown")
    if name.strip():
        sid = subjects.identify(conn, owner, name.strip(), ref, create=op != "unbind")
    else:
        sid = subjects.resolve(conn, owner, ref)
    if not sid or (op == "correct" and prior == f"s:{sid}"):
        raise ValueError("ambiguous or unchanged subject")
    stamp = time.time()
    changed = 0
    for fid in ids:
        if prior:
            previous = next(s for s in files[f"source:{fid}"]["subjects"] if s["subject_ref"] == prior)
            old = visible(conn, params, "f.id=:fid AND s.id=:old", fid=fid, old=int(prior[2:])).fetchone()
            if not old or previous["evidence"] != old["proof"]:
                raise ValueError("stale correction")
            conn.execute("""
                UPDATE source_subjects SET retired_at=?,retired_by=?,retired_evidence_ids=?
                WHERE source_id=? AND subject_id=? AND retired_at IS NULL
            """, (stamp, mid, json.dumps(proof), fid, old["sid"]))
            changed += 1
        if op != "unbind":
            if conn.execute("""
                SELECT 1 FROM source_subjects WHERE source_id=? AND subject_id=?
                  AND evidence_id=? AND retired_at IS NOT NULL
            """, (fid, sid, mid)).fetchone():
                raise ValueError("cannot replay an obsolete identification")
            changed += conn.execute("""
                INSERT OR IGNORE INTO source_subjects(source_id,subject_id,evidence_id,evidence_ids,created_at)
                VALUES (?,?,?,?,?)
            """, (fid, sid, mid, json.dumps(proof), stamp)).rowcount
    return changed
