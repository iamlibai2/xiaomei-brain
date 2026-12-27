"""Project scoped, current beliefs without rewriting remembered experiences."""

from __future__ import annotations

import json
import sqlite3
import time
import unicodedata
from difflib import SequenceMatcher

from .evolution import search_text
from . import subjects
from .scope import MemoryScope


def _compact(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _terms(text: str) -> set[str]:
    # Pairs keep local word order and object identifiers. Single characters
    # alone match many unrelated items, especially long event descriptions.
    return {text[i:i + 2] for i in range(len(text) - 1)} or set(text)


def relevance(query: str, item: dict) -> float:
    words = _terms(_compact(query))
    subject, aspect = item.get("subject"), item.get("aspect")
    text = _compact(search_text(item["content"], subject, aspect))
    # Coverage alone favors long episodes mentioning many unrelated objects.
    # A concise subject + aspect can be a better match than the whole summary.
    def match(value: str) -> float:
        terms = _terms(value)
        common = len(words & terms)
        coverage = common / max(1, len(words))
        dice = 2 * common / max(1, len(words) + len(terms))
        return (coverage + dice) / 2
    return max(match(text), match(_compact(subject + aspect))) if subject and aspect else match(text)


def focus_subjects(items: list[dict], query: str) -> list[dict]:
    """Narrow only when the query names a distinctive part of a known object.

    Shared words (e.g. a product common to both projects) cannot select an
    owner. Comparisons may name multiple objects. This is not an ACL.
    """
    subjects = {_compact(m["subject"]) for m in items if m.get("subject")}
    text = _compact(query)
    if len(subjects) < 2 or len(text) < 3:
        return items
    anchors = set()
    for subject in subjects:
        # Retain every named object on comparisons, even if a shared suffix
        # (e.g. a product type) matches a longer part of the question.
        for match in SequenceMatcher(None, text, subject, autojunk=False).get_matching_blocks():
            if match.size < 3:
                continue
            token = subject[match.b:match.b + match.size]
            if match.b == 0 or any(s != subject and token in s and not s.endswith(token) for s in subjects):
                anchors.add(token)
    if not anchors:
        return items
    focused = []
    for m in items:
        body = _compact(m.get("subject") or m["content"])
        if any(token in body for token in anchors) or m.get("scope_type") == "world":
            focused.append(m)
    return focused


def _related_claims(items):
    """Co-present nearby facets without deciding they contradict each other."""
    subjects = {}
    for m in items:
        if m.get("nature") == "belief":
            identities = m.get("subjects")
            key = (m["scope_type"], m["scope_id"],
                   identities[0]["id"] if identities else _compact(m["subject"]))
            subjects.setdefault(key, []).append(m)
    for values in subjects.values():
        for index, a in enumerate(values):
            for b in values[:index]:
                x, y = _compact(a["aspect"]), _compact(b["aspect"])
                if x and y and (x.endswith(y) or y.endswith(x)):
                    a["compare"] = b["compare"] = True


def reply_only(conn: sqlite3.Connection, items: list[dict], *, short: bool) -> set[int]:
    """Old self-citations stay auditable, but must not corroborate themselves."""
    ids = [m["id"] for m in items if m.get("nature") == "belief"]
    if not ids or conn.execute(
        """SELECT COUNT(*) FROM sqlite_master WHERE type='table'
           AND name IN ('messages','memory_evidence_links','memories0')"""
    ).fetchone()[0] != 3:
        return set()
    # Promotions retain the original sources on the short record.
    links = """SELECT memory_id AS id, evidence_type, evidence_id
                 FROM memory_evidence_links
                WHERE memory_layer=:layer AND memory_id IN (SELECT value FROM json_each(:ids))"""
    if not short:
        links += """
            UNION ALL SELECT p.memory_id, e.evidence_type, e.evidence_id
            FROM memory_evidence_links p JOIN memories0 s ON s.id=p.evidence_id
                AND s.status='consolidated' AND s.consolidated_memory_id=p.memory_id
            JOIN memory_evidence_links e ON e.memory_layer='short_term' AND e.memory_id=s.id
            WHERE p.memory_layer='long_term' AND p.evidence_type='short_term_memory'
              AND p.memory_id IN (SELECT value FROM json_each(:ids))"""
    rows = conn.execute(f"""
        WITH sources AS ({links})
        SELECT s.id FROM sources s LEFT JOIN messages m
          ON s.evidence_type='message' AND m.id=s.evidence_id
        WHERE s.evidence_type!='short_term_memory' GROUP BY s.id
        HAVING COUNT(*)=SUM(CASE WHEN m.role='assistant' THEN 1 ELSE 0 END)
        """, dict(ids=json.dumps(ids), layer="short_term" if short else "long_term"))
    return {row[0] for row in rows}


def _connections(conn: sqlite3.Connection, seeds: list[dict], now: float):
    """Follow event -> belief -> revisions, including promotions, inside one owner.

    A conflict is symmetric and only meaningful between still-live beliefs.
    UNION (not UNION ALL) terminates even on duplicate or cyclic edges.
    """
    records = [("memories0", "m0", "AND (scope_type='person' OR scope_verified=1)",
                "AND expires_at>:now")]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='memories' AND type='table'").fetchone():
        records.append(("memories", "m1", "", ""))
    versions = " UNION ALL ".join(f"""
        SELECT memory_uid AS uid, '{prefix}' AS layer, id, scope_type, scope_id, nature,
               (status='active' AND (valid_until IS NULL OR valid_until>:now) {expiry}) AS live
        FROM {table} WHERE memory_uid IS NOT NULL AND status IN ('active','historical') {scope}
    """ for table, prefix, scope, expiry in records)
    return conn.execute(f"""
        WITH RECURSIVE versions AS NOT MATERIALIZED ({versions}),
        walk(seed,uid,scope_type,scope_id) AS (
            SELECT uid, uid, scope_type, scope_id FROM versions
            WHERE (uid,scope_type,scope_id) IN (
                SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]'),
                       json_extract(value,'$[2]') FROM json_each(:seeds)
            ) AND live
            UNION
            SELECT w.seed, v.uid, w.scope_type, w.scope_id FROM walk w
            JOIN memory_links l ON l.source_uid=w.uid AND l.relation='supports'
            JOIN versions v ON v.uid=l.target_uid AND v.nature='belief'
              AND v.scope_type=w.scope_type AND v.scope_id=w.scope_id
            UNION
            SELECT w.seed, v.uid, w.scope_type, w.scope_id FROM walk w
            JOIN memory_links l ON l.target_uid=w.uid AND l.relation IN ('corrects','supersedes')
            JOIN versions v ON v.uid=l.source_uid AND v.nature='belief'
              AND v.scope_type=w.scope_type AND v.scope_id=w.scope_id
        )
        SELECT w.seed, v.uid, v.layer, v.id, p.uid, p.layer, p.id FROM walk w
        JOIN versions v ON v.uid=w.uid AND v.live AND v.nature='belief'
        LEFT JOIN memory_links c ON c.relation='conflicts'
           AND (c.target_uid=w.uid OR c.source_uid=w.uid)
        LEFT JOIN versions p ON p.uid=CASE WHEN c.source_uid=w.uid THEN c.target_uid ELSE c.source_uid END
            AND p.live AND p.scope_type=w.scope_type AND p.scope_id=w.scope_id AND p.nature='belief'
    """, dict(now=now, seeds=json.dumps([
        (m["memory_uid"], m["scope_type"], m["scope_id"]) for m in seeds
    ])))


def _fetch_beliefs(conn, layer, ids, now):
    if not ids:
        return []
    table = "memories0" if layer == "m0" else "memories"
    expiry = "AND expires_at>:now" if layer == "m0" else ""
    items = [dict(row) for row in conn.execute(f"""
        SELECT * FROM {table} WHERE id IN (SELECT value FROM json_each(:ids))
        AND nature='belief' AND status='active' AND (valid_until IS NULL OR valid_until>:now)
        {expiry}
    """, dict(ids=json.dumps(sorted(ids)), now=now))]
    excluded = reply_only(conn, items, short=layer == "m0")
    return [m for m in items if m["id"] not in excluded]


def follow_beliefs(conn, items, *, now=None):
    """Resolve only explicit links, never connect coincident words or timestamps."""
    now = time.time() if now is None else now
    known = {m["memory_uid"]: m for m in items if m.get("memory_uid")}
    if not known:
        return [], []
    links = list(_connections(conn, list(known.values()), now))
    missing = {"m0": set(), "m1": set()}
    for _, uid, layer, mid, peer, peer_layer, peer_id in links:
        if uid not in known:
            missing[layer].add(mid)
        if peer and peer not in known:
            missing[peer_layer].add(peer_id)
    extra = [_fetch_beliefs(conn, layer, ids, now) for layer, ids in missing.items()]
    known.update((m["memory_uid"], m) for group in extra for m in group)
    for seed, uid, layer, mid, peer, peer_layer, peer_id in links:
        if uid not in known:
            continue
        if seed != uid:
            known[seed].setdefault("conclusions", []).append(uid)
        if peer in known:
            known[uid]["disputed"] = known[peer]["disputed"] = True
            known[uid].setdefault("alternatives", []).append(peer)
            known[peer].setdefault("alternatives", []).append(uid)
    return extra


def prioritize(ranked: list[dict]) -> list[dict]:
    """Use each hit as an entrance to its current conclusions, keeping episodes."""
    index = {m["memory_uid"]: i for i, m in enumerate(ranked) if m.get("memory_uid")}
    ordered = {}

    def include(i):
        ordered[i] = ranked[i]
        for peer in ranked[i].get("alternatives", ()):
            if peer in index:
                ordered[index[peer]] = ranked[index[peer]]

    for i, item in enumerate(ranked):
        targets = (index[uid] for uid in item.get("conclusions", ()) if uid in index)
        for target in sorted(targets):
            include(target)
        include(i)
    return list(ordered.values())


def expand(conn, owner, ids, query, items, *, short, now, events=True):
    """Collect other aspects while retaining the original hit metadata and ranks."""
    if not ids:
        return items
    known = {m["memory_uid"] for m in items if m.get("memory_uid")}
    extra = [m for m in subjects.members(conn, owner, ids, short=short, now=now, events=events)
             if m["memory_uid"] not in known]
    excluded = reply_only(conn, extra, short=short)
    extra = [m for m in extra if m["id"] not in excluded]
    for m in extra:
        m["score"] = relevance(query, m)
        if not short:
            m["effective_strength"] = m.get("strength", 0.0)
            m["tags"] = []
    extra.sort(key=lambda m: (m["score"], m["created_at"]), reverse=True)
    return items + extra


def object_order(items: list[dict], ids: list[int], query: str) -> list[dict]:
    """Give the identified objects' current facets space ahead of unrelated episodes."""
    if not ids:
        return items
    selected = {f"s:{sid}" for sid in ids}

    def rank(m):
        if any(s["id"] in selected for s in m.get("subjects", ())):
            if m.get("nature") == "belief":
                aspect = _compact(m.get("aspect") or "")
                return 3 if aspect and aspect in text else 2
            return 1
        return 0
    text = _compact(query)
    return sorted(items, key=rank, reverse=True)


def complete_window(conn, recent: list[dict], permanent: list[dict], query: str):
    """A hit and its conclusion may now be in different stores. Keep IDs separate."""
    if not any(m.get("memory_uid") for m in permanent + recent):
        return recent, permanent
    now = time.time()
    long_limit = max(8, len(permanent))
    hits = recent + permanent
    subjects.describe(conn, hits)
    owners = {MemoryScope(m["scope_type"], m["scope_id"]) for m in hits
              if m.get("scope_type") and m.get("scope_id")}
    ids = []
    for owner in owners:
        target = subjects.named(conn, owner, query)
        if not target:
            # A semantic hit can identify the object even if no name was used.
            seeds = [m for m in recent[:2] if m.get("semantic_match", 0) >= 0.5]
            seeds += [m for m in permanent[:2] if m.get("score", 0) >= 0.75]
            target = subjects.ids_for(seeds, owner)[:2]
        if not target:
            continue
        ids.extend(target)
        recent = expand(conn, owner, target, query, recent, short=True, now=now)
        permanent = expand(conn, owner, target, query, permanent, short=False, now=now)
    short, long = follow_beliefs(conn, permanent + recent, now=now)
    for incoming, selected in ((short, recent), (long, permanent)):
        for m in incoming:
            if selected is permanent:
                m["effective_strength"] = m.get("strength", 0.0)
                m["tags"] = []
            m["score"] = relevance(query, m)
        incoming.sort(key=lambda m: m["score"], reverse=True)
    # Cross-tier conclusions get space before the less relevant tail. The
    # two sections remain independently configurable and bounded.
    subjects.describe(conn, short + recent + long + permanent)
    recent = prioritize(object_order(short + recent, ids, query))[:8]
    permanent = prioritize(object_order(long + permanent, ids, query))[:long_limit]
    for m in recent:
        if isinstance(m.get("structured_value"), str):
            m["structured_value"] = json.loads(m["structured_value"] or "{}")
    _related_claims(recent + permanent)
    return recent, permanent
