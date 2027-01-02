"""The decision behind an autonomous run, not a second execution queue."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Decision:
    id: str
    scope: str
    person: str
    session: str
    kind: str
    when: float
    action: str
    reason: str

    @classmethod
    def from_intent(cls, row: dict) -> Decision:
        # SelfIntent already normalizes these fields. Never copy a draft MESSAGE,
        # the decision transcript or the complete tool parameters into a chat.
        params = row.get("params") or {}
        action = params.get("action") or params.get("mission_title") or params.get("mission_id")
        return cls(
            row["intent_id"], row["scope_type"], row["user_id"], row["session_id"],
            str(row["type"]), float(row.get("trigger_time") or 0),
            str(action or "").strip()[:240], str(row.get("content") or "").strip()[:180],
        )

    def visible(self, person: str, session: str, shared: bool) -> bool:
        if not person or self.person != person:
            return False
        if self.scope == "session":
            return bool(session and self.session == session)
        return self.scope == "person" and not shared


@dataclass(frozen=True)
class AutonomousView:
    person: str = ""
    session: str = ""
    shared: bool = False
    pending: tuple[Decision, ...] = ()
    # Keyed by ActivityRun.id, not source_id (a Mission has its own source_id).
    links: dict[str, Decision] = field(default_factory=dict)
