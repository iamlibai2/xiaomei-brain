"""Memory owners come from the runtime, never from generated text."""

from __future__ import annotations

import sqlite3
from typing import NamedTuple


class MemoryScope(NamedTuple):
    kind: str
    id: str

    @property
    def key(self) -> str:
        """Compatibility key for existing tool, message and vector interfaces."""
        return self.id if self.kind in {"person", "agent"} else f"{self.kind}:{self.id}"

    @classmethod
    def from_key(cls, key: str) -> MemoryScope:
        key = (key or "").strip()
        if not key or key in {"workspace:", "conversation:"}:
            raise ValueError("missing memory owner")
        if key in {"global", "system"}:
            return AGENT
        if key == WORLD.key:
            return WORLD
        if key.startswith("workspace:"):
            return cls("workspace", key.removeprefix("workspace:"))
        # A group already has a distinct, non-personal key (conversation:<id>).
        return cls("person", key)

    def checked(self) -> MemoryScope:
        if not self.id or self.from_key(self.key) != self:
            raise ValueError("invalid memory owner")
        return self


AGENT = MemoryScope("agent", "global")
WORLD = MemoryScope("world", "world")


def visible_sql(alias: str = "") -> str:
    """Bind the caller's pair. Only explicitly published world knowledge is shared."""
    p = f"{alias}." if alias else ""
    return (f"(({p}scope_type = ? AND {p}scope_id = ?) OR "
            f"({p}scope_type = 'world' AND {p}scope_id = 'world'))")


def conversation_owner(conn: sqlite3.Connection, user_id: str, session_id: str) -> str:
    """Keep the speaker for checkpoints but the original conversation for memory."""
    if not session_id or not user_id:
        return user_id
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_sessions'"
    ).fetchone():
        return user_id
    row = conn.execute(
        "SELECT scope_type, scope_id FROM conversation_sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if not row:
        return user_id
    kind, owner = row
    if kind == "conversation" and owner:
        key = f"conversation:{owner}"
        return "" if user_id.startswith("conversation:") and key != user_id else key
    if kind == "person" and owner != user_id:
        return ""
    return user_id
