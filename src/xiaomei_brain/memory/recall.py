"""Project scoped, current beliefs without rewriting remembered experiences."""

from __future__ import annotations

import json
import sqlite3
import time
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

from .evolution import search_text
from . import subjects
from .scope import MemoryScope, WORLD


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
        text = item.get("text_match", 0.0)
        semantic = max(0.0, item.get("semantic_match", 0.0))
        # Require a strong signal or agreement between the two. Lexical
        # retrieval must still work when the embedding service is offline.
        if text >= 0.35 or semantic >= 0.75 or (text >= 0.2 and semantic >= 0.5):
            matches.append(item)
    matches.sort(key=lambda m: (m.get("score", 0.0), m.get("last_seen_at") or m.get("created_at", 0)),
                 reverse=True)
    return matches[:2]


def _related_claims(items):
    """Co-present nearby facets without deciding they contradict each other."""
    groups = {}
    for m in items:
        if m.get("nature") == "belief" and m.get("basis") != "calculated":
            key = (m["scope_type"], m["scope_id"], subjects.primary_ref(m) or _compact(m["subject"]))
            groups.setdefault(key, []).append(m)
    for values in groups.values():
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
    verified = "AND (scope_type='person' OR scope_verified=1)" if layer == "m0" else ""
    items = [dict(row) for row in conn.execute(f"""
        SELECT * FROM {table} WHERE id IN (SELECT value FROM json_each(:ids))
        AND nature='belief' AND status='active' AND (valid_until IS NULL OR valid_until>:now)
        {verified}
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


def expand(conn, owner, ids, query, items, *, short, now, events=True, facets_only=False,
           bounded=True, include_calculated=False):
    """Collect other aspects while retaining the original hit metadata and ranks."""
    if not ids:
        return items
    known = {m["memory_uid"] for m in items if m.get("memory_uid")}
    rows = subjects.members(conn, owner, ids, short=short, now=now, events=events,
                            facets_only=facets_only, bounded=bounded, include_calculated=include_calculated)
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


def active_relations(conn, owner, ids, now):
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
            SELECT m.id,m.memory_uid,m.scope_type,m.scope_id,m.nature,m.aspect,
                   p.subject_id AS src,r.subject_id AS dst
            FROM bound b JOIN {table} m ON m.memory_uid=b.memory_uid
            JOIN memory_subjects p ON p.memory_uid=b.memory_uid AND p.retired_at IS NULL
                                   AND COALESCE(p.role,'primary')='primary'
            JOIN memory_subjects r ON r.memory_uid=b.memory_uid AND r.retired_at IS NULL AND r.role='related'
            JOIN subjects s ON s.id=p.subject_id AND s.scope_type=m.scope_type AND s.scope_id=m.scope_id
            JOIN subjects t ON t.id=r.subject_id AND t.scope_type=m.scope_type AND t.scope_id=m.scope_id
            WHERE m.scope_type=:scope AND m.scope_id=:owner AND m.nature='belief'
              AND m.basis='stated' AND m.state='current' AND m.status='active'
              AND (m.valid_until IS NULL OR m.valid_until>:now) {verified}
            ORDER BY m.created_at DESC,m.id DESC
        """, dict(ids=json.dumps(list(ids)), scope=owner.kind, owner=owner.id, now=now))
        items = [dict(r) for r in rows]
        excluded = reply_only(conn, items, short=short)
        edges.update((m["memory_uid"], m) for m in items if m["id"] not in excluded)
    if not edges:
        return {}
    conflicts = {uid for _, uid, _, _, peer, *_ in _connections(conn, list(edges.values()), now) if peer}
    incident = defaultdict(list)
    for uid, edge in edges.items():
        if uid in conflicts:
            continue
        src, dst, aspect = edge["src"], edge["dst"], edge["aspect"]
        if src in ids:
            incident[src].append((dst, aspect, False))
        if dst in ids:
            incident[dst].append((src, aspect, True))
    return incident


def _neighbours(items, roots, query):
    """Only explicitly bound, undisputed relationships can introduce objects."""
    ranked = {}
    for item in items:
        if (item.get("state") != "current" or item.get("disputed")
                or item.get("basis") != "stated" or not subjects.primary_ref(item)):
            continue
        related = [s["id"] for s in item["subjects"] if s.get("role") == "related"]
        if len(related) != 1:
            continue
        left, right = subjects.primary_ref(item), related[0]
        if (left in roots) == (right in roots):
            continue
        other = right if left in roots else left
        item["via_relation"] = other
        ranked[other] = max(ranked.get(other, 0), relevance(query, item))
    return sorted(ranked, key=ranked.get, reverse=True)


def _hint_branches(conn, owner, selected, roots, neighbours, now):
    """Show only the kinds of unseen links, once per visible first-hop branch."""
    branches = {}
    for item in selected:
        via = item.get("via_relation")
        if via and via in neighbours[:4]:
            branches.setdefault(int(via[2:]), item)
    incident = active_relations(conn, owner, set(branches), now)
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
        for new in _fetch_beliefs(conn, layer, missing, now):
            if (new["scope_type"], new["scope_id"]) == owner:
                items.append(new)
                current[new["memory_uid"]] = new
        for old in previous:
            if old["id"] not in excluded:
                yield old


def _window_candidates(items, *, roots, neighbours, query, prior, ambiguous, directed, owner):
    """Round-robin across objects and tiers. Only the renderer knows text cost."""
    branches = defaultdict(list)
    other = []
    text = _compact(query)
    # Directed lookup can page through all direct edges even when only the
    # leading branches are expanded. Their s: IDs allow a further explicit query.
    selected = roots.union(neighbours if directed else neighbours[:4])
    for item in items:
        refs = [obj["id"] for obj in item.get("subjects", ())]
        primary = subjects.primary_ref(item)
        via = item.get("via_relation")
        previous = prior.get(item.get("memory_uid"), [])
        former = any(obj["id"] in roots for old in previous for obj in old.get("subjects", ()))
        # A semantic seed can already contain an edge out of a neighbour.
        # Keep that neighbour's own facts, never follow its unrelated edges.
        relation = any(obj.get("role") == "related" for obj in item.get("subjects", ()))
        if relation and not roots.intersection(refs) and not former:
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
        priority = (item.get("nature") == "belief", bool(via), bool(aspect and aspect in text),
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


def complete_window(conn, recent: list[dict], permanent: list[dict], query: str, *,
                    person_id=None, rank_extra=None, subject_ref="", include_calculated=False):
    """A hit and its conclusion may now be in different stores. Keep IDs separate."""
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
    subjects.describe(conn, hits)
    owners = [owner] if owner else {MemoryScope(m["scope_type"], m["scope_id"]) for m in hits
                                    if m.get("scope_type") and m.get("scope_id")}
    ids = []
    ambiguous = False
    for owner in owners:
        if subject_ref:
            sid = subjects.resolve(conn, owner, subject_ref)
            if sid is None:
                return [], []
            target = [sid]
        else:
            target, ambiguous = subjects.mentions(conn, owner, query)
        if not target and not ambiguous:
            # A semantic hit can identify the object even if no name was used.
            seeds = [m for m in recent[:2] if m.get("semantic_match", 0) >= 0.5]
            seeds += [m for m in permanent[:2] if m.get("score", 0) >= 0.75]
            target = subjects.ids_for(seeds, owner)[:2]
        if not target:
            continue
        ids.extend(target)
        opts = dict(now=now, bounded=not subject_ref, include_calculated=include_calculated)
        recent = expand(conn, owner, target, query, recent, short=True, **opts)
        permanent = expand(conn, owner, target, query, permanent, short=False, **opts)
    roots = {f"s:{sid}" for sid in ids}
    neighbours, history = [], []
    if person_id and ids:
        subjects.describe(conn, recent + permanent)
        if not ambiguous:
            # Mark conflicting edges before walking them. Never recurse from a neighbour.
            relations = [m for m in recent + permanent if any(
                obj.get("role") == "related" for obj in m.get("subjects", ()))]
            if relations:
                follow_beliefs(conn, relations, now=now)
                neighbours = _neighbours(relations, roots, query)
            linked = [int(ref[2:]) for ref in neighbours[:4]]
            opts = dict(now=now, facets_only=True, include_calculated=include_calculated)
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
        kwargs = dict(roots=roots, neighbours=neighbours, query=query, prior=prior, owner=owner,
                      ambiguous=ambiguous, directed=bool(subject_ref))
        selected = _window_candidates(
            [dict(m, memory_layer="short_term") for m in recent]
            + [dict(m, memory_layer="long_term") for m in permanent], **kwargs)
        if neighbours:
            _hint_branches(conn, owner, selected, roots, neighbours, now)
        recent = [m for m in selected if m["memory_layer"] == "short_term"]
        permanent = [m for m in selected if m["memory_layer"] == "long_term"]
    for m in recent:
        if isinstance(m.get("structured_value"), str):
            m["structured_value"] = json.loads(m["structured_value"] or "{}")
    _related_claims(recent + permanent)
    return recent, permanent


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
