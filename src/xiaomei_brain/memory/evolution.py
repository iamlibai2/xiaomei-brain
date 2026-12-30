"""Meaning and provenance of ordinary memories, independent of their storage tier."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .evidence import episode_sources, evidence_time, person_evidence_time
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
    related_subject: str = field(default="", compare=False)
    related_subject_id: str = field(default="", compare=False)
    evidence_id: int | None = field(default=None, compare=False)
    belief_level: str = "atomic"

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
        related = raw.get("related_subject", "")
        target = raw.get("related_subject_id", "")
        if (not isinstance(related, str) or not isinstance(target, str)
                or (target and not related.strip())):
            raise ValueError("invalid related subject")
        return cls(nature, basis, subject.strip(), aspect.strip(), state,
                   ref if isinstance(ref, str) else "unresolved", related.strip(), target)

    def bind(self, conn, owner: MemoryScope, uid: str) -> None:
        if self.nature == "belief":
            subjects.bind(conn, owner, uid, self.subject, self.subject_id,
                          related=self.related_subject, related_ref=self.related_subject_id,
                          evidence_id=self.evidence_id)

    def matches_binding(self, conn, owner: MemoryScope, uid: str) -> bool:
        primary, related = subjects.endpoints(conn, uid)
        if not primary or primary != subjects.identify(conn, owner, self.subject, self.subject_id):
            return False
        if not self.related_subject:
            return related is None
        return bool(related and related == subjects.identify(
            conn, owner, self.related_subject, self.related_subject_id))

    def same_occurrence(self, conn, owner: MemoryScope, uid: str) -> bool:
        """Same exact source and text: a repeated 'new' is not a new identity."""
        if self.nature != "belief":
            return True
        primary, related = subjects.endpoints(conn, uid)
        for name, ref, sid in ((self.subject, self.subject_id, primary),
                               (self.related_subject, self.related_subject_id, related)):
            if not name:
                return sid is None
            if ref in ("new", "", "unresolved"):
                if sid and sid not in subjects.subject_ids(conn, owner, name):
                    return False
                if not sid and ref == "new":
                    return False
            elif not sid or sid != subjects.resolve(conn, owner, ref):
                return False
        return related is not None

    def columns(self, uid: str | None = None) -> tuple[str | None, ...]:
        return (uid or uuid4().hex, self.nature, self.basis, self.subject, self.aspect,
                self.state if self.nature == "belief" else "",
                self.belief_level if self.nature == "belief" else None)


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
    if "belief_level" not in columns:
        conn.execute(f"""ALTER TABLE {table} ADD COLUMN belief_level TEXT
                         CHECK(belief_level IN ('atomic','synthesis'))""")
        conn.execute(f"UPDATE {table} SET belief_level='atomic' WHERE nature='belief'")
    conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_uid "
                 f"ON {table}(memory_uid) WHERE memory_uid IS NOT NULL")
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_links (
        source_uid TEXT NOT NULL,
        target_uid TEXT NOT NULL,
        relation TEXT NOT NULL CHECK(relation IN ('supports','supersedes','corrects','conflicts')),
        created_at REAL NOT NULL,
        reason TEXT,
        CHECK(source_uid <> target_uid),
        PRIMARY KEY(source_uid, target_uid, relation)
    )""")
    if not any(r[1] == "reason" for r in conn.execute("PRAGMA table_info(memory_links)")):
        conn.execute("ALTER TABLE memory_links ADD COLUMN reason TEXT")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_memory_links_target
                    ON memory_links(target_uid, relation)""")


def _live_memories(conn: sqlite3.Connection) -> str:
    """Resolve public refs only inside the current owner, on both sides of a link."""
    rows = """SELECT id, 'm0:' || id AS ref, memory_uid AS uid, nature
              FROM memories0
              WHERE scope_type=:scope AND scope_id=:owner AND memory_uid IS NOT NULL
                AND (scope_type='person' OR scope_verified=1)
                AND status='active' AND (valid_until IS NULL OR valid_until>:now)"""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
        rows += """ UNION ALL SELECT id, 'm1:' || id, memory_uid, nature
                    FROM memories WHERE scope_type=:scope AND scope_id=:owner
                      AND memory_uid IS NOT NULL AND status='active'
                      AND (valid_until IS NULL OR valid_until>:now)"""
    return rows


def reject_replay(conn, owner: MemoryScope, meaning: Meaning, content: str,
                  evidence: tuple[tuple[str, str], ...]) -> None:
    """A replay of an archived claim or one already in memories must not re-insert it."""
    if not evidence:
        return
    for layer, table in (("short_term", "memories0"), ("long_term", "memories")):
        if table == "memories" and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
            continue
        status = "AND m.status<>'active'" if table == "memories0" else ""
        rows = conn.execute(f"""
            SELECT m.id, m.memory_uid FROM memory_evidence_links e JOIN {table} m ON m.id=e.memory_id
            WHERE e.memory_layer=? AND e.evidence_type=? AND e.evidence_id=?
              AND m.scope_type=? AND m.scope_id=? AND m.nature=? AND m.content=?
              AND m.subject IS ? AND m.aspect IS ? AND m.basis IS ? {status}
        """, (layer, *evidence[0], *owner, meaning.nature, content, meaning.subject,
              meaning.aspect, meaning.basis))
        for mid, uid in rows:
            if not meaning.same_occurrence(conn, owner, uid):
                continue
            previous = conn.execute("""
                SELECT evidence_type,evidence_id FROM memory_evidence_links
                WHERE memory_layer=? AND memory_id=?""", (layer, mid))
            if set(evidence).issubset(map(tuple, previous)):
                raise subjects.InvalidBinding("evidence already recorded in a previous version")


def _belief(conn: sqlite3.Connection, owner: MemoryScope, ref: str, now: float) -> sqlite3.Row | None:
    layer, _, number = ref.partition(":")
    if layer not in ("m0", "m1") or not number.isdecimal() or len(number) > 19:
        return None
    table = "memories0" if layer == "m0" else "memories"
    if layer == "m1" and not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
        return None
    live = ("AND (scope_type='person' OR scope_verified=1)"
            if layer == "m0" else "")
    return conn.execute(f"""
        SELECT id, memory_uid, basis, aspect, state, content, event_time_end, event_time, created_at, valid_until,
               COALESCE(valid_from, event_time_end, event_time, created_at) AS since
        FROM {table}
        WHERE id=:id AND scope_type=:scope AND scope_id=:owner
          AND nature='belief' AND state IN ('current','pending') AND memory_uid IS NOT NULL
          AND status='active' AND (valid_until IS NULL OR valid_until>:now) {live}
    """, dict(id=number, scope=owner.kind, owner=owner.id, now=now)).fetchone()


@dataclass(frozen=True)
class Revision:
    old: str
    relation: str
    same_aspect_reason: str = ""
    reason: str = ""


def revise_belief(conn: sqlite3.Connection, owner: MemoryScope, new: str,
                  revisions: tuple[Revision, ...], person_messages: set[str], *,
                  dream_source: tuple[str, str] | None = None) -> None:
    """Apply one judgment in the caller's transaction, or reject all its changes."""
    now = time.time()
    after = _belief(conn, owner, new, now)
    if owner.kind != "person" or not after or after["basis"] == "inferred":
        raise subjects.InvalidBinding("new belief unavailable")
    if dream_source and dream_source[0] == "tool_result" and after["basis"] == "observed":
        stamp = evidence_time(conn, owner.id, new, {dream_source[1]}, tool=True)
    else:
        stamp = person_evidence_time(conn, owner.id, new, person_messages)
    if not stamp:
        raise subjects.InvalidBinding("no authorized evidence for revision")
    for revision in revisions:
        old, relation = revision.old, revision.relation
        if relation not in ("supersedes", "corrects", "conflicts"):
            raise subjects.InvalidBinding("invalid change type")
        before = _belief(conn, owner, old, now)
        if (not before or before["content"] == after["content"]
                or before["memory_uid"] == after["memory_uid"]):
            raise subjects.InvalidBinding("old belief unavailable or unchanged")
        if not subjects.same_object(conn, owner, before["memory_uid"], after["memory_uid"]):
            raise subjects.InvalidBinding("different primary subjects")
        if (subjects.name_key(before["aspect"]) != subjects.name_key(after["aspect"])
                and not (isinstance(revision.same_aspect_reason, str)
                         and revision.same_aspect_reason.strip())):
            raise subjects.InvalidBinding("different aspects without equivalence explanation")
        # Experiment: a previously unknown value may resolve to a concrete object.
        # if bool(subjects.endpoints(conn, before["memory_uid"])[1]) != bool(
        #         subjects.endpoints(conn, after["memory_uid"])[1]):
        #     raise subjects.InvalidBinding("relationship and scalar are not interchangeable")
        previous = before["event_time_end"] or before["event_time"] or before["created_at"]
        reason = revision.reason.strip() if isinstance(revision.reason, str) else ""
        # A reinterpretation changes what we know now, not when the event occurred.
        # Only a fresh version grounded in the very same direct source qualifies.
        if stamp <= previous:
            if not (dream_source and relation == "corrects" and reason
                    and stamp == previous and len(revisions) == 1
                    and [tuple(r) for r in episode_sources(conn, owner, old)] == [dream_source]):
                raise subjects.InvalidBinding("revision needs newer evidence")
            effective_at = now
            conn.execute("UPDATE memories0 SET valid_from=?,valid_until=? WHERE memory_uid=?",
                         (now, before["valid_until"], after["memory_uid"]))
        else:
            effective_at = max(stamp, after["since"], before["since"])
        linked = conn.execute(
            """INSERT OR IGNORE INTO memory_links(source_uid,target_uid,relation,created_at,reason)
               VALUES (?,?,?,?,?)""", (after["memory_uid"], before["memory_uid"], relation, now,
                                      reason[:500] if reason else None),
        )
        if linked.rowcount != 1:
            raise subjects.InvalidBinding("change already applied")
        if relation != "conflicts":
            table = "memories0" if old.startswith("m0:") else "memories"
            state = "superseded" if relation == "supersedes" else "corrected"
            conn.execute(f"""
                UPDATE {table} SET status='historical', state=?, valid_until=?,
                    valid_from=COALESCE(valid_from, ?)
                WHERE id=? AND memory_uid=?""",
                (state, effective_at, before["since"], before["id"], before["memory_uid"]),
            )


def correct_episode(conn, owner: MemoryScope, new_id: int, revision: Revision) -> None:
    """A better reading of the original statement, never a later change of fact."""
    old = revision.old
    if revision.relation != "corrects" or owner.kind != "person":
        raise subjects.InvalidBinding("invalid episode correction")
    now = time.time()
    new = f"m0:{new_id}"
    rows = conn.execute(f"""WITH live AS ({_live_memories(conn)})
        SELECT ref, uid FROM live WHERE nature='event' AND ref IN (:old,:new)""",
        dict(scope=owner.kind, owner=owner.id, now=now, old=old, new=new))
    uids = dict(rows)
    if len(uids) != 2 or uids[new] == uids[old]:
        raise subjects.InvalidBinding("episode changed during review")

    def primary(ref):
        return [tuple(r) for r in episode_sources(conn, owner, ref) if r[0] != "context_message"]

    before = primary(old)
    if len(before) != 1 or before[0][0] != "message" or primary(new) != before:
        raise subjects.InvalidBinding("correction must keep the same original statement")
    table = "memories0" if old.startswith("m0:") else "memories"
    conn.execute("""INSERT INTO memory_links(source_uid,target_uid,relation,created_at)
                    VALUES (?,?,'corrects',?)""", (uids[new], uids[old], now))
    conn.execute(f"""UPDATE {table} SET status='historical', state='corrected', valid_until=?
                     WHERE memory_uid=?""", (now, uids[old]))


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
