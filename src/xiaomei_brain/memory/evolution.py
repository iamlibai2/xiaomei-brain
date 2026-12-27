"""Meaning and provenance of ordinary memories, independent of their storage tier."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from .scope import MemoryScope


@dataclass(frozen=True)
class Meaning:
    nature: str
    basis: str = ""
    subject: str = ""
    aspect: str = ""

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
        return cls(nature, basis, subject.strip(), aspect.strip())

    def columns(self, uid: str | None = None) -> tuple[str, ...]:
        return (uid or uuid4().hex, self.nature, self.basis, self.subject, self.aspect,
                "current" if self.nature == "belief" else "")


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
