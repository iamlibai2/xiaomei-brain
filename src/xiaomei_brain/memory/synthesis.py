"""Subject-level understanding derived from scoped, directly grounded beliefs."""

from __future__ import annotations

import time

from . import evidence, subjects
from .evolution import Meaning
from .recall import follow_beliefs
from .scope import MemoryScope
from .short_term import ShortTermMemoryStore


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


def focus_material(conn, owner: MemoryScope, focus: dict) -> dict:
    """Only direct facts are starting clues. Other branches require exploration."""
    sid = subjects.resolve(conn, owner, focus["id"])
    if sid is None:
        raise ValueError("Dream2 subject unavailable")
    facts = _grounded(conn, owner, [sid], time.time())
    ordered = sorted(facts.items(), key=lambda pair: pair[1]["created_at"], reverse=True)
    clues = {}
    remaining = 10000
    for ref, fact in ordered:
        size = len(fact["content"]) + len(fact["aspect"])
        if size > remaining:
            continue  # Keep qualifications together with the fact.
        remaining -= size
        clues[ref] = dict(subjects=fact["subjects"], aspect=fact["aspect"], content=fact["content"],
                          basis=fact["basis"], state="pending" if fact.get("disputed") else fact["state"])
        if len(clues) >= 48:
            break
    return {
        "本次对象": focus,
        "直接关联的已有认知（仅供查找，须核对原始依据）": clues,
        "材料因预算省略": len(clues) < len(facts) or any(m["more_facets"] for m in facts.values()),
    }


def stage(conn, owner, meaning: Meaning, content, *, evidence_refs):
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
