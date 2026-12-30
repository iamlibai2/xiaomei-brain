"""Choose one isolated owner using activity metadata, never conversation text."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PendingOwner:
    owner: str
    latest: float  # Most recent unprocessed statement; zero for object-only work.
    first_id: int
    question: bool = False
    changed: float = 0


def ensure_rotation(conn):
    # A subject-only visit has no message cursor. Keep its turn in the rotation
    # without moving a conversation checkpoint or changing the sleep schedule.
    conn.execute("""CREATE TABLE IF NOT EXISTS dream_visits (
        phase TEXT NOT NULL, owner TEXT NOT NULL,
        cutoff REAL NOT NULL, cycle INTEGER NOT NULL,
        PRIMARY KEY (phase, owner)
    )""")


def record_visit(conn, phase, owner, cutoff):
    conn.execute("""
        INSERT INTO dream_visits (phase,owner,cutoff,cycle)
        SELECT ?,?,?,COALESCE(MAX(cycle),0)+1 FROM dream_visits WHERE phase=?
        ON CONFLICT(phase,owner) DO UPDATE SET cutoff=excluded.cutoff,cycle=excluded.cycle
    """, (phase, owner, cutoff, phase))


def choose_owner(conn, phase: str, candidates: list[PendingOwner]):
    """Prefer new conversation. Every fourth successful pass favours the longest wait."""
    if not candidates:
        return None
    visits = conn.execute("SELECT owner,cycle,cutoff FROM dream_visits WHERE phase=?", (phase,)).fetchall()
    last = {owner: cycle for owner, cycle, _ in visits}
    previous = max((stamp for _, _, stamp in visits), default=0)
    oldest_first = (max(last.values(), default=0) + 1) % 4 == 0

    def priority(item):
        turn = last.get(item.owner, 0)
        recent = item.latest > previous
        return (turn if oldest_first else 0, not recent, not item.latest, not item.question,
                turn, -item.latest, -item.changed, item.first_id)

    return min(candidates, key=priority).owner
