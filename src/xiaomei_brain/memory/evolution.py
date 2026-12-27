"""Meaning and provenance of ordinary memories, independent of their storage tier."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .evidence import person_evidence_time
from .scope import MemoryScope
from . import subjects


@dataclass(frozen=True)
class Meaning:
    nature: str
    basis: str = ""
    subject: str = ""
    aspect: str = ""
    state: str = "current"
    # A hint for binding a new memory, not part of the original assertion.
    subject_id: str = field(default="", compare=False)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Meaning | None:
        """Missing nature is the legacy protocol, not evidence of an event."""
        nature = raw.get("nature")
        if nature is None:
            return None
        if nature == "event":
            return cls("event")
        basis = raw.get("basis")
        if nature != "belief" or basis not in ("stated", "observed", "calculated", "inferred"):
            raise ValueError("invalid memory nature or basis")
        subject, aspect = raw.get("subject"), raw.get("aspect")
        if not all(isinstance(v, str) and v.strip() for v in (subject, aspect)):
            raise ValueError("a belief needs a subject and aspect")
        state = raw.get("state") or "current"
        if state not in ("current", "pending"):
            raise ValueError("invalid belief state")
        ref = raw.get("subject_id") or ""
        return cls(nature, basis, subject.strip(), aspect.strip(), state,
                   ref if isinstance(ref, str) else "unresolved")

    def columns(self, uid: str | None = None) -> tuple[str, ...]:
        return (uid or uuid4().hex, self.nature, self.basis, self.subject, self.aspect,
                self.state if self.nature == "belief" else "")


def ensure_evolution_schema(conn: sqlite3.Connection, table: str) -> None:
    """Only new, explicitly typed memories receive an identity. Never infer old semantics."""
    if table not in ("memories0", "memories"):
        raise ValueError("unknown memory table")
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, kind in (
        ("memory_uid", "TEXT"), ("nature", "TEXT"), ("basis", "TEXT"),
        ("subject", "TEXT"), ("aspect", "TEXT"), ("state", "TEXT"),
        ("valid_from", "REAL"), ("valid_until", "REAL"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_uid "
                 f"ON {table}(memory_uid) WHERE memory_uid IS NOT NULL")
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_links (
        source_uid TEXT NOT NULL,
        target_uid TEXT NOT NULL,
        relation TEXT NOT NULL CHECK(relation IN ('supports','supersedes','corrects','conflicts')),
        created_at REAL NOT NULL,
        CHECK(source_uid <> target_uid),
        PRIMARY KEY(source_uid, target_uid, relation)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_memory_links_target
                    ON memory_links(target_uid, relation)""")


def _live_memories(conn: sqlite3.Connection) -> str:
    """Resolve public refs only inside the current owner, on both sides of a link."""
    rows = """SELECT id, 'm0:' || id AS ref, memory_uid AS uid, nature
              FROM memories0
              WHERE scope_type=:scope AND scope_id=:owner AND memory_uid IS NOT NULL
                AND (scope_type='person' OR scope_verified=1)
                AND status='active' AND expires_at>:now"""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
        rows += """ UNION ALL SELECT id, 'm1:' || id, memory_uid, nature
                    FROM memories WHERE scope_type=:scope AND scope_id=:owner
                      AND memory_uid IS NOT NULL AND status='active'
                      AND (valid_until IS NULL OR valid_until>:now)"""
    return rows


def _belief(conn: sqlite3.Connection, owner: MemoryScope, ref: str, now: float) -> sqlite3.Row | None:
    layer, _, number = ref.partition(":")
    if layer not in ("m0", "m1") or not number.isdecimal():
        return None
    table = "memories0" if layer == "m0" else "memories"
    live = ("AND expires_at>:now AND (scope_type='person' OR scope_verified=1)"
            if layer == "m0" else "")
    return conn.execute(f"""
        SELECT id, memory_uid, basis, content, event_time_end, event_time, created_at,
               COALESCE(valid_from, event_time_end, event_time, created_at) AS since
        FROM {table}
        WHERE id=:id AND scope_type=:scope AND scope_id=:owner
          AND nature='belief' AND state IN ('current','pending') AND memory_uid IS NOT NULL
          AND status='active' AND (valid_until IS NULL OR valid_until>:now) {live}
    """, dict(id=number, scope=owner.kind, owner=owner.id, now=now)).fetchone()


def revise_belief(
    conn: sqlite3.Connection, owner: MemoryScope, old: str, new: str,
    relation: str, person_messages: set[str],
) -> bool:
    """Record a reviewed change of understanding, not a rewrite of the original."""
    if owner.kind != "person" or old == new or relation not in ("supersedes", "corrects", "conflicts"):
        return False
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        before = _belief(conn, owner, old, now)
        after = _belief(conn, owner, new, now)
        if (not before or not after or before["content"] == after["content"]
                or before["memory_uid"] == after["memory_uid"] or after["basis"] == "inferred"):
            conn.rollback()
            return False
        # A scope may contain many customers. Correct the binding before
        # allowing one object's new evidence to retire another object's fact.
        if not subjects.same_object(conn, owner, before["memory_uid"], after["memory_uid"]):
            conn.rollback()
            return False
        stamp = person_evidence_time(conn, owner.id, new, person_messages)
        previous = before["event_time_end"] or before["event_time"] or before["created_at"]
        if not stamp or stamp <= previous:
            conn.rollback()
            return False
        # A joint source can include the later reply. Only the person's statement
        # establishes ordering, but the version starts once both sources exist.
        effective_at = max(stamp, after["since"])
        linked = conn.execute(
            """INSERT OR IGNORE INTO memory_links(source_uid,target_uid,relation,created_at)
               VALUES (?,?,?,?)""", (after["memory_uid"], before["memory_uid"], relation, now),
        )
        if linked.rowcount != 1:
            conn.rollback()
            return False
        if relation != "conflicts":
            table = "memories0" if old.startswith("m0:") else "memories"
            state = "superseded" if relation == "supersedes" else "corrected"
            conn.execute(f"""
                UPDATE {table} SET status='historical', state=?, valid_until=?,
                    valid_from=COALESCE(valid_from, ?)
                WHERE id=? AND memory_uid=?""",
                (state, effective_at, before["since"], before["id"], before["memory_uid"]),
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def link_support(conn: sqlite3.Connection, owner: MemoryScope, event: str, belief: str) -> bool:
    """An event may support a belief, never a substituted quote or expanded visibility."""
    live = _live_memories(conn)
    params = dict(scope=owner.kind, owner=owner.id, event=event, belief=belief, now=time.time())
    try:
        cursor = conn.execute(
            f"""INSERT OR IGNORE INTO memory_links(source_uid,target_uid,relation,created_at)
                WITH live AS NOT MATERIALIZED ({live})
                SELECT a.uid, b.uid, 'supports', :now FROM live a JOIN live b
                WHERE a.id=substr(:event, 4) AND a.ref=:event AND a.nature='event'
                  AND b.id=substr(:belief, 4) AND b.ref=:belief AND b.nature='belief'""",
            params,
        )
        conn.commit()
        return cursor.rowcount == 1
    except Exception:
        conn.rollback()
        raise


def supporting_events(conn: sqlite3.Connection, owner: MemoryScope, belief: str) -> list[str]:
    """Return live event references, including after either end was consolidated."""
    rows = conn.execute(
        f"""WITH live AS NOT MATERIALIZED ({_live_memories(conn)})
            SELECT a.ref FROM live b JOIN memory_links l ON l.target_uid=b.uid
            JOIN live a ON l.source_uid=a.uid
            WHERE b.id=substr(:belief, 4) AND b.ref=:belief AND b.nature='belief' AND a.nature='event'
              AND l.relation='supports' ORDER BY l.created_at, a.ref""",
        dict(scope=owner.kind, owner=owner.id, belief=belief, now=time.time()),
    )
    return [r[0] for r in rows]


def search_text(content: str, subject: str | None, aspect: str | None) -> str:
    """Include the object of terse conclusions without rewriting their evidence."""
    return " ".join([part for part in (subject, aspect) if part and part not in content] + [content])
