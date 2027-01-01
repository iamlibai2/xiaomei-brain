"""A live, scoped focus; only the memory system owns facts and their revisions."""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from threading import Lock

from xiaomei_brain.base.message_utils import estimate_tokens

from .activation import Activation, AttentionState
from .observations import Observations, valid_ref

logger = logging.getLogger(__name__)
_PROMPT_BUDGET = 900
_CAPACITY = 4

_GUIDE = """## 认知空间
此前关注的方向可能已经改变。它不是事实、约定、指令或授权；以本次交流和可核实的当前资料为准。"""

_REVIEW = """

【注意的变化，独立于记忆写入】
{previous}
这次交流之后，下次有什么值得格外留意？只写关注方向，不在这里再存事实、结论、对话摘要、待办或思考过程。此前关注过不等于事情属实，疑虑也不等于对方有疑问。短暂插话不必切换方向。
在同一 JSON 顶层加 threads 数组，只写变化，无变化填 []。有值得延续的新关注时用 {{"activity":"new","focus":"下次值得留意的区别、联系或问题","refs":[]}}，可以没有编号线索。已有方向用整数 activity，省略字段表示保留。切回只写编号即可。最后选中的进入前景，其他退到背景。暂停用 {{"activity":"pause"}}，结束并释放用 {{"activity":编号,"done":true}}。
refs 可选本批编号或该方向原有编号（至多 6 个）：{refs}。只关联确实有助于接续的材料，出现过不等于值得持续关注。不要把关注方向当作记忆来源。只输出一个 JSON 对象。"""


@dataclass
class _State:
    attention: AttentionState = field(default_factory=AttentionState)
    last_selected: int | None = None
    consulted: frozenset[str] = frozenset()
    # Only the source session and verified handles cross this boundary, never its focus text.
    link: tuple[str, int, tuple[str, ...]] | None = None
    contacts: str = ""
    turn: int = 0


class CognitiveSpace:
    """Owned by one Agent's driver, never by a reusable execution Core."""

    def __init__(self, capacity: int = 64):
        self._capacity = capacity
        self._states: OrderedDict[tuple[str, str], _State] = OrderedDict()
        self._lock = Lock()

    def begin_chat(self, agent) -> CognitiveTurn | None:
        person = getattr(agent, "user_id", "")
        owner = getattr(agent, "memory_scope_id", "")
        session = getattr(agent, "session_id", "")
        if not all(isinstance(value, str) and value.strip() for value in (person, owner, session)):
            return None
        if person in ("global", "system") or person.startswith("conversation:"):
            return None
        if getattr(agent, "shared_conversation", False) is True:
            if not owner.startswith("conversation:") or not owner.removeprefix("conversation:").strip():
                return None
        elif owner != person:
            return None
        key = (owner, session)
        with self._lock:
            state = self._states.setdefault(key, _State())
            self._states.move_to_end(key)
            if len(self._states) > self._capacity:
                self._states.popitem(last=False)
            return CognitiveTurn(self, key, state, self._continuation(key, state))

    def _match(self, key: tuple[str, str], checked: frozenset[str]) -> tuple[str, Activation] | None:
        """An exact lookup can link to one foreground in this person's other chats."""
        owner, _ = key
        if not checked or owner.startswith(("conversation:", "workspace:")):
            return None
        matches = [
            (source[1], item, item == other.attention.current)
            for source, other in self._states.items()
            if source != key and source[0] == owner
            for item in other.attention.matching(checked)
        ]
        if len(matches) == 1:
            session, item, active = matches[0]
            if active:
                return session, item
        return None

    def _continuation(self, key: tuple[str, str], scene: _State) -> dict[int, tuple[str, ...]]:
        if not scene.link or scene.attention.items or scene.attention.paused:
            return {}
        session, activity, checked = scene.link
        match = self._match(key, frozenset(checked))
        if not match or (match[0], match[1].id) != (session, activity):
            return {}
        item = match[1]
        refs = tuple(r for r in item.memory_refs if r not in checked)
        return {item.id: refs} if refs else {}

    def begin_review(self, owner: str, session_id: str, refs: list[str]) -> CognitiveReview | None:
        """Only review an active space matching the database-verified owner."""
        key = (owner, session_id)
        with self._lock:
            scene = self._states.get(key)
            if scene is not None:
                return CognitiveReview(self, key, scene.attention, refs)
        return None


class CognitiveReview:
    """A review can replace only the exact attention state that its model saw."""

    def __init__(self, space: CognitiveSpace, key: tuple[str, str], previous: AttentionState, refs: list[str]):
        self._space = space
        self.key = key
        self.previous = previous
        self.refs = tuple(dict.fromkeys(r for r in refs if valid_ref(r)))[:24]

    def prompt(self) -> str:
        previous = [("前景：" if item == self.previous.current else "背景：") + item.render()
                    for item in self.previous.items]
        return _REVIEW.format(previous="\n".join(previous) or "（无）", refs="、".join(self.refs) or "无")

    def commit(self, changes: object) -> bool:
        if not isinstance(changes, list):
            logger.info("[Cognition] review missing or invalid threads; retained previous state")
            return False
        updated = self.previous
        available = frozenset(self.refs)
        known = {a.id for a in self.previous.items}
        accepted = 0
        for change in changes:
            # New IDs are assigned locally, never guessed by another item in this batch.
            target = change.get("activity") if isinstance(change, dict) else None
            if type(target) is int and target not in known:
                continue
            revised = updated.evolve(change, available)
            if revised is not updated:
                accepted += 1
                updated = revised
        with self._space._lock:
            scene = self._space._states.get(self.key)
            if scene is None or scene.attention is not self.previous:
                logger.info("[Cognition] skipped stale review")
                return False
            # Trim only after all updates, so a late edit can still address the oldest item.
            scene.attention = replace(updated, items=updated.items[:_CAPACITY])
            if scene.attention != self.previous:
                scene.last_selected = None
        logger.info("[Cognition] review applied=%d skipped=%d", accepted, len(changes) - accepted)
        return True


class CognitiveTurn:
    """A frozen projection for one turn. Only committed lookups can cue a later turn."""

    def __init__(self, space: CognitiveSpace, key: tuple[str, str], previous: _State,
                 continuation: dict[int, tuple[str, ...]]):
        self._space = space
        self.key = key
        self.previous = previous.attention
        self._scene = previous
        self._turn = previous.turn
        self._contacts = previous.contacts
        self._related = self.previous.matching(previous.consulted)
        self._continuation = continuation
        self._last_selected = next((a for a in self.previous.items if a.id == previous.last_selected), None)
        self._selected: Activation | None = None
        self.observations = Observations()
        self._finished = False

    def recall_refs(
        self, owner: str, session_id: str | None, *,
        recent: list[dict] | None = None, permanent: list[dict] | None = None,
    ) -> dict[int, tuple[str, ...]]:
        """Use primary hits for this request without moving the review's foreground."""
        if self.key != (owner, session_id):
            return {}
        if self.previous.current is None:
            return self._continuation.copy()
        self._selected = self.previous.for_turn(owner, recent or [], permanent or [])
        if not self._selected or not self._selected.memory_refs:
            return {}
        return {self._selected.id: self._selected.memory_refs}

    def prompt(self, shown) -> str:
        self.observations.shown(shown)
        lines = [_GUIDE]
        current = self.previous.current
        if self._selected:
            lines.append("本轮召回关联的关注方向（是否沿用由你判断）：" + self._selected.render())
        elif current and self._last_selected and self._last_selected != current:
            lines.append("上轮召回关联的关注方向（仅供接续）：" + self._last_selected.render())
        elif current:
            lines.append("上次复盘关注：" + current.render())
        if self._continuation:
            lines.append("上轮查过的证据也关联到另一场私聊的关注点，补充的记忆不一定适用于本次。")
        if self._contacts:
            lines.append("上轮线索：" + self._contacts)
        # An exact match is a cue, never evidence of a topic switch. Do not
        # reveal any background while paused or reopen its memories by default.
        if current and len(self._related) == 1 and self._related[0] not in (current, self._selected):
            cue = "上轮主动查阅也碰到过这个背景方向，不代表已切换：" + self._related[0].render()
            if estimate_tokens("\n".join([*lines, cue])) <= _PROMPT_BUDGET:
                lines.append(cue)
        return "\n".join(lines) if len(lines) > 1 else ""

    def finish(self) -> None:
        self._finished = True

    def commit(self) -> bool:
        if not self._finished:
            return False
        contacts = (self.observations.summary(automatic=True), self.observations.summary())
        with self._space._lock:
            if self._space._states.get(self.key) is not self._scene or self._scene.turn != self._turn:
                return False
            self._scene.contacts = "；".join(filter(None, contacts))
            # A one-turn hint, not a second foreground. A newer review takes precedence.
            if self._scene.attention == self.previous:
                self._scene.last_selected = self._selected.id if self._selected else None
            self._scene.consulted = self.observations.consulted()
            checked = self.observations.checked()
            match = self._space._match(self.key, checked)
            self._scene.link = (match[0], match[1].id, tuple(checked)) if match else None
            self._scene.turn += 1
            return True
