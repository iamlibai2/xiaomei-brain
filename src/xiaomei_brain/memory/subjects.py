"""Scoped identities for what a memory is about, independent of its storage tier."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from collections import defaultdict
from contextlib import contextmanager

from .scope import MemoryScope


class InvalidBinding(ValueError):
    """Reject just this dependent group of writes."""


@contextmanager
def writing(conn):
    """Explicit commit/rollback also releases the store's coordinated write lock."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def name_key(name: str) -> str:
    """Ignore presentation differences, not punctuation, numbers or word order."""
    return "".join(unicodedata.normalize("NFKC", name).casefold().split())


def ensure_subjects(conn: sqlite3.Connection, table: str) -> None:
    """Index explicitly typed rows once per tier. Never infer a subject from prose."""
    if table not in ("memories", "memories0"):
        raise ValueError("unknown memory table")
    conn.execute("""CREATE TABLE IF NOT EXISTS subjects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope_type TEXT NOT NULL, scope_id TEXT NOT NULL,
        name TEXT NOT NULL, name_key TEXT NOT NULL, created_at REAL NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_subject_name ON subjects(scope_type,scope_id,name_key)")
    conn.execute("""CREATE TABLE IF NOT EXISTS subject_aliases (
        subject_id INTEGER NOT NULL REFERENCES subjects(id),
        alias TEXT NOT NULL, name_key TEXT NOT NULL,
        evidence_id INTEGER NOT NULL, created_at REAL NOT NULL,
        retired_at REAL, retired_by INTEGER
    )""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_subject_alias
                    ON subject_aliases(subject_id,name_key) WHERE retired_at IS NULL""")
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_subjects (
        memory_uid TEXT NOT NULL, subject_id INTEGER NOT NULL REFERENCES subjects(id),
        evidence_id INTEGER, created_at REAL NOT NULL, retired_at REAL, retired_by INTEGER
    )""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_subject
                    ON memory_subjects(memory_uid,subject_id) WHERE retired_at IS NULL""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_subject_memories
                    ON memory_subjects(subject_id,memory_uid) WHERE retired_at IS NULL""")
    ensure_roles(conn)
    verified = "AND (scope_type='person' OR scope_verified=1)" if table == "memories0" else ""
    for uid, kind, owner, name in conn.execute(f"""
        SELECT memory_uid,scope_type,scope_id,subject FROM {table} m
        WHERE nature='belief' AND memory_uid IS NOT NULL AND subject <> ''
          AND status IN ('active','historical') {verified}
          AND NOT EXISTS (SELECT 1 FROM memory_subjects WHERE memory_uid=m.memory_uid)
        ORDER BY id"""):
        bind(conn, MemoryScope(kind, owner), uid, name)


def ensure_roles(conn: sqlite3.Connection) -> None:
    """Old bindings have no role: one primary for beliefs, mentions for events.

    Keep those rows intact, including withdrawn, ambiguous and historical ones.
    """
    if not any(row[1] == "role" for row in conn.execute("PRAGMA table_info(memory_subjects)")):
        conn.execute("""ALTER TABLE memory_subjects ADD COLUMN role TEXT
                        CHECK(role IN ('primary','related','mention'))""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_active_role
                    ON memory_subjects(memory_uid,role)
                    WHERE retired_at IS NULL AND role IN ('primary','related')""")


def subject_ids(conn, owner: MemoryScope, name: str) -> list[int]:
    key = name_key(name)
    return [row[0] for row in conn.execute("""
        SELECT id FROM subjects WHERE scope_type=? AND scope_id=? AND name_key=?
        UNION SELECT s.id FROM subjects s JOIN subject_aliases a ON a.subject_id=s.id
        WHERE s.scope_type=? AND s.scope_id=? AND a.name_key=? AND a.retired_at IS NULL
    """, (*owner, key, *owner, key))]


def resolve(conn, owner: MemoryScope, ref: str) -> int | None:
    if (not isinstance(ref, str) or not ref.startswith("s:") or not ref[2:].isdecimal()
            or len(ref) > 21 or int(ref[2:]) > 2**63 - 1):
        return None
    row = conn.execute("SELECT id FROM subjects WHERE id=? AND scope_type=? AND scope_id=?",
                       (ref[2:], *owner)).fetchone()
    return row[0] if row else None


def same_object(conn, owner: MemoryScope, left: str, right: str) -> bool:
    primary, _ = endpoints(conn, left)
    return bool(primary and primary == endpoints(conn, right)[0]
                and resolve(conn, owner, f"s:{primary}"))


def identify(conn, owner: MemoryScope, name: str, ref: str = "", *, create=False) -> int | None:
    """Only exact, unambiguous names or scoped IDs can identify an endpoint."""
    if not name or owner.kind == "session" or ref == "unresolved":
        return None
    if ref and ref != "new":
        sid = resolve(conn, owner, ref)
        return sid if sid and sid in subject_ids(conn, owner, name) else None
    ids = subject_ids(conn, owner, name) if not ref else []
    if ids:
        return ids[0] if len(ids) == 1 else None
    if create:
        return conn.execute(
            "INSERT INTO subjects(scope_type,scope_id,name,name_key,created_at) VALUES (?,?,?,?,?)",
            (*owner, name, name_key(name), time.time()),
        ).lastrowid
    return None


def endpoints(conn, uid: str) -> tuple[int | None, int | None]:
    """A belief has a direction. Never derive it from insertion or object ID order."""
    rows = conn.execute("""SELECT COALESCE(role,'primary'), subject_id FROM memory_subjects
                           WHERE memory_uid=? AND retired_at IS NULL""", (uid,))
    by_role = {}
    for role, sid in rows:
        if role in ("primary", "related"):
            by_role[role] = None if role in by_role else sid
    return by_role.get("primary"), by_role.get("related")


def stated_target(conn, owner, name: str, ref: str, text: str) -> bool:
    """A new endpoint needs a name in the source. A known ID can resolve a pronoun."""
    if ref == "unresolved":
        return False
    if ref and ref != "new":
        return identify(conn, owner, name, ref) is not None
    if name_key(name) in name_key(text):
        return True
    sid = identify(conn, owner, name, ref)
    if not sid:
        return False
    variants = conn.execute("""
        SELECT name_key FROM subjects WHERE id=?
        UNION SELECT name_key FROM subject_aliases WHERE subject_id=? AND retired_at IS NULL
    """, (sid, sid))
    return any(row[0] in name_key(text) for row in variants)


def missing_relation(conn, owner, raw, quote, stamp) -> bool:
    """Old evidence may add a missing edge, not resurrect or displace one."""
    src = resolve(conn, owner, raw.get("subject_id"))
    dst = resolve(conn, owner, raw.get("related_subject_id"))
    if not src or not dst or src == dst or not isinstance(raw.get("aspect"), str):
        return False
    text = name_key(quote)
    for obj in identities(conn, owner, [src, dst]):
        if not any(name_key(n) in text and subject_ids(conn, owner, n) == [int(obj["id"][2:])]
                   for n in [obj["name"], *obj["aliases"]]):
            return False
    for table in ("memories0", "memories"):
        rows = conn.execute(f"""
            SELECT m.aspect, r.subject_id, COALESCE(m.event_time_end,m.event_time,m.created_at)
            FROM memory_subjects p JOIN {table} m ON m.memory_uid=p.memory_uid
            JOIN memory_subjects r ON r.memory_uid=p.memory_uid AND r.role='related'
            WHERE p.subject_id=? AND COALESCE(p.role,'primary')='primary'
              AND m.scope_type=? AND m.scope_id=? AND m.nature='belief'
        """, (src, *owner))
        for aspect, other, when in rows:
            if name_key(aspect) == name_key(raw["aspect"]) and (other == dst or when > stamp):
                return False
    return True


def relation_in_statement(conn, owner, meaning, text: str, content: str) -> bool:
    """Ground an explicit relation in one message without guessing from co-occurrence.

    This is only the unquoted path. Both names must be present, even for a
    known ID. Require wording of the predicate outside the names too. When
    paraphrasing loses these anchors the reviewer needs an exact quote.
    """
    statement = name_key(text)
    predicate = name_key(content)
    for name, ref in ((meaning.subject, meaning.subject_id),
                      (meaning.related_subject, meaning.related_subject_id)):
        if ref == "unresolved":
            return False
        variants = {name_key(name)}
        sid = identify(conn, owner, name, ref)
        if sid:
            variants = {row[0] for row in conn.execute("""
                SELECT name_key FROM subjects WHERE id=?
                UNION SELECT name_key FROM subject_aliases WHERE subject_id=? AND retired_at IS NULL
            """, (sid, sid)) if row[0] in statement and subject_ids(conn, owner, row[0]) == [sid]}
            if subject_ids(conn, owner, name) == [sid]:
                variants.add(name_key(name))
        # Match a possessive between components, never create an alias for it.
        found = False
        for value in sorted(variants, key=lambda s: (-len(s), s)):
            if not value:
                continue
            predicate = predicate.replace(value, " ")
            if value in statement:
                statement = statement.replace(value, " ")
                found = True
            elif len(value) >= 4:
                for i in range(2, len(value) - 1):
                    form = value[:i] + "的" + value[i:]
                    if form in statement:
                        statement = statement.replace(form, " ")
                        found = True
                        break
        if not found:
            return False
    # Require an action/role anchor from the model's assertion in the source,
    # not an incidental shared character from a name or a role suffix.
    terms = re.findall(r"[一-鿿]+|[^\W_一-鿿]+", meaning.aspect.casefold())
    for term in terms:
        if term in statement and term in predicate:
            return True
        if re.fullmatch(r"[一-鿿]{2,}", term):
            # A shortened verb can still anchor the role ("订了" / "订购人").
            # A shared suffix such as "人" cannot.
            if term[0] in predicate and re.search(term[0] + "[了过着]", statement):
                return True
            if any(term[i:i+2] in statement and term[i:i+2] in predicate for i in range(len(term)-1)):
                return True
    return False


def bind(conn, owner: MemoryScope, uid: str, name: str, ref: str = "", *,
         related: str = "", related_ref: str = "", evidence_id: int | None = None) -> None:
    """Bind both ends in the caller's transaction; do not infer aliases."""
    primary = identify(conn, owner, name, ref, create=True)
    if not primary:
        if related or (ref and ref != "unresolved"):
            raise InvalidBinding("unknown or ambiguous primary subject")
        return
    target = identify(conn, owner, related, related_ref, create=True) if related else None
    if related and (not target or target == primary):
        raise InvalidBinding("relationship requires two distinct, unambiguous subjects")
    for role, sid in (("primary", primary), ("related", target)):
        if sid:
            conn.execute("""INSERT INTO memory_subjects
                            (memory_uid,subject_id,role,evidence_id,created_at)
                            VALUES (?,?,?,?,?)""", (uid, sid, role, evidence_id, time.time()))


def describe(conn, items: list[dict]) -> None:
    """Attach scoped labels in one read. One event can support several subjects."""
    known = {m["memory_uid"]: m for m in items if m.get("memory_uid")}
    if not known:
        return
    rows = conn.execute("""
        WITH wanted(uid) AS (SELECT value FROM json_each(?)),
        related(uid, target) AS (
            SELECT uid, uid FROM wanted
            UNION SELECT uid, target_uid FROM wanted JOIN memory_links ON source_uid=uid
                  WHERE relation='supports'
        )
        SELECT r.uid, s.id, s.name, s.scope_type, s.scope_id, a.alias, ms.role
        FROM related r JOIN memory_subjects ms ON ms.memory_uid=r.target AND ms.retired_at IS NULL
        JOIN subjects s ON s.id=ms.subject_id
        LEFT JOIN subject_aliases a ON a.subject_id=s.id AND a.retired_at IS NULL
        ORDER BY COALESCE(ms.role='related',0), s.id, a.created_at DESC
    """, (json.dumps(list(known)),))
    labels = defaultdict(dict)
    for uid, sid, name, kind, owner, alias, role in rows:
        item = known[uid]
        if (kind, owner) != (item.get("scope_type"), item.get("scope_id")):
            continue
        info = labels[uid].setdefault(sid, {"id": f"s:{sid}", "name": name, "aliases": []})
        if role == "related" and item.get("nature") == "belief":
            info["role"] = "related"
        if alias and alias not in info["aliases"]:
            info["aliases"].append(alias)
    for uid, item in known.items():
        item["subjects"] = list(labels[uid].values())


def identities(conn, owner: MemoryScope, ids: list[int]) -> list[dict]:
    """Include confirmed aliases even when an object has no separate beliefs yet."""
    if not ids:
        return []
    rows = conn.execute("""
        SELECT s.id,s.name,a.alias FROM json_each(?) i JOIN subjects s ON s.id=i.value
        LEFT JOIN subject_aliases a ON a.subject_id=s.id AND a.retired_at IS NULL
        WHERE s.scope_type=? AND s.scope_id=? ORDER BY i.key,a.created_at DESC
    """, (json.dumps(ids), *owner))
    objects = {}
    for sid, name, alias in rows:
        obj = objects.setdefault(sid, {"id": f"s:{sid}", "name": name, "aliases": []})
        if alias:
            obj["aliases"].append(alias)
    return list(objects.values())


def touched(conn, owner: MemoryScope, memory_ids, messages) -> set[int]:
    """Only objects actually bound by this review or named in its alias evidence."""
    rows = conn.execute("""
        WITH touched(sid) AS (
            SELECT ms.subject_id FROM json_each(:ids) i JOIN memories0 m ON m.id=i.value
            JOIN memory_subjects ms ON ms.memory_uid=m.memory_uid AND ms.retired_at IS NULL
            WHERE m.scope_type=:scope AND m.scope_id=:owner
            UNION
            SELECT subject_id FROM subject_aliases WHERE retired_at IS NULL
                AND evidence_id IN (SELECT value FROM json_each(:messages))
        )
        SELECT s.id FROM touched t JOIN subjects s ON t.sid=s.id
        WHERE s.scope_type=:scope AND s.scope_id=:owner
    """, dict(ids=json.dumps(memory_ids), messages=json.dumps([m["id"] for m in messages]),
              scope=owner.kind, owner=owner.id))
    return {r[0] for r in rows}


def label(item: dict) -> str:
    parts = []
    for obj in item.get("subjects", ())[:4]:
        names = "、".join(obj["aliases"][:3])
        prefix = "关联对象 " if obj.get("role") == "related" else ""
        parts.append(f'{prefix}{obj["id"]} {obj["name"]}' + (f"（又称{names}）" if names else ""))
    if item.get("unexpanded_relations") and item.get("via_relation"):
        aspects = "、".join(item["unexpanded_relations"])
        parts.append(f'未展开关联：{aspects}（memory_search 传 subject_ref={item["via_relation"]}）')
    return "；".join(parts)


def primary_ref(item: dict) -> str | None:
    if item.get("nature") != "belief":
        return None
    refs = [obj["id"] for obj in item.get("subjects", ()) if obj.get("role") != "related"]
    return refs[0] if len(refs) == 1 else None


def review_link(conn, owner, change, candidates, messages, *, review_subject_ids=None) -> bool:
    """A new identity can be stated directly; existing IDs must be in scope and exposed."""
    if (not isinstance(change, dict) or owner.kind != "person"
            or change.get("lifetime", "ongoing") != "ongoing"):
        return False
    ref, quote = change.get("subject_id"), change.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return False
    sources = [m["id"] for m in messages if m["role"] == "user" and quote in (m["content"] or "")]
    if len(sources) != 1:
        return False
    if isinstance(ref, str) and ref in candidates:
        ref = primary_ref(candidates[ref])
        if not ref:
            return False
    sid = resolve(conn, owner, ref)
    if ref is not None and (not sid or (sid not in (review_subject_ids or ())
                                        and sid not in ids_for(list(candidates.values()), owner))):
        return False
    evidence = sources[0]
    if not conn.execute("""
            SELECT 1 FROM messages m JOIN conversation_sessions s ON s.session_id=m.session_id
            WHERE m.id=? AND m.role='user' AND instr(m.content,?)>0 AND s.deleted_at IS NULL
              AND ((s.scope_type='person' AND s.scope_id=? AND m.user_id=s.scope_id)
                OR (s.scope_type='conversation' AND 'conversation:'||s.scope_id=?))
        """, (evidence, quote, owner.id, owner.id)).fetchone():
        return False
    op = change.get("operation")
    now = time.time()
    if op in ("alias", "remove_alias"):
        alias = change.get("alias")
        if not isinstance(alias, str) or not 2 <= len(alias.strip()) <= 80:
            return False
        key = name_key(alias)
        if not key or key not in name_key(quote):
            return False
        with writing(conn):
            if not sid:
                # A person need not have an independent belief or an order yet.
                name = change.get("subject")
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                    return False
                name = name.strip()
                if name_key(name) == key or name_key(name) not in name_key(quote):
                    return False
                sid = identify(conn, owner, name, create=op == "alias")
                if not sid:
                    return False
            canonical = conn.execute("SELECT name_key FROM subjects WHERE id=?", (sid,)).fetchone()[0]
            if canonical == key or canonical not in name_key(quote):
                return False
            if op == "remove_alias":
                return conn.execute("""
                    UPDATE subject_aliases SET retired_at=?, retired_by=?
                    WHERE subject_id=? AND name_key=? AND retired_at IS NULL
                """, (now, evidence, sid, key)).rowcount == 1
            if conn.execute("""SELECT 1 FROM subject_aliases WHERE subject_id=? AND name_key=?
                               AND evidence_id=?""", (sid, key, evidence)).fetchone():
                return False  # Replaying an old statement cannot revive a withdrawn alias.
            return conn.execute("""
                INSERT OR IGNORE INTO subject_aliases(subject_id,alias,name_key,evidence_id,created_at)
                VALUES (?,?,?,?,?)
            """, (sid, alias.strip(), key, evidence, now)).rowcount == 1
    memory = change.get("memory")
    item = candidates.get(memory) if isinstance(memory, str) else None
    if (not sid or op not in ("bind", "unbind") or not item or not item.get("memory_uid")
            or (item.get("scope_type"), item.get("scope_id")) != owner):
        return False
    uid = item["memory_uid"]
    with writing(conn):
        primary, related = endpoints(conn, uid)
        role = "mention"
        if item["nature"] == "belief":
            role = change.get("role", "primary")
            if role not in ("primary", "related"):
                return False
            # Only a new, evidenced belief may add/change a relationship. Do
            # not silently turn an existing scalar into an edge or detach half.
            if role == "related" or sid == related or (related and op == "unbind"):
                return False
        if op == "unbind":
            return conn.execute("""
                UPDATE memory_subjects SET retired_at=?, retired_by=?
                WHERE memory_uid=? AND subject_id=? AND retired_at IS NULL AND (role=? OR role IS NULL)
            """, (now, evidence, uid, sid, role)).rowcount == 1
        if role == "primary" and primary:
            conn.execute("""UPDATE memory_subjects SET retired_at=?,retired_by=?
                            WHERE memory_uid=? AND subject_id<>? AND retired_at IS NULL
                              AND COALESCE(role,'primary')='primary'""",
                         (now, evidence, uid, sid))
        return conn.execute("""
            INSERT OR IGNORE INTO memory_subjects(memory_uid,subject_id,evidence_id,created_at,role)
            VALUES (?,?,?,?,?)
        """, (uid, sid, evidence, now, role)).rowcount == 1


def named(conn, owner: MemoryScope, query: str) -> list[int]:
    return mentions(conn, owner, query)[0]


def mentions(conn, owner: MemoryScope, query: str) -> tuple[list[int], bool]:
    """Look up mentions before truncating to the last few dozen memories.

    A partial label is a retrieval hint only. It is never used by bind().
    """
    text = name_key(query)
    if not text:
        return [], False
    # A short distinctive part may occur in the middle of both strings.
    # Use fixed anchors from the question, not an industry vocabulary.
    anchors = {text[i:i+3] for i in range(min(192, len(text)-2))}
    hits = conn.execute("""
        SELECT id, name_key FROM subjects WHERE scope_type=? AND scope_id=?
          AND length(name_key)>=2
        UNION ALL
        SELECT s.id,a.name_key FROM subjects s JOIN subject_aliases a ON a.subject_id=s.id
        WHERE s.scope_type=? AND s.scope_id=? AND a.retired_at IS NULL AND instr(?,a.name_key)>0
    """, (*owner, *owner, text))
    matches = {}
    exact = defaultdict(set)
    for sid, key in hits:
        if key in text:
            exact[key].add(sid)
        score = len(key) + len(anchors) if key in text else len(
            anchors.intersection(key[i:i+3] for i in range(len(key)-2)))
        if score:
            matches[sid] = max(matches.get(sid, 0), score)
    if not matches:
        return [], False
    # Never arbitrarily select one of many tied names.
    best = max(matches.values())
    top = [sid for sid, score in matches.items() if score == best or score > len(anchors)]
    ambiguous = any(len(ids) > 1 for ids in exact.values()) or (not exact and len(top) > 1)
    return (top if len(top) <= 4 else []), ambiguous or len(top) > 4


def ids_for(items: list[dict], owner: MemoryScope) -> list[int]:
    return list(dict.fromkeys(
        int(obj["id"][2:]) for item in items
        if (item.get("scope_type"), item.get("scope_id")) == owner
        for obj in item.get("subjects", ())
    ))


def members(conn, owner: MemoryScope, ids: list[int], *, short: bool, now: float,
            events: bool = False, facets_only: bool = False, bounded: bool = True,
            include_calculated: bool = False) -> list[dict]:
    """Fetch bounded live candidates by object, not by vector rank or current tier."""
    if not ids:
        return []
    table = "memories0" if short else "memories"
    if not short and not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
    ).fetchone():
        return []
    verified = "AND (m.scope_type='person' OR m.scope_verified=1)" if short else ""
    # An old episode can remain valuable even if its original conclusion was corrected.
    links = """
        UNION SELECT l.source_uid, b.sid FROM bound b
              JOIN memory_links l ON l.target_uid=b.uid AND l.relation='supports'
    """ if events else ""
    # Even after detachment, the old relationship text is not a scalar facet.
    facets = """AND NOT EXISTS (
        SELECT 1 FROM memory_subjects r WHERE r.memory_uid=ms.memory_uid
        AND r.role='related'
    )""" if facets_only else ""
    rows = conn.execute(f"""
        WITH bound(uid,sid) AS (
            SELECT ms.memory_uid,s.id FROM json_each(:ids) i JOIN subjects s ON s.id=i.value
            JOIN memory_subjects ms ON ms.subject_id=s.id AND ms.retired_at IS NULL
            WHERE s.scope_type=:scope AND s.scope_id=:owner {facets}
        ), linked(uid,sid) AS (SELECT uid,sid FROM bound {links}),
        ranked AS (
            SELECT m.id, count(*) OVER (PARTITION BY l.sid,m.nature) AS total, row_number() OVER (
                PARTITION BY l.sid,m.nature ORDER BY m.created_at DESC,m.id DESC
            ) AS pos FROM linked l JOIN {table} m ON m.memory_uid=l.uid
            WHERE m.scope_type=:scope AND m.scope_id=:owner AND m.status='active'
              AND (:include_calculated OR m.basis IS NOT 'calculated')
              AND (m.valid_until IS NULL OR m.valid_until>:now) {verified}
              AND (m.nature='belief' OR (:events AND m.nature='event'))
        )
        SELECT m.*, r.more_facets FROM {table} m JOIN (
            SELECT id, MAX(:bounded AND total>32) AS more_facets
            FROM ranked WHERE NOT :bounded OR pos<=32 GROUP BY id
        ) r ON r.id=m.id
    """, dict(scope=owner.kind, owner=owner.id, ids=json.dumps(ids),
              now=now, events=events, bounded=bounded, include_calculated=include_calculated))
    return [dict(r) for r in rows]


def previous_versions(conn, owner: MemoryScope, current: list[str], anchors: list[int], now: float,
                      *, include_calculated: bool = False):
    """One revision back, including the former end of a reassigned relationship.

    The old row is context for its replacement, never a new traversal seed.
    Both versions must still have the same authorised primary binding.
    """
    if not current and not anchors:
        return []
    tiers = [("memories0", "m0", "AND (m.scope_type='person' OR m.scope_verified=1)")]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
        tiers.append(("memories", "m1", ""))
    versions = " UNION ALL ".join(f"""
        SELECT m.memory_uid AS uid,m.id,'{layer}' AS layer,m.content,m.state,m.status,m.event_time,
               m.subject,m.aspect,m.basis,m.created_at,m.scope_type,m.scope_id,ms.subject_id AS sid
        FROM {table} m JOIN memory_subjects ms ON ms.memory_uid=m.memory_uid
        JOIN subjects s ON s.id=ms.subject_id AND s.scope_type=m.scope_type AND s.scope_id=m.scope_id
        WHERE m.scope_type=:scope AND m.scope_id=:owner AND m.nature='belief' {verified}
          AND (:include_calculated OR m.basis IS NOT 'calculated')
          AND ms.retired_at IS NULL AND COALESCE(ms.role,'primary')='primary'
          AND ((m.status='active' AND (m.valid_until IS NULL OR m.valid_until>:now))
               OR (m.status='historical' AND m.state IN ('corrected','superseded')))
    """ for table, layer, verified in tiers)
    return conn.execute(f"""
        WITH versions AS NOT MATERIALIZED ({versions}),
        edges AS (
            SELECT l.source_uid,l.target_uid FROM json_each(:current) i
              JOIN memory_links l ON l.source_uid=i.value AND l.relation IN ('corrects','supersedes')
            UNION
            SELECT l.source_uid,l.target_uid FROM json_each(:anchors) i
              JOIN memory_subjects r ON r.subject_id=i.value AND r.role='related' AND r.retired_at IS NULL
              JOIN memory_links l ON l.target_uid=r.memory_uid AND l.relation IN ('corrects','supersedes')
        )
        SELECT old.*,new.uid AS replaced_by,new.layer AS new_layer,new.id AS new_id
        FROM edges e JOIN versions old ON old.uid=e.target_uid AND old.status='historical'
        JOIN versions new ON new.uid=e.source_uid AND new.status='active' AND new.sid=old.sid
        ORDER BY old.created_at DESC LIMIT 32
    """, dict(scope=owner.kind, owner=owner.id, current=json.dumps(current),
              anchors=json.dumps(anchors), now=now, include_calculated=include_calculated)).fetchall()
