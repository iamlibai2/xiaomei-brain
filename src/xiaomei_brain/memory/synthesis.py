"""Subject-level understanding derived from scoped, directly grounded beliefs."""

from __future__ import annotations

import time
from datetime import datetime

from . import evidence, subjects
from .evolution import Meaning
from .recall import follow_beliefs
from .scope import MemoryScope
from .short_term import ShortTermMemoryStore


def pending_subjects(conn, cutoff):
    """One owner per pass. A promotion retains its binding and is not a new fact."""
    return conn.execute("""
        WITH facts AS (
            SELECT memory_uid,scope_id,scope_type,formation_source='dream_review' AS reviewed
            FROM memories0 WHERE belief_level='atomic' AND status='active'
              AND basis IN ('observed','stated') AND (valid_until IS NULL OR valid_until>:now)
            UNION ALL
            SELECT memory_uid,scope_id,scope_type,0 FROM memories
            WHERE belief_level='atomic' AND status='active' AND basis IN ('observed','stated')
              AND (valid_until IS NULL OR valid_until>:now)
        ), pending AS (
            SELECT s.scope_id AS owner,s.id,s.name,MAX(b.created_at) AS stamp
            FROM facts f JOIN memory_subjects b ON b.memory_uid=f.memory_uid AND b.retired_at IS NULL
            JOIN subjects s ON s.id=b.subject_id AND s.scope_type=f.scope_type AND s.scope_id=f.scope_id
            WHERE s.scope_type='person' AND (b.created_at<=:cutoff OR f.reviewed)
            GROUP BY s.id HAVING MAX(b.created_at)>COALESCE(s.synthesis_checked_at,0)
              AND (COUNT(*)>=2 OR EXISTS (
                  SELECT 1 FROM memory_subjects i JOIN memory_subjects other
                    ON other.memory_uid=i.memory_uid AND other.subject_id<>i.subject_id
                  WHERE i.subject_id=s.id AND i.retired_at IS NULL AND other.retired_at IS NULL
                    AND other.role IN ('primary','related')
              ))
        )
        SELECT * FROM pending WHERE owner=(SELECT owner FROM pending ORDER BY stamp,id LIMIT 1)
        ORDER BY stamp,id LIMIT :limit
    """, dict(now=time.time(), cutoff=cutoff, limit=subjects.ROOT_LIMIT)).fetchall()


def _grounded(conn, owner, ids, cutoff):
    now = time.time()
    rows = {}
    for short in (True, False):
        for m in subjects.members(conn, owner, ids, short=short, now=now):
            if (m["belief_level"] == "atomic" and m["state"] in ("current", "pending")
                    and m["basis"] in ("stated", "observed")
                    and (m["valid_from"] is None or m["valid_from"] <= now)):
                rows[evidence.memory_ref(m["id"], short=short)] = m
    stated = [ref for ref, m in rows.items() if m["basis"] == "stated"]
    observed = [ref for ref, m in rows.items() if m["basis"] == "observed"]
    backed = evidence.statement_backed_refs(conn, owner, stated, cutoff)
    backed.update(evidence.document_backed_refs(conn, owner, observed, cutoff))
    detached = subjects.detached_relations(conn, rows.values())
    facts = {ref: m for ref, m in rows.items() if ref in backed and m["memory_uid"] not in detached}
    subjects.describe(conn, list(facts.values()))
    follow_beliefs(conn, list(facts.values()), now=now)
    return {ref: m for ref, m in facts.items() if subjects.primary_ref(m)}


def _endpoints(item):
    return [o["id"] for o in item["subjects"]]


def _pending(item):
    return item["state"] == "pending" or item.get("disputed", False)


def materials(conn, owner: MemoryScope, roots, cutoff):
    """Present one shared, bounded set of facts. Never treat its size as a total."""
    ids = [r["id"] for r in roots]
    root_refs = {f"s:{sid}" for sid in ids}
    facts = _grounded(conn, owner, ids, cutoff)
    neighbours = dict.fromkeys(
        int(s[2:]) for m in facts.values() if not _pending(m)
        for s in _endpoints(m) if s not in root_refs
    )
    if neighbours:
        for ref, m in _grounded(conn, owner, sorted(neighbours)[:12], cutoff).items():
            if len(_endpoints(m)) == 1:
                facts[ref] = m
    ordered = sorted(facts, key=lambda k: (
        bool(root_refs.intersection(_endpoints(facts[k]))),
        facts[k]["valid_from"] or facts[k]["created_at"], k,
    ), reverse=True)
    shown = {}
    budget = 10000
    for ref in ordered:
        m = facts[ref]
        size = len(m["content"]) + len(m["aspect"])
        if size > budget:
            continue  # Never truncate the qualifications of a cited fact.
        shown[ref] = m
        budget -= size
        if len(shown) >= 48:
            break
    trimmed = len(neighbours) > 12 or len(shown) < len(facts) or any(m["more_facets"] for m in facts.values())
    return shown, trimmed


def _reachable(root, items):
    """Details about a neighbour require the actual, uncontested connecting fact."""
    direct = [m for m in items if root in _endpoints(m)]
    adjacent = {s for m in direct if not _pending(m) for s in _endpoints(m)}
    return {m["memory_uid"] for m in items
            if root in _endpoints(m) or (len(_endpoints(m)) == 1 and subjects.primary_ref(m) in adjacent)}


def _date(stamp):
    return datetime.fromtimestamp(stamp).isoformat(timespec="seconds") if stamp is not None else None


def prompt_data(roots, facts, trimmed):
    ids = {f"s:{r['id']}": r["name"] for r in roots}
    candidates = {sid: name for sid, name in ids.items() if len(_reachable(sid, facts.values())) >= 2}
    if not candidates:
        return None
    return {"候选对象": candidates, "材料因预算省略": trimmed, "具体认知": {
        ref: dict(subject_id=subjects.primary_ref(m), aspect=m["aspect"], content=m["content"],
                  related=[obj["id"] for obj in m["subjects"] if obj.get("role") == "related"],
                  basis=m["basis"], state="pending" if _pending(m) else "current",
                  since=_date(m["valid_from"]), until=_date(m["valid_until"]))
        for ref, m in facts.items()
    }}


def _proposal(item, names, facts):
    if not isinstance(item, dict):
        return None
    sid, aspect, content, state = (item.get(k) for k in ("subject_id", "aspect", "content", "state"))
    refs = item.get("supports")
    if not (all(isinstance(v, str) and v.strip() for v in (sid, aspect, content))
            and sid in names and state in ("current", "pending")
            and isinstance(refs, list) and all(isinstance(r, str) and r in facts for r in refs)):
        return None
    sources = {facts[r]["memory_uid"]: facts[r] for r in refs}
    if len(sources) < 2 or sources.keys() != _reachable(sid, sources.values()):
        return None
    if state == "current" and any(_pending(m) for m in sources.values()):
        return None
    meaning = Meaning("belief", "inferred", names[sid], aspect.strip(), state, sid, belief_level="synthesis")
    return meaning, content.strip(), list(sources)


def _insert(conn, owner, meaning, content, sources):
    # Staged beliefs have no embedding, fabricated statement or fake session.
    # Only an explicit later activation can expose them to normal recall.
    now = time.time()
    columns = meaning.columns()
    uid = columns[0]
    conn.execute("""
        INSERT INTO memories0(kind,content,normalized_content,scope_type,scope_id,scope_verified,
            person_id,status,created_at,last_seen_at,expires_at,formation_source,valid_from,
            memory_uid,nature,basis,subject,aspect,state,belief_level)
        VALUES('belief',?,?,?,?,1,?,'staged',?,?,0,'dream_synthesis',?,?,?,?,?,?,?,?)
    """, (content, ShortTermMemoryStore.normalize_content(content), *owner, owner.id,
          now, now, now, *columns))
    meaning.bind(conn, owner, uid)
    conn.executemany("""INSERT INTO memory_links(source_uid,target_uid,relation,created_at)
                        VALUES(?,?,'supports',?)""", [(source, uid, now) for source in sources])


def save(conn, owner, roots, facts, trimmed, cutoff, proposals):
    """Commit only reviewed objects; no write lock is held during inference."""
    names = {f"s:{r['id']}": r["name"] for r in roots}
    counts = dict(subjects=len(roots), facts=len(facts), written=0, rejected=0, duplicates=0)
    with subjects.writing(conn):
        if roots != pending_subjects(conn, cutoff) or (facts, trimmed) != materials(conn, owner, roots, cutoff):
            raise ValueError("synthesis inputs changed during reflection")
        for item in proposals:
            plan = _proposal(item, names, facts)
            if not plan:
                counts["rejected"] += 1
                continue
            meaning, content, sources = plan
            if conn.execute("""
                SELECT 1 FROM memories0 m JOIN memory_subjects b ON b.memory_uid=m.memory_uid
                WHERE m.belief_level='synthesis' AND m.status='staged' AND b.retired_at IS NULL
                  AND m.scope_type=? AND m.scope_id=? AND b.subject_id=? AND m.aspect=?
            """, (*owner, int(meaning.subject_id[2:]), meaning.aspect)).fetchone():
                counts["duplicates"] += 1
                continue
            _insert(conn, owner, meaning, content, sources)
            counts["written"] += 1
        conn.executemany("""UPDATE subjects SET synthesis_checked_at=?
                            WHERE id=? AND scope_type=? AND scope_id=?""",
                         [(r["stamp"], r["id"], *owner) for r in roots])
    return counts
