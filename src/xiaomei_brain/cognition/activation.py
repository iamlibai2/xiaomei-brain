"""Independent, transient contents and the optional directions connecting them."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.memory.evidence import memory_ref
from xiaomei_brain.memory.scope import MemoryScope
from xiaomei_brain.memory.subjects import primary_ref

# Elapsed seconds, measured on the Agent's monotonic clock.
BACKGROUND_AFTER = 5 * 60
FADE_AFTER = 60 * 60


@dataclass(frozen=True, slots=True)
class Activation:
    ref: str
    source: str
    touched_at: float


@dataclass(frozen=True)
class Focus:
    id: int
    focus: str
    refs: tuple[str, ...] = ()
    touched_at: float = 0

    @property
    def memory_refs(self) -> tuple[str, ...]:
        return tuple(r for r in self.refs if r.startswith(("m0:", "m1:", "s:")))

    def render(self) -> str:
        return json.dumps(
            {"activity": self.id, "focus": self.focus, "refs": self.refs},
            ensure_ascii=False, separators=(",", ":"),
        ).replace("<", r"\u003c").replace(">", r"\u003e")


@dataclass(frozen=True)
class Snapshot:
    active: tuple[Activation, ...] = ()
    background: tuple[Activation, ...] = ()
    current: Focus | None = None
    other_focuses: tuple[Focus, ...] = ()


@dataclass(frozen=True)
class AttentionState:
    items: tuple[Focus, ...] = ()
    paused: bool = False
    next_id: int = 1
    background: bool = False

    def at(self, now: float) -> AttentionState:
        items = tuple(item for item in self.items if now - item.touched_at < FADE_AFTER)
        # A fading foreground never promotes the next item implicitly.
        background = bool(items and now - items[0].touched_at >= BACKGROUND_AFTER)
        return replace(self, items=items, background=background)

    @property
    def current(self) -> Focus | None:
        return self.items[0] if self.items and not self.paused and not self.background else None

    def matching(self, consulted: frozenset[str]) -> tuple[Focus, ...]:
        return tuple(a for a in self.items if consulted.intersection(a.refs))

    def for_turn(self, owner: str, recent: list[dict], permanent: list[dict], *,
                 roots: set[str] | None = None) -> Focus | None:
        """Pick a direction for this turn only, before adding any of its own memories."""
        if not self.current:
            return None
        scope = MemoryScope.from_key(owner)
        hits = set(roots or ())
        for rows, short in ((recent, True), (permanent, False)):
            for row in rows:
                if (row.get("scope_type"), row.get("scope_id")) != scope:
                    continue
                if row.get("window_notice") == "ambiguous":
                    return None
                if row.get("via_relation") or row.get("thread_id") or row.get("directory_only"):
                    continue
                # A neighbour, or a row carried along by recency, isn't a query hit.
                subject = primary_ref(row)
                root = subject in roots if roots is not None else row.get("_root_candidate")
                if root is False or (not root and row.get("semantic_match", 0) < 0.75):
                    continue
                hits.add(memory_ref(row.get("id"), short=short))
                if subject:
                    hits.add(subject)
        # A shared person or document can't distinguish two lines of thought.
        choices = set()
        for ref in hits:
            matches = self.matching(frozenset((ref,)))
            if len(matches) == 1:
                choices.add(matches[0])
        return next(iter(choices)) if len(choices) == 1 else None

    def evolve(self, change: object, allowed: frozenset[str], now: float) -> AttentionState:
        """Apply an explicit selection, never infer a direction from a lookup."""
        if not isinstance(change, dict):
            return self
        key = change.get("activity")
        if key == "pause":
            return replace(self, paused=True)
        if key == "new":
            item = Focus(self.next_id, "")
        elif type(key) is int:
            item = next((a for a in self.items if a.id == key), None)
            if item is None:
                return self
        else:
            return self
        remaining = tuple(a for a in self.items if a.id != item.id)
        if change.get("done") is True:
            if key == "new":
                return self
            return replace(self, items=remaining, paused=self.paused or item == self.items[0])
        if "done" in change and change["done"] is not False:
            return self
        focus = change.get("focus", item.focus)
        if not isinstance(focus, str) or not focus.strip():
            return self
        refs = item.refs
        selected = change.get("refs")
        if isinstance(selected, list):
            available = allowed.union(item.refs)
            valid = tuple(dict.fromkeys(
                r for r in selected if isinstance(r, str) and r in available
            ))[:6]
            # Bad handles don't veto a focus change. Only an explicit [] clears prior links.
            if valid or not selected:
                refs = valid
        updated = Focus(item.id, focus.strip(), refs, now)
        if estimate_tokens(updated.render()) > 180:
            return self
        return AttentionState((updated, *remaining), next_id=self.next_id + int(key == "new"))
