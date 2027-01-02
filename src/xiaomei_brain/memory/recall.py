"""Project scoped, current beliefs without rewriting remembered experiences."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import unicodedata
from collections import defaultdict

from . import evidence, history as source_history, source_subjects, subjects
from .evolution import search_text
from .scope import MemoryScope, WORLD

logger = logging.getLogger(__name__)


def _compact(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def relevance(query: str, item: dict) -> float:
    words = subjects.terms(_compact(query))
    subject, aspect = item.get("subject"), item.get("aspect")
    text = _compact(search_text(item["content"], subject, aspect))
    score = subjects.similarity(words, text)
    if subject and aspect:
        score = max(score, subjects.similarity(words, _compact(subject + aspect)))
    return score


def _question_hit(item: dict, query: str = "") -> bool:
    # The combined score also rewards recent/important rows. It is not a
    # measure of how closely the question matches this particular memory.
    text = item.get("text_match")
    if text is None:
        text = relevance(query, item) if query else 0.0
    semantic = item.get("semantic_match", 0.0)
    return text >= 0.35 or semantic >= 0.75 or (text >= 0.2 and semantic >= 0.5)


def independent_episodes(items: list[dict], owner: MemoryScope) -> list[dict]:
    """Rank unbound episodes by the question, never by importance alone.

    A single turn can precede the first review of its session. Keep strong
    matches as evidence only; neither guess an object nor follow a new edge.
    """
    matches = []
    for item in items:
        if (item.get("nature") != "event" or item.get("subjects") or item.get("conclusions")
                or (item.get("scope_type"), item.get("scope_id")) != owner):
            continue
        if _question_hit(item):
            matches.append(item)
    matches.sort(key=lambda m: (m.get("score", 0.0), m.get("last_seen_at") or m.get("created_at", 0)),
                 reverse=True)
    return matches[:2]


def rank_roots(owner, matches, recent, permanent):
    """Rank retrieval hints only. An explicit subject_ref bypasses this path."""
    if not matches.ids or matches.ambiguous:
        return matches
    named = matches.ids if matches.literal else []
    scores = {}
    for item in (*recent, *permanent):
        if (item.get("scope_type"), item.get("scope_id")) != owner or item.get("basis") == "calculated":
            continue
        ref = subjects.primary_ref(item)
        score = item.get("semantic_match", 0)
        if not ref or score < 0.75 or item.get("_root_candidate") is False:
            continue
        sid = int(ref[2:])
        if sid not in named:
            scores[sid] = max(scores.get(sid, 0), score)
    limit = min(2, subjects.ROOT_LIMIT - len(named))
    ranked = sorted(scores, key=scores.get, reverse=True)
    # Do not promote an arbitrary subset of tied candidates to roots.
    if len(ranked) > limit:
        ranked = [sid for sid in ranked[:limit] if scores[sid] > scores[ranked[limit]]]
    roots = list(dict.fromkeys(named + ranked + matches.ids))
    return matches._replace(ids=roots[:subjects.ROOT_LIMIT],
                            partial=matches.partial or len(roots) > subjects.ROOT_LIMIT)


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


def _connections(conn: sqlite3.Connection, seeds: list[dict], now: float, *, revisit=False):
    """Follow event -> belief -> revisions, including promotions, inside one owner.

    Revisited handles may start at an old version, but can only return live rows.
    A conflict is symmetric and only meaningful between still-live beliefs.
    UNION (not UNION ALL) terminates even on duplicate or cyclic edges.
    """
    records = [("memories0", "m0", "AND (scope_type='person' OR scope_verified=1)")]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='memories' AND type='table'").fetchone():
        records.append(("memories", "m1", ""))
    versions = " UNION ALL ".join(f"""
        SELECT memory_uid AS uid, '{prefix}' AS layer, id, scope_type, scope_id, nature,
               (status='active' AND basis IS NOT 'calculated' AND (valid_until IS NULL OR valid_until>:now)) AS live
        FROM {table} WHERE memory_uid IS NOT NULL AND status IN ('active','historical') {scope}
    """ for table, prefix, scope in records)
    return conn.execute(f"""
        WITH RECURSIVE versions AS NOT MATERIALIZED ({versions}),
        walk(seed,uid,scope_type,scope_id) AS (
            SELECT uid, uid, scope_type, scope_id FROM versions
            WHERE (uid,scope_type,scope_id) IN (
                SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]'),
                       json_extract(value,'$[2]') FROM json_each(:seeds)
            ) AND (live OR :revisit)
            UNION
            SELECT w.seed, v.uid, w.scope_type, w.scope_id FROM walk w
            JOIN memory_links l ON l.source_uid=w.uid AND l.relation='supports'
            JOIN versions v ON v.uid=l.target_uid AND v.nature='belief'
              AND v.scope_type=w.scope_type AND v.scope_id=w.scope_id
            UNION
            SELECT w.seed, v.uid, w.scope_type, w.scope_id FROM walk w
            JOIN memory_links l ON l.target_uid=w.uid AND l.relation IN ('corrects','supersedes')
            JOIN versions v ON v.uid=l.source_uid AND (v.nature='belief' OR :revisit)
              AND v.scope_type=w.scope_type AND v.scope_id=w.scope_id
        )
        SELECT w.seed, v.uid, v.layer, v.id, p.uid, p.layer, p.id FROM walk w
        JOIN versions v ON v.uid=w.uid AND v.live AND (v.nature='belief' OR :revisit)
        LEFT JOIN memory_links c ON c.relation='conflicts'
           AND (c.target_uid=w.uid OR c.source_uid=w.uid)
        LEFT JOIN versions p ON p.uid=CASE WHEN c.source_uid=w.uid THEN c.target_uid ELSE c.source_uid END
            AND p.live AND p.scope_type=w.scope_type AND p.scope_id=w.scope_id AND p.nature='belief'
    """, dict(now=now, revisit=revisit, seeds=json.dumps([
        (m["memory_uid"], m["scope_type"], m["scope_id"]) for m in seeds
    ])))


def _fetch_memories(conn, layer, ids, now, *, include_uncovered_events=False):
    if not ids:
        return []
    table = "memories0" if layer == "m0" else "memories"
    verified = "AND (scope_type='person' OR scope_verified=1)" if layer == "m0" else ""
    # An event that supported a now-superseded belief is not a new lead.
    items = [dict(row) for row in conn.execute(f"""
        SELECT * FROM {table} m WHERE id IN (SELECT value FROM json_each(:ids))
        AND (nature='belief' OR (:episodes AND nature='event' AND NOT EXISTS (
            SELECT 1 FROM memory_links l WHERE l.source_uid=m.memory_uid AND l.relation='supports'
        )))
        AND status='active' AND (valid_until IS NULL OR valid_until>:now)
        {verified}
    """, dict(ids=json.dumps(sorted(ids)), now=now, episodes=include_uncovered_events))]
    excluded = reply_only(conn, items, short=layer == "m0")
    return [m for m in items if m["id"] not in excluded]


def _revisited_memories(conn, owner, refs, now, *, attention=None):
    """Resolve exact handles before following their UIDs across revisions and promotions."""
    seeds = []
    origins = {}
    for layer, table in (("m0", "memories0"), ("m1", "memories")):
        ids = [int(ref[3:]) for ref in refs if ref.startswith(layer + ":") and evidence.memory_ref(ref) == ref]
        if not ids:
            continue
        if layer == "m1" and not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone():
            continue
        verified = "AND (scope_type='person' OR scope_verified=1)" if layer == "m0" else ""
        for row in conn.execute(f"""
            SELECT memory_uid,scope_type,scope_id,id FROM {table}
            WHERE id IN (SELECT value FROM json_each(?)) AND scope_type=? AND scope_id=?
              AND memory_uid IS NOT NULL AND basis IS NOT 'calculated' {verified}
              AND (status='historical' OR status='consolidated'
                   OR (status='active' AND (valid_until IS NULL OR valid_until>?)))
        """, (json.dumps(ids), *owner, now)):
            seeds.append(row)
            if attention is not None:
                origins[row["memory_uid"]] = attention[f"{layer}:{row['id']}"]
    ids = {"m0": set(), "m1": set()}
    if seeds:
        for seed, uid, layer, mid, *_ in _connections(conn, seeds, now, revisit=True):
            ids[layer].add(mid)
            if attention is not None:
                attention[uid] = max(attention.get(uid, ()), origins[seed])
    return [_fetch_memories(conn, layer, keys, now, include_uncovered_events=True)
            for layer, keys in ids.items()]


def _attention_links(conn, owner, weights, session_id, turn_id, before_id, now):
    """Resolve attended handles in this scope. Links are ranking hints, not new evidence."""
    links = {ref: (level, ref) for ref, level in weights.items() if ref.startswith(("s:", "m0:", "m1:"))}
    kinds = {"msg": "message", "tool": "tool_result", "source": "source_file", "group": "group_message"}
    requested = {(kinds[tag], key) for tag, _, key in (ref.partition(":") for ref in weights)
                 if tag in kinds}
    if requested and owner.kind == "person" and isinstance(before_id, int):
        try:
            params = source_history.access(conn, owner.id, session_id, turn_id, source="person",
                                           expected_owner=owner.key)
            visible = source_history.visible_originals(conn, params, requested, before_id)
            by_kind = defaultdict(dict)
            for (kind, key), ref in visible.items():
                by_kind[kind][int(key)] = (weights[ref], ref)
            tools = by_kind["tool_result"]
            files = by_kind["source_file"]
            if tools:
                batch = {"person_id": owner.id, "session_id": session_id}
                for mid, fid in source_subjects.consulted_originals(conn, batch, owner, tools).items():
                    files[fid] = max(files.get(fid, ()), tools[mid])
            for fid, objects in source_subjects.for_sources(conn, params, files).items():
                for item in objects:
                    ref = item["subject_ref"]
                    links[ref] = max(links.get(ref, ()), files[fid])
            for kind, origins in by_kind.items():
                if origins:
                    for key, layer, mid in evidence.memories_from_messages(conn, owner, origins, kind=kind):
                        ref = f"{layer}:{mid}"
                        links[ref] = max(links.get(ref, ()), origins[int(key)])
        except ValueError:
            pass  # Session no longer bound; do not use raw originals.
        except sqlite3.Error:
            logger.warning("Attention source index unavailable; retaining direct handles", exc_info=True)
    short, long = _revisited_memories(conn, owner, links, now, attention=links)
    short = [m for m in short if m.get("belief_level") != "synthesis"]
    long = [m for m in long if m.get("belief_level") != "synthesis"]
    subjects.describe(conn, short + long)
    for item in short + long:
        if ref := subjects.primary_ref(item):
            links[ref] = max(links.get(ref, ()), links[item["memory_uid"]])
    return links, short, long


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
    extra = [_fetch_memories(conn, layer, ids, now) for layer, ids in missing.items()]
    known.update((m["memory_uid"], m) for group in extra for m in group)
    for seed, uid, layer, mid, peer, peer_layer, peer_id in links:
        if uid not in known:
            continue
        if seed != uid:
            conclusions = known[seed].setdefault("conclusions", [])
            if uid not in conclusions:
                conclusions.append(uid)
        if peer in known:
            known[uid]["disputed"] = known[peer]["disputed"] = True
            for source, target in ((uid, peer), (peer, uid)):
                peers = known[source].setdefault("alternatives", [])
                if target not in peers:
                    peers.append(target)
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


def expand(conn, owner, ids, query, items, *, short, now, events=True, owned_edges=None,
           bounded=True, include_calculated=False):
    """Collect other aspects while retaining the original hit metadata and ranks."""
    if not ids:
        return items
    known = {m["memory_uid"] for m in items if m.get("memory_uid")}
    rows = subjects.members(conn, owner, ids, short=short, now=now, events=events,
                            owned_edges=owned_edges, bounded=bounded, include_calculated=include_calculated)
    extra = [m for m in rows if m["memory_uid"] not in known]
    incomplete = {m["memory_uid"] for m in rows if m.get("more_facets")}
    if incomplete:
        for item in items:
            if item.get("memory_uid") in incomplete:
                item["more_facets"] = True
    excluded = reply_only(conn, extra, short=short)
    extra = [m for m in extra if m["id"] not in excluded]
    for m in extra:
        m["score"] = relevance(query, m)
        if not short:
            m["effective_strength"] = m.get("strength", 0.0)
            m["tags"] = []
    extra.sort(key=lambda m: (m["score"], m["created_at"]), reverse=True)
    return items + extra


def _focus_facets(conn, owner, ids, query, recent, permanent, now):
    """Expand direct facets and current conflicts, never a second graph hop."""
    direct = {m["memory_uid"] for m in recent + permanent}
    recent = expand(conn, owner, ids, query, recent, short=True, now=now, events=False)
    permanent = expand(conn, owner, ids, query, permanent, short=False, now=now, events=False)
    short, long = follow_beliefs(conn, recent + permanent, now=now)
    items = ordered_memories(recent + short, permanent + long)
    detached = subjects.detached_relations(conn, items)
    subjects.describe(conn, items)
    items.sort(key=lambda m: (m["memory_uid"] in direct, m.get("score", 0), m["created_at"]),
               reverse=True)
    return [m for m in prioritize(items)
            if m.get("memory_uid") and m["memory_uid"] not in detached
            and m.get("belief_level") != "synthesis" and (m["scope_type"], m["scope_id"]) == owner]


def recall_threads(conn, thread_refs, *, person_id, query):
    """Exact handles for a direction independently reopened by this message."""
    owner = MemoryScope.from_key(person_id)
    result = {}
    now = time.time()
    for activity, refs in thread_refs.items():
        links, short, long = _attention_links(conn, owner, dict.fromkeys(refs, 1), "", "", None, now)
        ids = [sid for ref in links if (sid := subjects.resolve(conn, owner, ref)) is not None]
        for m in _focus_facets(conn, owner, ids, query, short, long, now):
            indirect = m["memory_uid"] not in links and subjects.primary_ref(m) not in refs
            result.setdefault(m["memory_uid"], dict(m, thread_id=activity, focus_indirect=indirect,
                                                    discovered_via=f"思路 {activity}"))
    return list(result.values())


def recall_focus(conn, refs, recent, permanent, *, person_id, query, session_id, turn_id, before_id):
    """Search by foreground alone. Reload even semantic hits by scoped, versioned ID."""
    owner = MemoryScope.from_key(person_id)
    now = time.time()
    weights = dict.fromkeys(refs, 2)
    scores = {}
    names = subjects.mentions(conn, owner, query) if query else None
    if names and not names.ambiguous:
        if names.literal:
            weights.update({f"s:{sid}": 2 for sid in names.ids})
        # Short-term recall also returns recent but unrelated rows. Only actual
        # matches can open objects. Resolve a bounded head from each tier.
        for rows, short in ((recent, True), (permanent, False)):
            hits = [m for m in rows if (m.get("scope_type"), m.get("scope_id")) == owner
                    and m.get("belief_level") != "synthesis" and _question_hit(m, query)]
            for m in hits[:subjects.ROOT_LIMIT]:
                if ref := evidence.memory_ref(m["id"], short=short):
                    weights.setdefault(ref, 1)
                    scores[ref] = m.get("score", 0)
    links, short, long = _attention_links(conn, owner, weights, session_id, turn_id, before_id, now)
    for m in short + long:
        m["score"] = scores.get(links[m["memory_uid"]][1], 0)
    ids = [sid for ref in links if (sid := subjects.resolve(conn, owner, ref)) is not None]
    items = _focus_facets(conn, owner, ids, query, short, long, now)
    for m in items:
        direct = links.get(m["memory_uid"])
        subject = subjects.primary_ref(m)
        link = direct or links.get(subject)
        # Opening a memory also opens its subject, not every other activity
        # involving that subject. Keep the distinction for the joint window.
        m["focus_indirect"] = not direct and subject not in weights
        m["focus_origin"] = link[1] if link and link[1] in refs and not m["focus_indirect"] else ""
        m["discovered_via"] = "此前查阅 " + m["focus_origin"] if m["focus_origin"] else "关注方向"
    return items


def rank_chat_memories(primary, focused, *, query, focus, semantic):
    """Rank visible rows for this turn only. Retrieval scores include recency
    and strength, so compare the two queries' actual matches instead.
    """
    def key(m):
        return m["scope_type"], m["scope_id"], m["memory_uid"]

    by_key = {}
    for m in focused:
        k = key(m)
        if k not in by_key or by_key[k].get("focus_indirect"):
            by_key[k] = m
    pool = {}
    for row in primary:
        if not row.get("memory_uid") or row.get("directory_only"):
            continue
        k = key(row)
        if k in pool:
            continue
        pool[k] = row
        if k in by_key:
            other = by_key.pop(k)
            if other.get("focus_indirect"):
                continue
            for field in ("focus_origin", "thread_id"):
                if field in other:
                    row[field] = other[field]
            row["joint_hit"] = True
    # The person, document or another endpoint of a lookup may span many
    # unrelated activities. Don't promote those facets just to fill the budget.
    opened = {subjects.primary_ref(m) for m in pool.values() if m.get("origin_ref")} - {None}
    for k, row in by_key.items():
        if row.get("focus_indirect") and subjects.primary_ref(row) not in opened and not row.get("disputed"):
            incoming, prior = semantic(row)
            if not (_question_hit(dict(row, semantic_match=incoming), query)
                    or _question_hit(dict(row, semantic_match=prior), focus)):
                row["directory_only"] = True
                continue
        pool[k] = row

    def priority(entry):
        k, row = entry
        incoming, prior = semantic(row)
        current = max(relevance(query, row), incoming)
        attended = max(relevance(focus, row), prior) if focus else 0
        origin = row.get("focus_origin") or row.get("attention_ref")
        # A direct reference is more specific than another facet of its object.
        exact = origin and origin == evidence.memory_ref(row["id"], short=row["memory_layer"] == "short_term")
        linked = bool(origin or row.get("thread_id"))
        joint = bool(row.get("joint_hit"))
        # Either route can win. Agreement and a live reference break close
        # matches; neither can displace an explicit request for an aspect.
        requested = bool(row.get("aspect") and _compact(row["aspect"]) in text and k not in by_key)
        strength = max(current, 0.8 * attended) + 0.1 * min(current, attended)
        strength += 0.05 * joint + 0.03 * linked + 0.05 * bool(exact)
        return requested, strength, current, k not in by_key, row.get("nature") == "belief"

    text = _compact(query)
    ordered = [m for _, m in sorted(pool.items(), key=priority, reverse=True)]
    # Don't separate alternatives or promote a supporting episode over its conclusion.
    for index, m in enumerate(prioritize(ordered)):
        m["window_rank"] = index
    return list(by_key.values())


def object_order(items: list[dict], ids: list[int], query: str, *, seeds=False) -> list[dict]:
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
    ranked = sorted(items, key=rank, reverse=True)
    if not seeds:
        return ranked
    # After top-K truncation a previously tied subject may look unique.
    # Only the original selections may seed expansion in complete_window.
    for item in ranked:
        item["_root_candidate"] = subjects.primary_ref(item) in selected
    if len(ids) < 2:
        return ranked
    # Keep one seed per explicitly selected primary before the top-K cut.
    first = {}
    for item in ranked:
        ref = subjects.primary_ref(item)
        if ref in selected:
            first.setdefault(ref, item)
    heads = [first[f"s:{sid}"] for sid in ids if f"s:{sid}" in first]
    head_ids = {m["id"] for m in heads}
    return heads + [m for m in ranked if m["id"] not in head_ids]


def _active_edges(conn, owner, ids, now, *, require_statement=False, include_inferred=True):
    """Incident edges only: no neighbour contents, recursion or semantic search."""
    if not ids:
        return {}
    edges = {}
    for short, table in ((True, "memories0"), (False, "memories")):
        if not short and not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone():
            continue
        verified = "AND (m.scope_type='person' OR m.scope_verified=1)" if short else ""
        rows = conn.execute(f"""
            WITH bound AS (
                SELECT DISTINCT ms.memory_uid FROM json_each(:ids) i
                JOIN memory_subjects ms ON ms.subject_id=i.value AND ms.retired_at IS NULL
            )
            SELECT m.id,m.memory_uid,m.scope_type,m.scope_id,m.nature,m.aspect,m.basis,m.valid_from,
                   p.subject_id AS src,r.subject_id AS dst
            FROM bound b JOIN {table} m ON m.memory_uid=b.memory_uid
            JOIN memory_subjects p ON p.memory_uid=b.memory_uid AND p.retired_at IS NULL
                                   AND COALESCE(p.role,'primary')='primary'
            JOIN memory_subjects r ON r.memory_uid=b.memory_uid AND r.retired_at IS NULL AND r.role='related'
            JOIN subjects s ON s.id=p.subject_id AND s.scope_type=m.scope_type AND s.scope_id=m.scope_id
            JOIN subjects t ON t.id=r.subject_id AND t.scope_type=m.scope_type AND t.scope_id=m.scope_id
            WHERE m.scope_type=:scope AND m.scope_id=:owner AND m.nature='belief'
              AND (m.basis IN ('stated','observed') OR (:infer AND m.basis='inferred'
                   AND m.belief_level='atomic' AND (m.valid_from IS NULL OR m.valid_from<=:now)))
              AND m.state='current' AND m.status='active'
              AND (m.valid_until IS NULL OR m.valid_until>:now) {verified}
              AND (NOT :verify OR m.valid_from IS NULL OR m.valid_from<=:now)
            ORDER BY m.created_at DESC,m.id DESC
        """, dict(ids=json.dumps(list(ids)), scope=owner.kind, owner=owner.id, now=now,
                  verify=require_statement, infer=include_inferred))
        items = [dict(r, ref=evidence.memory_ref(r["id"], short=short)) for r in rows]
        excluded = reply_only(conn, items, short=short)
        observed = {m["ref"]: m["memory_uid"] for m in items if m["basis"] == "observed"}
        backed = {observed[ref] for ref in evidence.document_backed_refs(conn, owner, observed, now)}
        inferred = {m["ref"]: m["memory_uid"] for m in items if m["basis"] == "inferred"}
        backed.update(inferred[r] for r in evidence.inference_backed_refs(conn, owner, inferred, now))
        if require_statement:
            stated = {m["ref"]: m["memory_uid"] for m in items if m["basis"] == "stated"}
            backed.update(stated[r] for r in evidence.statement_backed_refs(conn, owner, stated, now))
        edges.update((m["memory_uid"], m) for m in items if m["id"] not in excluded
                     and ((not require_statement and m["basis"] == "stated") or m["memory_uid"] in backed))
    if not edges:
        return {}
    conflicts = {uid for _, uid, _, _, peer, *_ in _connections(conn, list(edges.values()), now) if peer}
    return {uid: edge for uid, edge in edges.items() if uid not in conflicts}


def active_relations(conn, owner, ids, now, *, require_statement=False):
    # Dream2 requests directly evidenced relations only.
    edges = _active_edges(conn, owner, ids, now, require_statement=require_statement,
                          include_inferred=not require_statement)
    return _incident(edges, ids)


def material_edges(conn, owner, ids, now, *, root_edges=None, linked=None):
    """Only follow relations with visible evidence. Reuse the dialogue's first hop."""
    if root_edges is None:
        return _active_edges(conn, owner, ids, now, require_statement=True).values()
    candidates = [e for e in root_edges.values()
                  if (e["src"] in linked or e["dst"] in linked)
                  and (e["valid_from"] is None or e["valid_from"] <= now)]
    stated = [e["ref"] for e in candidates if e["basis"] == "stated"]
    backed = evidence.statement_backed_refs(conn, owner, stated, now)
    # Observation and inference evidence was checked in _active_edges.
    return [e for e in candidates if e["basis"] != "stated" or e["ref"] in backed]


def _incident(edges, ids):
    incident = defaultdict(list)
    for edge in edges.values():
        src, dst, aspect = edge["src"], edge["dst"], edge["aspect"]
        if src in ids:
            incident[src].append((dst, aspect, False))
        if dst in ids:
            incident[dst].append((src, aspect, True))
    return incident


def _neighbours(items, roots, query, edges, attention):
    """Rank only active, unambiguous edges actually present in the root window."""
    ranked = {}
    for item in items:
        edge = edges.get(item.get("memory_uid"))
        if not edge:
            continue
        left, right = f's:{edge["src"]}', f's:{edge["dst"]}'
        if (left in roots) == (right in roots):
            continue
        other = right if left in roots else left
        item["via_relation"] = other
        score = relevance(query, item)
        rank = (score, attention.get(other, (0,))[0])
        ranked[other] = max(ranked.get(other, ()), rank)
    return sorted(ranked, key=ranked.get, reverse=True)


def _hint_branches(selected, roots, neighbours, edges):
    """Show only the kinds of unseen links, once per visible first-hop branch."""
    branches = {}
    for item in selected:
        via = item.get("via_relation")
        if via and via in neighbours[:4]:
            branches.setdefault(int(via[2:]), item)
    shown = {m.get("memory_uid") for m in selected}
    incident = _incident({uid: e for uid, e in edges.items() if uid not in shown}, branches)
    visible = roots.union(neighbours[:4])
    for sid, edges in incident.items():
        hints = []
        for other, aspect, reverse in edges:
            if f"s:{other}" in visible:
                continue
            hint = ("被关联：" if reverse else "") + aspect[:20]
            if hint not in hints:
                hints.append(hint)
            if len(hints) == 3:
                break
        if hints:
            branches[sid]["unexpanded_relations"] = hints


def _history(conn, owner, anchors, recent, permanent, now, *, include_calculated):
    current = {m["memory_uid"]: m for m in recent + permanent
               if m.get("nature") == "belief" and m.get("memory_uid")
               and (m["scope_type"], m["scope_id"]) == owner}
    rows = subjects.previous_versions(conn, owner, list(current), anchors, now,
                                      include_calculated=include_calculated)
    for layer, items in (("m0", recent), ("m1", permanent)):
        previous = [dict(r, nature="belief", memory_uid=r["uid"]) for r in rows if r["layer"] == layer]
        excluded = reply_only(conn, previous, short=layer == "m0")
        missing = {r["new_id"] for r in rows if r["new_layer"] == layer and r["replaced_by"] not in current}
        for new in _fetch_memories(conn, layer, missing, now):
            if (new["scope_type"], new["scope_id"]) == owner:
                items.append(new)
                current[new["memory_uid"]] = new
        for old in previous:
            if old["id"] not in excluded:
                yield old


def _window_candidates(items, *, roots, neighbours, owned_edges, query, prior, ambiguous, directed, owner,
                       attention, named):
    """Round-robin across objects and tiers. Only the renderer knows text cost."""
    branches = defaultdict(list)
    other = []
    text = _compact(query)
    # Directed lookup can page through all direct edges even when only the
    # leading branches are expanded. Their s: IDs allow a further explicit query.
    selected = roots.union(neighbours if directed else neighbours[:4])
    visited = not selected.isdisjoint(attention)
    for item in items:
        refs = [obj["id"] for obj in item.get("subjects", ())]
        primary = subjects.primary_ref(item)
        via = item.get("via_relation")
        previous = prior.get(item.get("memory_uid"), [])
        former = any(obj["id"] in roots for old in previous for obj in old.get("subjects", ()))
        # Vector seeds respect the same boundary as object lookup: showing an
        # outgoing fact does not make its other endpoint a new branch.
        relation = any(obj.get("role") == "related" for obj in item.get("subjects", ()))
        if relation and not roots.intersection(refs) and not former:
            if item.get("memory_uid") not in owned_edges:
                continue
        branch = via or primary
        if not former and branch not in selected:
            branch = next((ref for ref in refs if ref in selected), None)
        if ambiguous:
            branch = next((ref for ref in refs if ref in roots), None)
        if not branch or (branch not in selected and not former):
            if not refs or item.get("scope_type") == "world":
                other.append(item)
            continue
        if previous:
            item["previous"] = sorted(previous, key=lambda old: relevance(query, old), reverse=True)[:2]
        aspect = _compact(item.get("aspect") or "")
        match = max(relevance(query, item), item.get("semantic_match", 0) * 0.5,
                    relevance(query, item["previous"][0]) if previous else 0)
        exact = attention.get(item.get("memory_uid"))
        level, origin = exact or attention.get(branch, (0, ""))
        if exact:
            item["attention_ref"] = origin
        # Keep the previous ordering when none of the attended items belong here.
        requested = bool(aspect and aspect in text)
        priority = (item.get("nature") == "belief", bool(visited and branch in named),
                    bool(visited and requested), level, bool(exact), bool(via), requested,
                    match, bool(previous), item.get("score", 0))
        branches[branch].append((priority, item))

    for group in branches.values():
        group.sort(key=lambda pair: pair[0], reverse=True)
    groups = sorted(branches.values(), key=lambda group: group[0][0], reverse=True)
    ranked = [group[i][1] for i in range(max(map(len, groups), default=0))
              for group in groups if i < len(group)]
    # An episode can mention the owner of a *different* object. Do not walk
    # from the requested object through its owner into a sibling's evidence.
    visible_claims = {m.get("memory_uid") for m in ranked if m.get("nature") == "belief"}
    ranked = [m for m in ranked if m.get("nature") != "event" or not m.get("conclusions")
              or visible_claims.intersection(m["conclusions"])]
    # Independent episodes are context, not members of any object branch.
    if not directed:
        if ranked:
            ranked.extend(independent_episodes(other, owner))
        else:
            ranked = other
    picked = prioritize(ranked)
    picked.sort(key=lambda m: m.get("nature") != "belief")
    for index, item in enumerate(picked):
        item["window_rank"] = index
        if ambiguous or len(neighbours) > 4 or item.get("more_facets"):
            item["window_notice"] = "ambiguous" if ambiguous else "partial"
    return picked


def dream_overviews(conn, owner, ids, neighbours, shared, params, before_id, now):
    """Same visible, latest inferences for waking recall and Dream2 revision."""
    direct = set(ids)
    linked = [int(ref[2:]) for ref in neighbours[:4]]
    rows = conn.execute("""
        WITH shared(mid) AS (
            SELECT e.memory_id FROM json_each(:shared) q
            JOIN memory_evidence_links e ON e.memory_layer='short_term'
                AND e.evidence_type='message' AND e.evidence_id=CAST(q.value AS TEXT)
        ), candidates(sid) AS (
            SELECT value FROM json_each(:objects)
            UNION
            SELECT b.subject_id FROM shared q
            JOIN memories0 m ON m.id=q.mid AND m.formation_source='dream2'
            JOIN memory_subjects b ON b.memory_uid=m.memory_uid AND b.retired_at IS NULL
        ), ranked AS (
            SELECT m.id, s.id AS sid, s.name, row_number() OVER (
                PARTITION BY s.id, m.aspect ORDER BY m.created_at DESC, m.id DESC
            ) AS version
            FROM candidates c
            JOIN memory_subjects b ON b.subject_id=c.sid AND b.role='primary' AND b.retired_at IS NULL
            JOIN memories0 m ON m.memory_uid=b.memory_uid
            JOIN subjects s ON s.id=b.subject_id AND s.scope_type=m.scope_type AND s.scope_id=m.scope_id
            WHERE m.scope_type=:scope AND m.scope_id=:owner AND m.scope_verified=1
              AND m.formation_source='dream2' AND m.belief_level='synthesis' AND m.basis='inferred'
              AND m.status='staged'
              AND (m.valid_from IS NULL OR m.valid_from<=:now)
        )
        SELECT m.*, r.sid, r.name FROM ranked r JOIN memories0 m ON m.id=r.id
        WHERE r.version=1 AND m.state IN ('current','pending')
          AND (m.valid_until IS NULL OR m.valid_until>:now)
          AND (r.sid IN (SELECT value FROM json_each(:objects)) OR m.id IN (SELECT mid FROM shared))
        ORDER BY r.sid NOT IN (SELECT value FROM json_each(:roots)),
                 r.sid NOT IN (SELECT value FROM json_each(:objects)), m.created_at DESC,m.id DESC
        LIMIT 12
    """, dict(objects=json.dumps(ids + linked), roots=json.dumps(ids), shared=json.dumps(shared),
              scope=owner.kind, owner=owner.id, now=now)).fetchall()
    if not rows:
        return []
    links = defaultdict(list)
    for mid, kind, key in conn.execute("""
            SELECT memory_id,evidence_type,evidence_id FROM memory_evidence_links
            WHERE memory_layer='short_term' AND memory_id IN (SELECT value FROM json_each(?))
            ORDER BY id""", (json.dumps([m["id"] for m in rows]),)):
        links[mid].append((kind, key))
    # Automatic discovery searches person statements only. Checking exact
    # citations also needs the Agent's replies, under the same access scope.
    visible = source_history.visible_originals(
        conn, dict(params, role=""), {link for group in links.values() for link in group}, before_id)
    result = []
    for m in rows:
        sources = links[m["id"]]
        if len(sources) < 2 or not all(k in visible for k in sources):
            continue
        via = "本轮对象" if m["sid"] in direct else "关联对象" if m["sid"] in linked else "共同证据"
        result.append(dict(m, memory_layer="short_term", kind="synthesis", subject=m["name"], discovered_via=via,
                           original_refs=[visible[k] for k in sources]))
    return result


def _evidence_clues(conn, owner, ids, selected, query, now, params, before_id, shared, *, backed=None):
    """One reverse lookup from the original roots; never walk from a new clue."""
    objects = subjects.identities(conn, owner, ids)
    terms = [o["name"] for o in objects] + [a for o in objects for a in o["aliases"]]
    names = [term for term in list(dict.fromkeys(terms))[:source_history.MAX_TERMS]
             if len(subjects.subject_ids(conn, owner, term)) == 1]
    messages = source_history.recall_messages(conn, params, names, shared, before_id)
    if not messages:
        return []
    linked = set()
    matches = {"m0": {}, "m1": {}}
    for source, layer, mid in evidence.memories_from_messages(conn, owner, messages):
        source = int(source)
        linked.add(source)
        matches[layer].setdefault(mid, []).append(source)
    visible = {m.get("memory_uid"): m for m in selected}
    episodes = []
    rows = []
    for layer, origins in matches.items():
        for m in _fetch_memories(conn, layer, origins, now, include_uncovered_events=True):
            uid = m["memory_uid"]
            if (m["scope_type"], m["scope_id"]) != owner or not uid or m["basis"] == "calculated":
                continue
            if m["nature"] == "belief" and m["state"] not in ("current", "pending"):
                continue
            source = min(origins[m["id"]], key=lambda n: (messages[n] != "共同证据", -n))
            # A citation is not a conclusion. Keep each unabsorbed episode separate,
            # even when another episode from the same message supports a belief.
            if uid in visible:
                if m["nature"] == "event":
                    visible[uid]["origin_ref"] = f"msg:{source}"
                elif backed is not None:
                    backed.add(uid)
                continue
            m.update(memory_layer="short_term" if layer == "m0" else "long_term",
                     discovered_via=messages[source], origin_ref=f"msg:{source}")
            visible[uid] = m
            if m["nature"] == "event":
                episodes.append(m)
            else:
                rows.append(m)
    subjects.describe(conn, rows)
    follow_beliefs(conn, rows, now=now)
    rows = [m for m in rows if subjects.primary_ref(m)]
    # Shared evidence is a way to find candidates, not a reason to merge their facts.
    # Use existing retrieval scores for detail vs directory, never to write a binding.
    for m in rows:
        m["score"] = relevance(query, m)
        m["directory_only"] = not m["score"] or m.get("disputed") or any(
            s.get("role") == "related" for s in m["subjects"])
    rows.sort(key=lambda m: (not m["directory_only"], m["score"], m["created_at"]), reverse=True)
    # Missing citations indicate a possible omission, not evidence of a fact.
    raw = [dict(origin_ref=f"msg:{mid}") for mid in sorted(messages.keys() - linked, reverse=True)]
    return episodes + rows[:24] + raw[:3]


def _chat_projection(recent, permanent, clues, query, owner, roots, edges, backed):
    """Defer weak facets, not the direct relationship or its supporting evidence."""
    # For A -> P <- B, reaching P from A does not make all of P's work
    # relevant. Do not apply this to the reverse lookup of A and B from P.
    linked = {f's:{e["dst"]}' for e in edges.values() if f's:{e["src"]}' in roots}
    shared = linked.intersection(f's:{e["dst"]}' for e in edges.values() if f's:{e["src"]}' not in roots)
    if roots and not shared:
        return recent, permanent

    deferred = {}
    supported = set()
    for m in recent + permanent:
        if (m.get("scope_type"), m.get("scope_id")) != owner:
            continue
        direct = any(s["id"] in roots for s in m.get("subjects", ()))
        if direct or m.get("origin_ref") or m.get("memory_uid") in backed or _question_hit(m, query):
            supported.update(m.get("conclusions", ()))
            supported.update(m.get("alternatives", ()))
            continue
        sid = subjects.primary_ref(m)
        if sid and (not roots or sid in shared):
            deferred[m["memory_uid"]] = sid

    def project(group, layer):
        visible = []
        for m in group:
            uid = m.get("memory_uid")
            if uid in deferred and uid not in supported:
                clues.append(dict(m, directory_only=True, directory_ref=deferred[uid], memory_layer=layer))
                continue
            if m.get("nature") == "event" and not m.get("origin_ref") and not _question_hit(m, query):
                targets = m.get("conclusions") or ()
                if targets and all(t in deferred and t not in supported for t in targets):
                    continue
            visible.append(m)
        return visible

    return project(recent, "short_term"), project(permanent, "long_term")


def complete_window(conn, recent: list[dict], permanent: list[dict], query: str, *,
                    person_id=None, rank_extra=None, subject_ref="", include_calculated=False,
                    session_id="", turn_id="", before_id=None, clues=None, chat=False, attention=None):
    """A hit and its conclusion may now be in different stores. Keep IDs separate."""
    if clues is not None:
        clues.clear()
    if not include_calculated:
        recent = [m for m in recent if m.get("basis") != "calculated"]
        permanent = [m for m in permanent if m.get("basis") != "calculated"]
    if person_id is not None and not person_id:
        return [], []
    now = time.time()
    owner = MemoryScope.from_key(person_id) if person_id else None
    if owner:
        def visible(m):
            return ((m.get("scope_type"), m.get("scope_id")) in (owner, WORLD)
                    and m.get("status", "active") == "active"
                    and (m.get("valid_until") is None or m["valid_until"] > now))
        recent = [dict(m) for m in recent if visible(m)]
        permanent = [dict(m) for m in permanent if visible(m)]
    elif not any(m.get("memory_uid") for m in permanent + recent):
        return recent, permanent
    if subject_ref and not owner:
        return [], []
    hits = recent + permanent
    for item in hits:
        # Branches are local to the current roots, never persisted or reused.
        item.pop("via_relation", None)
        item.pop("unexpanded_relations", None)
        item.pop("attention_ref", None)
    subjects.describe(conn, hits)
    owners = [owner] if owner else {MemoryScope(m["scope_type"], m["scope_id"]) for m in hits
                                    if m.get("scope_type") and m.get("scope_id")}
    ids = []
    named = set()
    links = {}
    ambiguous = False
    truncated = False
    for owner in owners:
        if subject_ref:
            sid = subjects.resolve(conn, owner, subject_ref)
            if sid is None:
                return [], []
            target = [sid]
        else:
            mentions = subjects.mentions(conn, owner, query)
            if mentions.literal:
                named = {f"s:{sid}" for sid in mentions.ids}
            matches = rank_roots(owner, mentions, recent, permanent)
            target, ambiguous, truncated = matches.ids, matches.ambiguous, matches.partial
        if not target and not ambiguous:
            # A semantic hit can identify the object even if no name was used.
            # Only a strong match may open an entire branch automatically.
            # Weaker hits are still considered individually below.
            threshold = 0.75 if chat else 0.5
            seeds = [m for m in recent[:2] + permanent[:2] if m.get("semantic_match", 0) >= threshold]
            target = subjects.ids_for(seeds, owner)[:2]
        if (chat and not subject_ref and attention is not None and attention.key == (person_id, session_id)
                and attention.query == query):
            initial = named or {f"s:{sid}" for sid in target}
            weights = attention.select(recent, permanent, initial, ambiguous=ambiguous, named=named)
            if weights and (target or hits):
                links, short, long = _attention_links(conn, owner, weights, session_id, turn_id, before_id, now)
                # Without a name or strong root, open only a unique object independently
                # supported by this question AND a live consultation, never by recency alone.
                if not target:
                    candidates = {subjects.primary_ref(m) for m in hits
                                  if (m.get("scope_type"), m.get("scope_id")) == owner
                                  and links.get(subjects.primary_ref(m), (0,))[0] >= 2
                                  and _question_hit(m, query)}
                    if len(candidates) == 1:
                        initial = candidates
                        target = [int(next(iter(candidates))[2:])]
                # A consulted facet can be older than the bounded member page. It may
                # join an established root, not introduce a new branch by itself.
                known = {m.get("memory_uid") for m in hits}
                for rows, extra in ((recent, short), (permanent, long)):
                    for m in extra:
                        if subjects.primary_ref(m) in initial and m["memory_uid"] not in known:
                            m["score"] = relevance(query, m)
                            rows.append(m)
        if not target:
            continue
        ids.extend(target)
        opts = dict(now=now, bounded=not subject_ref, include_calculated=include_calculated)
        recent = expand(conn, owner, target, query, recent, short=True, **opts)
        permanent = expand(conn, owner, target, query, permanent, short=False, **opts)
    roots = {f"s:{sid}" for sid in ids}
    backed = set()
    neighbours, history = [], []
    branch_edges, owned_edges = {}, set()
    if person_id and ids:
        subjects.describe(conn, recent + permanent)
        if not ambiguous:
            # Traverse from the roots once. Read the neighbours' own claims
            # (including edges) without traversing to their other endpoints.
            root_edges = _active_edges(conn, owner, ids, now)
            neighbours = _neighbours(recent + permanent, roots, query, root_edges, links)
            linked = [int(ref[2:]) for ref in neighbours[:4]]
            branch_edges = _active_edges(conn, owner, linked, now)
            owned_edges = {uid for uid, edge in branch_edges.items() if edge["src"] in linked}
            opts = dict(now=now, owned_edges=owned_edges, include_calculated=include_calculated)
            recent = expand(conn, owner, linked, query, recent, short=True, **opts)
            permanent = expand(conn, owner, linked, query, permanent, short=False, **opts)
            history = list(_history(conn, owner, ids, recent, permanent, now,
                                    include_calculated=include_calculated))
            subjects.describe(conn, history)
        if rank_extra:
            rank_extra([m for m in recent if "semantic_match" not in m])
    short, long = follow_beliefs(conn, permanent + recent, now=now)
    for incoming, selected in ((short, recent), (long, permanent)):
        for m in incoming:
            if selected is permanent:
                m["effective_strength"] = m.get("strength", 0.0)
                m["tags"] = []
            m["score"] = relevance(query, m)
        incoming.sort(key=lambda m: m["score"], reverse=True)
    # Keep provenance for independent visibility switches and evidence references.
    subjects.describe(conn, short + recent + long + permanent)
    recent = prioritize(object_order(short + recent, ids, query))
    permanent = prioritize(object_order(long + permanent, ids, query))
    if person_id and (ids or ambiguous):
        prior = defaultdict(list)
        for old in history:
            prior[old["replaced_by"]].append(old)
        kwargs = dict(roots=roots, neighbours=neighbours, owned_edges=owned_edges,
                      query=query, prior=prior, owner=owner,
                      ambiguous=ambiguous, directed=bool(subject_ref))
        candidates = [dict(m, memory_layer="short_term") for m in recent]
        candidates.extend(dict(m, memory_layer="long_term") for m in permanent)
        detached = subjects.detached_relations(conn, candidates)
        candidates = [m for m in candidates if m.get("memory_uid") not in detached]
        selected = _window_candidates(candidates, **kwargs, attention=links, named=named)
        if truncated:
            for item in selected:
                item.setdefault("window_notice", "partial")
        if neighbours:
            _hint_branches(selected, roots, neighbours, branch_edges)
        if (clues is not None and session_id and owner.kind == "person" and ids
                and not ambiguous):
            try:
                params = source_history.access(conn, owner.id, session_id, turn_id, source="person",
                                               expected_owner=owner.id)
                edges = material_edges(conn, owner, ids, now, root_edges=root_edges, linked=linked)
                clues.extend(source_subjects.directory(conn, params, ids, before_id, edges=edges))
                if not subject_ref:
                    refs = [evidence.memory_ref(m["id"], short=m["memory_layer"] == "short_term")
                            for m in selected if (m["scope_type"], m["scope_id"]) == owner
                            and any(s["id"] in roots for s in m.get("subjects", ()))]
                    shared = evidence.shared_messages(conn, owner, refs[:20], now)
                    clues.extend(_evidence_clues(conn, owner, ids, selected, query, now, params, before_id,
                                                 shared, backed=backed if chat else None))
            except ValueError:
                pass  # No active session matching the current memory owner.
            except sqlite3.Error:
                logger.warning("Evidence lookup unavailable; retaining the original window", exc_info=True)
            else:
                # Only automatic dialogue assembly supplies the current message ID.
                # A memory_search (including one inside a dream) must not feed
                # the model its own inferences as new evidence.
                if before_id and not subject_ref:
                    try:
                        clues.extend(dream_overviews(conn, owner, ids, neighbours, shared, params, before_id, now))
                    except sqlite3.Error:
                        logger.warning("Dream2 overview unavailable; retaining facts", exc_info=True)
                # Preserve overflow branches and strong semantic seeds as pointers only.
                seen = {m.get("memory_uid") for m in selected + clues}
                for m in (() if subject_ref else candidates):
                    sid = m.get("via_relation") or subjects.primary_ref(m)
                    if (not sid or m.get("memory_uid") in seen or m.get("nature") != "belief"
                            or (m["scope_type"], m["scope_id"]) != owner
                            or m.get("basis") == "calculated"
                            or (sid not in neighbours and m.get("semantic_match", 0) < 0.75)):
                        continue
                    seen.add(m["memory_uid"])
                    clues.append(dict(m, directory_only=True, directory_ref=sid))
        recent = [m for m in selected if m["memory_layer"] == "short_term"]
        permanent = [m for m in selected if m["memory_layer"] == "long_term"]
    if chat and owner and clues is not None and not subject_ref and not ambiguous:
        recent, permanent = _chat_projection(recent, permanent, clues, query, owner, roots, branch_edges, backed)
    for m in recent:
        if isinstance(m.get("structured_value"), str):
            m["structured_value"] = json.loads(m["structured_value"] or "{}")
    return recent, permanent


def episode_lines(episodes, *, budget, shown=None):
    """Uncovered evidence is a lead, never an automatic change to an object."""
    from ..base.message_utils import estimate_tokens

    if not episodes:
        return []
    lines = ["【尚未归纳的经历线索】可能补充或修正上面的认知；同一原话不代表同一对象。"]
    pointer = "未展开经历（memory_evidence）："
    remaining = budget - estimate_tokens(lines[0]) - 2
    pending = []
    latest = sorted(episodes, key=lambda e: (e["created_at"], e["id"]), reverse=True)
    for i, m in enumerate(latest):
        ref = evidence.memory_ref(m["id"], short=m["memory_layer"] == "short_term")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["created_at"]))
        line = f'- [{ref}] 记录于 {stamp} · {m["origin_ref"]}：{m["content"]}'
        cost = estimate_tokens(line) + 2
        # Keep at least one usable reference when another episode may not fit.
        reserve = estimate_tokens(pointer + (pending[0] if pending else ref)) + 2
        if cost > remaining or ((pending or i + 1 < len(latest)) and cost + reserve > remaining):
            pending.append(ref)
            continue
        remaining -= cost
        lines.append(line)
        if shown is not None:
            shown.append(m)
    if len(lines) == 1:
        lines = []
        remaining = budget
    if pending:
        refs = pending[:evidence.MAX_REFS]
        while refs:
            hint = pointer + "、".join(refs)
            if estimate_tokens(hint) + 2 <= remaining:
                lines.append(hint)
                break
            refs.pop()
    return lines


def clue_lines(clues, *, budget, omitted=(), shown=None):
    """Shared by automatic and explicit recall; directory entries are not shown facts."""
    from ..base.message_utils import estimate_tokens

    episodes = [row for row in clues if row.get("nature") == "event"]
    lines = episode_lines(episodes, budget=budget // 2, shown=shown)
    if lines:
        budget -= estimate_tokens("\n".join(lines)) + 2
    index = defaultdict(list)
    originals = []
    facts = []
    for row in clues:
        if row.get("belief_level") == "synthesis":
            continue  # Only the dedicated overview section may render inferences.
        if row.get("source_subject"):
            continue
        if not row.get("memory_uid"):
            originals.append(row["origin_ref"])
        elif row.get("nature") != "event":
            facts.append(row)

    def add(line):
        nonlocal budget
        cost = estimate_tokens(line) + 2
        if cost > budget:
            return False
        budget -= cost
        lines.append(line)
        return True

    def note(m):
        sid = m.get("directory_ref") or subjects.primary_ref(m)
        if not sid:
            return
        name = next(s["name"] for s in m["subjects"] if s["id"] == sid)
        index[(sid, name)].append(m["aspect"])

    for m in omitted:
        note(m)
    # Leave room for at least one actionable pointer when the details overflow.
    reserve = min(120, budget // 3)
    budget -= reserve
    header = "【相关线索】同一原话可涉及不同对象，不能据此认定归属。"
    for m in facts:
        if m.get("directory_only"):
            note(m)
            continue
        ref = evidence.memory_ref(m["id"], short=m["memory_layer"] == "short_term")
        state = "待核实" if subjects.needs_verification(m) else "相关认知"
        if m.get("basis") == "inferred":
            state += " · 推断"
        line = (f'- [{ref}] {subjects.label(m)} · {m["aspect"]}（{state}；'
                f'{m["discovered_via"]} {m["origin_ref"]}）{m["content"]}')
        if not add((header + "\n" if header else "") + line):
            note(m)
        else:
            header = ""
            if shown is not None:
                shown.append(m)
    budget += reserve
    for row in clues:
        if sid := row.get("source_subject"):
            via = row.get("via")
            route = (f'经 {via["from"]} —{via["aspect"]}→ {via["to"]} [{via["memory_ref"]}]'
                     if via else "直接关联")
            if via and via.get("basis") == "inferred":
                route += "，关系为推断"
            if row.get("match") == "evidence":
                label = "推断依据" if row["basis"] == "inferred" else "认知依据"
                route = (route + "，" if via else "") + label + "，不代表资料归属"
            add(f'资料线索（{route}，非内容核实）{sid} {row["name"]}：'
                f'{"、".join(row["sources"])}。history_read 重读，history_search(subject_ref="{sid}") 查更多。')
    heading = "【未展开，归属需核实】memory_search 传 subject_ref：\n"
    details = [f'- {sid} {name}：{"、".join(dict.fromkeys(aspects))}' for (sid, name), aspects in index.items()]
    if details and estimate_tokens(heading + "\n".join(details)) + 2 * len(details) > budget:
        heading = "待查 subject_ref："
        details = [f"{sid} {name}" for sid, name in index]
    for detail in details:
        if add(heading + detail):
            heading = ""
    if originals:
        add("未见直接记忆的原话（history_read）：" + "、".join(originals))
    return lines


def ordered_memories(recent, permanent, *, include_calculated=False):
    """Combine eligible candidates without conflating equal IDs from different tables."""
    now = time.time()
    rows = [dict(m, memory_layer=layer) for layer, group in (
        ("short_term", recent), ("long_term", permanent)
    ) for m in group if m.get("status", "active") == "active" and m.get("content")
            and (include_calculated or m.get("basis") != "calculated")
            and (m.get("valid_until") is None or m["valid_until"] > now)]
    rows.sort(key=lambda m: (m.get("basis") == "calculated", m.get("nature") != "belief",
                             m.get("window_rank", float("inf"))))
    seen = set()
    ordered = []
    for row in rows:
        key = (row.get("scope_type"), row.get("scope_id"),
               row.get("memory_uid") or (row["memory_layer"], row.get("id") or row["content"]))
        if key not in seen:
            seen.add(key)
            ordered.append(row)
    return ordered
