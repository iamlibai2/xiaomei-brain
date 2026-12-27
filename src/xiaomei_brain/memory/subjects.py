"""Scoped identities for what a memory is about, independent of its storage tier."""

from __future__ import annotations

import json
import sqlite3
import time
import unicodedata
from collections import defaultdict

from .scope import MemoryScope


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
    verified = "AND (scope_type='person' OR scope_verified=1)" if table == "memories0" else ""
    for uid, kind, owner, name in conn.execute(f"""
        SELECT memory_uid,scope_type,scope_id,subject FROM {table} m
        WHERE nature='belief' AND memory_uid IS NOT NULL AND subject <> ''
          AND status IN ('active','historical') {verified}
          AND NOT EXISTS (SELECT 1 FROM memory_subjects WHERE memory_uid=m.memory_uid)
        ORDER BY id"""):
        bind(conn, MemoryScope(kind, owner), uid, name)


def subject_ids(conn, owner: MemoryScope, name: str) -> list[int]:
    key = name_key(name)
    return [row[0] for row in conn.execute("""
        SELECT id FROM subjects WHERE scope_type=? AND scope_id=? AND name_key=?
        UNION SELECT s.id FROM subjects s JOIN subject_aliases a ON a.subject_id=s.id
        WHERE s.scope_type=? AND s.scope_id=? AND a.name_key=? AND a.retired_at IS NULL
    """, (*owner, key, *owner, key))]


def resolve(conn, owner: MemoryScope, ref: str) -> int | None:
    if not isinstance(ref, str) or not ref.startswith("s:") or not ref[2:].isdecimal():
        return None
    row = conn.execute("SELECT id FROM subjects WHERE id=? AND scope_type=? AND scope_id=?",
                       (ref[2:], *owner)).fetchone()
    return row[0] if row else None


def same_object(conn, owner: MemoryScope, left: str, right: str) -> bool:
    return bool(conn.execute("""
        SELECT 1 FROM memory_subjects a JOIN memory_subjects b ON a.subject_id=b.subject_id
        JOIN subjects s ON s.id=a.subject_id
        WHERE a.memory_uid=? AND b.memory_uid=? AND a.retired_at IS NULL AND b.retired_at IS NULL
          AND s.scope_type=? AND s.scope_id=?
    """, (left, right, *owner)).fetchone())


def bind(conn, owner: MemoryScope, uid: str, name: str, ref: str = "") -> None:
    """Within the caller's write transaction. A mention does not teach an alias."""
    if not name or owner.kind == "session" or ref == "unresolved":
        return
    if ref and ref != "new":
        sid = resolve(conn, owner, ref)
        if not sid:
            return
    else:
        ids = subject_ids(conn, owner, name) if not ref else []
        if len(ids) > 1:
            return
        sid = ids[0] if ids else conn.execute(
            "INSERT INTO subjects(scope_type,scope_id,name,name_key,created_at) VALUES (?,?,?,?,?)",
            (*owner, name, name_key(name), time.time()),
        ).lastrowid
    conn.execute("INSERT OR IGNORE INTO memory_subjects(memory_uid,subject_id,created_at) VALUES (?,?,?)",
                 (uid, sid, time.time()))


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
        SELECT r.uid, s.id, s.name, s.scope_type, s.scope_id, a.alias
        FROM related r JOIN memory_subjects ms ON ms.memory_uid=r.target AND ms.retired_at IS NULL
        JOIN subjects s ON s.id=ms.subject_id
        LEFT JOIN subject_aliases a ON a.subject_id=s.id AND a.retired_at IS NULL
        ORDER BY s.id, a.created_at DESC
    """, (json.dumps(list(known)),))
    labels = defaultdict(dict)
    for uid, sid, name, kind, owner, alias in rows:
        item = known[uid]
        if (kind, owner) != (item.get("scope_type"), item.get("scope_id")):
            continue
        info = labels[uid].setdefault(sid, {"id": f"s:{sid}", "name": name, "aliases": []})
        if alias and alias not in info["aliases"]:
            info["aliases"].append(alias)
    for uid, item in known.items():
        item["subjects"] = list(labels[uid].values())


def label(item: dict) -> str:
    parts = []
    for obj in item.get("subjects", ())[:4]:
        names = "、".join(obj["aliases"][:3])
        parts.append(f'{obj["id"]} {obj["name"]}' + (f"（又称{names}）" if names else ""))
    return "；".join(parts)


def review_link(conn, owner, change, candidates, messages) -> bool:
    """Accept only an exposed object + an exact original statement in this review."""
    if not isinstance(change, dict) or owner.kind != "person":
        return False
    ref, quote = change.get("subject_id"), change.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return False
    sources = [m["id"] for m in messages if m["role"] == "user" and quote in (m["content"] or "")]
    sid = resolve(conn, owner, ref)
    if len(sources) != 1 or not sid or sid not in ids_for(list(candidates.values()), owner):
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
        if key not in name_key(quote):
            return False
        with conn:
            if op == "remove_alias":
                return conn.execute("""
                    UPDATE subject_aliases SET retired_at=?, retired_by=?
                    WHERE subject_id=? AND name_key=? AND retired_at IS NULL
                """, (now, evidence, sid, key)).rowcount == 1
            name = conn.execute("SELECT name_key FROM subjects WHERE id=?", (sid,)).fetchone()[0]
            if name == key or name not in name_key(quote):
                return False
            return conn.execute("""
                INSERT OR IGNORE INTO subject_aliases(subject_id,alias,name_key,evidence_id,created_at)
                VALUES (?,?,?,?,?)
            """, (sid, alias.strip(), key, evidence, now)).rowcount == 1
    memory = change.get("memory")
    item = candidates.get(memory) if isinstance(memory, str) else None
    if (op not in ("bind", "unbind") or not item or not item.get("memory_uid")
            or (item.get("scope_type"), item.get("scope_id")) != owner):
        return False
    uid = item["memory_uid"]
    with conn:
        if op == "unbind":
            return conn.execute("""
                UPDATE memory_subjects SET retired_at=?, retired_by=?
                WHERE memory_uid=? AND subject_id=? AND retired_at IS NULL
            """, (now, evidence, uid, sid)).rowcount == 1
        if item["nature"] == "belief":
            # A belief has one subject. Correct the binding, never the recorded label.
            conn.execute("""UPDATE memory_subjects SET retired_at=?,retired_by=?
                            WHERE memory_uid=? AND subject_id<>? AND retired_at IS NULL""",
                         (now, evidence, uid, sid))
        return conn.execute("""
            INSERT OR IGNORE INTO memory_subjects(memory_uid,subject_id,evidence_id,created_at)
            VALUES (?,?,?,?)
        """, (uid, sid, evidence, now)).rowcount == 1


def named(conn, owner: MemoryScope, query: str) -> list[int]:
    """Look up mentions before truncating to the last few dozen memories.

    A partial label is a retrieval hint only. It is never used by bind().
    """
    text = name_key(query)
    if not text:
        return []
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
    for sid, key in hits:
        score = len(key) + len(anchors) if key in text else len(
            anchors.intersection(key[i:i+3] for i in range(len(key)-2)))
        if score:
            matches[sid] = max(matches.get(sid, 0), score)
    if not matches:
        return []
    # Never arbitrarily select one of many tied names.
    best = max(matches.values())
    top = [sid for sid, score in matches.items() if score == best or score > len(anchors)]
    return top if len(top) <= 4 else []


def ids_for(items: list[dict], owner: MemoryScope) -> list[int]:
    return list(dict.fromkeys(
        int(obj["id"][2:]) for item in items
        if (item.get("scope_type"), item.get("scope_id")) == owner
        for obj in item.get("subjects", ())
    ))


def members(conn, owner: MemoryScope, ids: list[int], *, short: bool, now: float,
            events: bool = False) -> list[dict]:
    """Fetch bounded live candidates by object, not by vector rank or current tier."""
    if not ids:
        return []
    table = "memories0" if short else "memories"
    if not short and not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
    ).fetchone():
        return []
    expiry = "AND m.expires_at>:now AND (m.scope_type='person' OR m.scope_verified=1)" if short else ""
    # An old episode can remain valuable even if its original conclusion was corrected.
    links = """
        UNION SELECT l.source_uid, b.sid FROM bound b
              JOIN memory_links l ON l.target_uid=b.uid AND l.relation='supports'
    """ if events else ""
    rows = conn.execute(f"""
        WITH bound(uid,sid) AS (
            SELECT ms.memory_uid,s.id FROM json_each(:ids) i JOIN subjects s ON s.id=i.value
            JOIN memory_subjects ms ON ms.subject_id=s.id AND ms.retired_at IS NULL
            WHERE s.scope_type=:scope AND s.scope_id=:owner
        ), linked(uid,sid) AS (SELECT uid,sid FROM bound {links}),
        ranked AS (
            SELECT m.id, row_number() OVER (
                PARTITION BY l.sid,m.nature ORDER BY m.created_at DESC,m.id DESC
            ) AS pos FROM linked l JOIN {table} m ON m.memory_uid=l.uid
            WHERE m.scope_type=:scope AND m.scope_id=:owner AND m.status='active'
              AND (m.valid_until IS NULL OR m.valid_until>:now) {expiry}
              AND (m.nature='belief' OR (:events AND m.nature='event'))
        )
        SELECT * FROM {table} WHERE id IN (SELECT id FROM ranked WHERE pos<=32)
    """, dict(scope=owner.kind, owner=owner.id, ids=json.dumps(ids),
              now=now, events=events))
    return [dict(r) for r in rows]
