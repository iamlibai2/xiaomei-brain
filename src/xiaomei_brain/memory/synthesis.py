"""Subject-level understanding derived from scoped, directly grounded beliefs."""

from __future__ import annotations

import json
import time

from . import evidence, subjects
from .evolution import Meaning
from .recall import dream_overviews, follow_beliefs
from .scope import MemoryScope
from .short_term import ShortTermMemoryStore


def change_query(conn):
    """A binding or fresh evidence can change an old fact. Never self-trigger on a synthesis."""
    tiers = [("memories0", "short_term", "m0")]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='memories'").fetchone():
        tiers.append(("memories", "long_term", "m1"))
    return " UNION ALL ".join(f"""
        SELECT b.subject_id AS sid, '{prefix}:'||m.id AS ref, b.retired_at,
               MAX(b.created_at, COALESCE(b.retired_at,0),
                   COALESCE((SELECT MAX(e.created_at) FROM memory_evidence_links e
                             WHERE e.memory_layer='{layer}' AND e.memory_id=m.id),0),
                   COALESCE((SELECT MAX(l.created_at) FROM memory_links l
                             WHERE l.target_uid=m.memory_uid AND l.relation='supports'),0)) AS stamp
        FROM memory_subjects b JOIN {table} m ON m.memory_uid=b.memory_uid
        JOIN subjects s ON s.id=b.subject_id AND s.scope_type=m.scope_type AND s.scope_id=m.scope_id
        WHERE m.belief_level IS NOT 'synthesis' AND m.nature IN ('belief','event')
          AND m.status IN ('active','historical')
    """ for table, layer, prefix in tiers)


def _grounded(conn, owner, ids, cutoff, *, rows=None):
    now = time.time()
    if rows is None:
        rows = {evidence.memory_ref(m["id"], short=short): m
                for short in (True, False)
                for m in subjects.members(conn, owner, ids, short=short, now=now)}
    rows = {ref: m for ref, m in rows.items()
            if m["nature"] == "belief" and m["belief_level"] == "atomic"
            and m["state"] in ("current", "pending") and m["basis"] in ("stated", "observed")
            and (m["valid_from"] is None or m["valid_from"] <= now)}
    stated = [ref for ref, m in rows.items() if m["basis"] == "stated"]
    observed = [ref for ref, m in rows.items() if m["basis"] == "observed"]
    backed = evidence.statement_backed_refs(conn, owner, stated, cutoff)
    backed.update(evidence.document_backed_refs(conn, owner, observed, cutoff))
    detached = subjects.detached_relations(conn, rows.values())
    facts = {ref: m for ref, m in rows.items() if ref in backed and m["memory_uid"] not in detached}
    subjects.describe(conn, list(facts.values()))
    follow_beliefs(conn, list(facts.values()), now=now)
    return {ref: m for ref, m in facts.items() if subjects.primary_ref(m)}


def _delta(conn, owner, sid, since, after_ref):
    """Select by time of discovery, not the age of the underlying message."""
    changes = conn.execute(f"""
        SELECT ref,stamp FROM ({change_query(conn)})
        WHERE sid=? AND retired_at IS NULL AND (stamp>? OR (stamp=? AND ref>?))
        ORDER BY stamp,ref LIMIT 49
    """, (sid, since, since, after_ref)).fetchall()
    rows = {}
    for table, prefix in (("memories0", "m0:"), ("memories", "m1:")):
        ids = [int(ref[3:]) for ref, _ in changes[:48] if ref.startswith(prefix)]
        if ids:
            for row in conn.execute(f"""
                SELECT * FROM {table} WHERE id IN (SELECT value FROM json_each(?))
                  AND scope_type=? AND scope_id=? AND status='active'
                  AND (valid_until IS NULL OR valid_until>?)
            """, (json.dumps(ids), *owner, time.time())):
                rows[prefix + str(row["id"])] = dict(row, more_facets=False)
    return rows, changes


def focus_material(conn, owner: MemoryScope, focus: dict, *, cutoff=None) -> dict:
    """Only direct facts are starting clues. Other branches require exploration."""
    sid = subjects.resolve(conn, owner, focus["id"])
    if sid is None:
        raise ValueError("Dream2 subject unavailable")
    cutoff = cutoff or time.time()
    progress = conn.execute(
        "SELECT reviewed_at,through_ref FROM dream2_progress WHERE subject_id=?", (sid,)
    ).fetchone()
    since = progress and progress[0]
    changes = []
    rows = None
    if since:
        rows, changes = _delta(conn, owner, sid, since, progress[1])
    facts = _grounded(conn, owner, [sid], cutoff, rows=rows)
    ordered = ([(ref, facts[ref]) for ref, _ in changes if ref in facts] if since
               else sorted(facts.items(), key=lambda pair: pair[1]["created_at"], reverse=True))
    clues = {}
    remaining = 10000
    for ref, fact in ordered:
        size = len(fact["content"]) + len(fact["aspect"])
        if size > remaining and since and clues:
            break
        if size > remaining and not since:
            continue  # Keep qualifications together with the fact.
        remaining -= size
        clues[ref] = dict(subjects=fact["subjects"], aspect=fact["aspect"], content=fact["content"],
                          basis=fact["basis"], state="pending" if fact.get("disputed") else fact["state"])
        if len(clues) >= 48:
            break
    result = {
        "本次对象": focus,
        ("上次审视后新增或有变化的认知线索" if since else "直接关联的已有认知（仅供查找，须核对原始依据）"): clues,
        "材料因预算省略": (len(changes) > 48 or len(clues) < len(facts)
                           or any(m["more_facets"] for m in facts.values())),
    }
    if since:
        result["上次审视时间"] = since
        batch = changes[:48]
        if len(clues) < len(facts):
            stop = ordered[len(clues)][0]
            batch = batch[:next(i for i, row in enumerate(batch) if row[0] == stop)]
        if len(batch) < len(changes):
            result["_cursor"] = tuple(batch[-1])
        result["_messages"] = evidence.shared_messages(conn, owner, [r[0] for r in batch], cutoff)
    return result


def prior_understanding(conn, owner, sid, params):
    """Direct, still visible hypotheses only; their references are leads, not evidence."""
    rows = dream_overviews(conn, owner, [sid], [], [], params, 2**63 - 1, time.time())
    return {evidence.memory_ref(m["id"], short=True): {
        "aspect": m["aspect"], "state": m["state"], "content": m["content"],
        "formed_at": m["created_at"], "original_refs": m["original_refs"],
    } for m in rows}


def stage(conn, owner, meaning: Meaning, content, *, evidence_refs, replaces=None, reason=""):
    """Keep the inference separate from facts, linked to the originals Dream2 read."""
    now = time.time()
    columns = meaning.columns()
    cursor = conn.execute("""
        INSERT INTO memories0(kind,content,normalized_content,scope_type,scope_id,scope_verified,
            person_id,status,created_at,last_seen_at,expires_at,formation_source,valid_from,
            memory_uid,nature,basis,subject,aspect,state,belief_level)
        VALUES('belief',?,?,?,?,1,?,'staged',?,?,0,'dream2',?,?,?,?,?,?,?,?)
    """, (content, ShortTermMemoryStore.normalize_content(content), *owner, owner.id,
          now, now, now, *columns))
    meaning.bind(conn, owner, columns[0])
    ShortTermMemoryStore._link_evidence(conn, cursor.lastrowid, evidence_refs)
    if replaces:
        # Both versions remain staged: neither belongs to the factual history.
        old = conn.execute("""
            UPDATE memories0 SET valid_until=?, state='superseded'
            WHERE id=? AND scope_type=? AND scope_id=? AND scope_verified=1
              AND formation_source='dream2' AND belief_level='synthesis' AND status='staged'
              AND state IN ('current','pending') AND (valid_until IS NULL OR valid_until>?)
            RETURNING memory_uid
        """, (now, int(replaces[3:]), *owner, now)).fetchone()
        if not old or not subjects.same_object(conn, owner, old[0], columns[0]):
            raise ValueError("Dream2 previous version unavailable")
        conn.execute("""INSERT INTO memory_links(source_uid,target_uid,relation,created_at,reason)
                        VALUES (?,?,'supersedes',?,?)""", (columns[0], old[0], now, reason))
    return cursor.lastrowid
