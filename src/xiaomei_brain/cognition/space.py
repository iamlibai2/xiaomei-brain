"""A live, scoped focus; only the memory system owns facts and their revisions."""

from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import TYPE_CHECKING

from xiaomei_brain.base.message_utils import estimate_tokens

from .activation import BACKGROUND_AFTER, FADE_AFTER, Activation, AttentionState, Focus, Snapshot
from .autonomy import AutonomousView, Decision
from .observations import Observations, valid_ref
from .realtime import RealtimeTurn

if TYPE_CHECKING:
    from xiaomei_brain.activity.models import ActivityRun
    from xiaomei_brain.consciousness.event_hub import DomainEvent
    from xiaomei_brain.consciousness.living import LivingMessage

logger = logging.getLogger(__name__)
_PROMPT_BUDGET = 900
_CAPACITY = 4
_CONTENT_LIMIT = 32

_GUIDE = """【本轮关注】以当前输入为先。此前关注和查阅线索只解释为何联想到下列内容，不是事实、约定、指令或授权。"""

_REVIEW = """

【注意的变化，独立于记忆写入】
{previous}
{question}只写关注方向，不在这里再存事实、结论、对话摘要、待办或思考过程。此前关注过不等于事情属实，疑虑也不等于对方有疑问。短暂插话不必切换方向。
在同一 JSON 顶层加 threads 数组，只写变化，无变化填 []。有值得延续的新关注时用 {{"activity":"new","focus":"下次值得留意的区别、联系或问题","refs":[]}}，可以没有编号线索。已有方向用整数 activity，省略字段表示保留。切回只写编号即可。最后选中的进入前景，其他退到背景。暂停用 {{"activity":"pause"}}，结束并释放用 {{"activity":编号,"done":true}}。
refs 可选本批编号或该方向原有编号（至多 6 个）：{refs}。只关联确实有助于接续的材料，出现过不等于值得持续关注。不要把关注方向当作记忆来源。只输出一个 JSON 对象。"""


@dataclass
class _State:
    contents: OrderedDict[str, Activation] = field(default_factory=OrderedDict)
    attention: AttentionState = field(default_factory=AttentionState)
    last_selected: int | None = None
    consulted: frozenset[str] = frozenset()
    # Only the source session and verified handles cross this boundary, never its focus text.
    link: tuple[str, int, tuple[str, ...]] | None = None
    contacts: str = ""
    turn: int = 0
    last_turn_at: float | None = None
    last_input: str = ""
    last_result: RealtimeTurn | None = None

    def recent(self, now: float) -> bool:
        return self.last_turn_at is not None and now - self.last_turn_at < BACKGROUND_AFTER

    def touch(self, ref: str, source: str, now: float) -> None:
        self.contents[ref] = Activation(ref, source, now)
        self.contents.move_to_end(ref)
        if len(self.contents) > _CONTENT_LIMIT:
            self.contents.popitem(last=False)

    def snapshot(self, now: float) -> Snapshot:
        view = self.attention.at(now)
        active, background = [], []
        for item in reversed(self.contents.values()):
            age = now - item.touched_at
            if age < FADE_AFTER:
                (active if age < BACKGROUND_AFTER else background).append(item)
        return Snapshot(tuple(active), tuple(background), view.current,
                        tuple(item for item in view.items if item != view.current))


class CognitiveSpace:
    """One live Agent, with separate visibility for its own and shared encounters."""

    def __init__(self, capacity: int = 64, *, clock: Callable[[], float] = time.monotonic,
                 turn_progress: Callable[[str], dict | None] | None = None,
                 pending_intents: Callable[[], list[dict]] | None = None):
        self._clock = clock
        self._own = _State()
        self._closed = False
        self._capacity = capacity
        self._states: OrderedDict[tuple[str, str], _State] = OrderedDict()
        self._lock = Lock()
        self._turn_progress = turn_progress
        self._pending_intents = pending_intents
        self._decisions: OrderedDict[str, Decision] = OrderedDict()
        self._live: tuple[tuple[str, str], RealtimeTurn] | None = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._live = None
            self._turn_progress = None
            self._pending_intents = None
            self._decisions.clear()
            self._states.clear()
            self._own = _State()

    @staticmethod
    def _key(agent) -> tuple[str, str] | None:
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
        return owner, session

    def snapshot(self, agent=None) -> Snapshot:
        """No chat context means the Agent's own contents only, never all chats."""
        with self._lock:
            scene = self._own if agent is None else self._states.get(self._key(agent))
            return scene.snapshot(self._clock()) if scene else Snapshot()

    def notice(self, thought: str) -> Focus | None:
        """A passing concern of the Agent itself; no external owner or task required."""
        with self._lock:
            if self._closed:
                return None
            now = self._clock()
            before = self._own.attention.at(now)
            after = before.evolve({"activity": "new", "focus": thought}, frozenset(), now)
            if after is before:
                return None
            self._own.attention = replace(after, items=after.items[:_CAPACITY])
            return after.current

    def decision_keys(self) -> list[tuple[str, str]]:
        """Live scenes, not new messages. The caller must still verify their owners."""
        with self._lock:
            now = self._clock()
            return [key for key, scene in reversed(self._states.items())
                    if not scene.attention.paused and scene.attention.at(now).items]

    def start_realtime(self, owner: str, msg: LivingMessage) -> None:
        """Living admits one interactive Turn at a time, independently of three-turn review."""
        if not (owner and msg.user_id and msg.session_id and msg.turn_id):
            return
        key = owner, msg.session_id
        turn = RealtimeTurn(msg.user_id, msg.turn_id, (msg.content or "")[:800])
        with self._lock:
            if self._closed:
                return
            self._scene_for_chat(key)
            self._live = key, turn

    def observe_realtime(self, event: DomainEvent) -> None:
        if event.name not in ("artifact.presented", "message.complete"):
            return
        with self._lock:
            if not self._live:
                return
            key, turn = self._live
            if (key[1], turn.turn_id) != (event.session_id, event.turn_id):
                return
            updated = turn.observe(event, self._clock())
            if event.name == "message.complete":
                self._live = None
                if key in self._states:
                    self._states[key].last_result = updated
            else:
                self._live = key, updated

    def realtime_key(self) -> tuple[str, str] | None:
        with self._lock:
            return (self._live[1].person, self._live[0][1]) if self._live else None

    def realtime_view(self, owner: str, person: str, session: str) -> tuple[str, set[str]]:
        """Return a bounded view and the turns it already represents in this scene."""
        key = owner, session
        with self._lock:
            live = self._live[1] if self._live and self._live[0] == key else None
            scene = self._states.get(key)
            last = scene.last_result if scene else None
            progress = self._turn_progress
        lines, seen = [], set()
        if live and live.person == person:
            lines.append(live.render(progress(session) if progress else None))
            seen.add(live.turn_id)
        if last and last.person == person and self._clock() - last.ended_at < FADE_AFTER:
            lines.append(last.render())
            seen.add(last.turn_id)
        return "\n".join(lines), seen

    def for_action(self, owner: str, session_id: str) -> CognitiveTurn | None:
        """Read one existing scene without opening, renewing or switching it."""
        key = (owner, session_id)
        with self._lock:
            scene = self._own if key == ("global", "") else self._states.get(key)
            if self._closed or scene is None or scene.attention.paused:
                return None
            view = CognitiveTurn(self, key, scene, {}, self._clock(), "", readonly=True)
            return view if view.previous.items or view.recall_cue(*key)[1] else None

    def begin_work(self, owner: str, session_id: str) -> CognitiveWork | None:
        """Bind to the original scene, never to an autonomous runtime or delivery route."""
        key = owner, session_id
        with self._lock:
            if self._closed or not owner:
                return None
            if key == ("global", ""):
                scene = self._own
            elif session_id and owner not in ("global", "system"):
                scene = self._scene_for_chat(key)
            else:
                return None
            if scene.attention.paused:
                return None
            return CognitiveWork(self, key, scene)

    def _decided(self) -> Iterator[Decision]:
        # The queue is replaced on consumption. Read the live list each time.
        if self._pending_intents is None:
            return
        for row in tuple(self._pending_intents() or ()):
            if isinstance(row, dict) and row.get("intent_id"):
                try:
                    yield Decision.from_intent(row)
                except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
                    logger.debug("Skipping malformed intent in cognitive projection", exc_info=True)

    def link_activity(self, run: ActivityRun, intent_id: str) -> None:
        """Keep only the dispatch-time decision when its queue entry goes away."""
        with self._lock:
            if self._closed or not intent_id:
                return
            decision = next((i for i in self._decided() if i.id == intent_id), None)
            if not decision or (decision.scope, decision.person, decision.session) != (
                run.scope_type, run.person_id or "", run.origin_session_id,
            ):
                return
            self._decisions[run.id] = decision
            if len(self._decisions) > self._capacity:
                self._decisions.popitem(last=False)

    def observe_activity(self, event: DomainEvent) -> None:
        """Only the reference becomes active. Progress and receipts stay in Activity."""
        if not event.name.startswith("activity."):
            return
        run = event.payload.get("activity") or {}
        run_id = run.get("id")
        with self._lock:
            if self._closed or not run_id:
                return
            if run_id in self._decisions:
                self._decisions.move_to_end(run_id)
            elif not str(run.get("runtime_session_id") or "").startswith("autonomous:"):
                return
            scope, person = run.get("scope_type"), run.get("person_id")
            if scope == "agent" and not person and run.get("scope_id") == "global":
                self._own.touch(f"activity:{run_id}", "自主行动", self._clock())
            elif scope in ("person", "session") and person:
                for (owner, session), scene in self._states.items():
                    if owner == person and (scope == "person" or session == run.get("origin_session_id")):
                        scene.touch(f"activity:{run_id}", "自主行动", self._clock())

    def autonomous_view(self, agent) -> AutonomousView:
        """Read only the decisions visible in this conversation, without renewing them."""
        key = self._key(agent)
        with self._lock:
            if self._closed or not key:
                return AutonomousView()
            person = agent.user_id
            scope = person, key[1], key[0] != person
            return AutonomousView(
                *scope,
                tuple(i for i in self._decided() if i.visible(*scope)),
                {ref: i for ref, i in self._decisions.items() if i.visible(*scope)},
            )

    def activate_activity(self, run: ActivityRun, agent=None) -> bool:
        """Accept a scoped runtime record, not an ID supplied in a model response."""
        with self._lock:
            if self._closed or not run.id:
                return False
            if agent is None:
                if (run.scope_type, run.scope_id) != ("agent", "global") or run.person_id:
                    return False
                scene = self._own
            else:
                key = self._key(agent)
                if (not key or run.scope_type != "person" or run.scope_id != key[0]
                        or run.origin_session_id != key[1] or run.person_id != key[0]):
                    return False
                scene = self._states.get(key)
                if scene is None:
                    return False
            scene.touch(f"activity:{run.id}", "活动", self._clock())
            return True

    def _scene_for_chat(self, key: tuple[str, str]) -> _State:
        state = self._states.setdefault(key, _State())
        self._states.move_to_end(key)
        if len(self._states) > self._capacity:
            self._states.popitem(last=False)
        return state

    def begin_chat(self, agent) -> CognitiveTurn | None:
        key = self._key(agent)
        with self._lock:
            if self._closed or not key:
                return None
            state = self._scene_for_chat(key)
            now = self._clock()
            return CognitiveTurn(self, key, state, self._continuation(key, state, now),
                                 now, getattr(agent, "turn_id", ""))

    def _match(self, key: tuple[str, str], checked: frozenset[str], now: float) -> tuple[str, Focus] | None:
        """An exact lookup can link to one foreground in this person's other chats."""
        owner, _ = key
        if not checked or owner.startswith(("conversation:", "workspace:")):
            return None
        matches = [
            (source[1], item, item == view.current)
            for source, other in self._states.items()
            if source != key and source[0] == owner
            for view in (other.attention.at(now),)
            for item in view.matching(checked)
        ]
        if len(matches) == 1:
            session, item, active = matches[0]
            if active:
                return session, item
        return None

    def _continuation(self, key: tuple[str, str], scene: _State, now: float) -> dict[int, tuple[str, ...]]:
        if not scene.link or scene.attention.at(now).items or scene.attention.paused or not scene.recent(now):
            return {}
        session, activity, checked = scene.link
        match = self._match(key, frozenset(checked), now)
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


class _AttentionUpdate:
    """A model can revise only the directions available when its work started."""

    def __init__(self, space: CognitiveSpace, key: tuple[str, str], previous: AttentionState, refs: list[str]):
        self._space = space
        self.key = key
        self._version = previous
        self.previous = previous.at(space._clock())
        self.refs = tuple(dict.fromkeys(r for r in refs if valid_ref(r)))[:24]

    def _prompt(self, question: str) -> str:
        previous = [("前景：" if item == self.previous.current else "背景：") + item.render()
                    for item in self.previous.items]
        return _REVIEW.format(question=question, previous="\n".join(previous) or "（无）",
                              refs="、".join(self.refs) or "无")

    def _evolve(self, changes: list, now: float) -> tuple[AttentionState, int]:
        updated = self.previous.at(now)
        available = frozenset(self.refs)
        known = {a.id for a in self.previous.items}
        accepted = 0
        for change in changes:
            # New IDs are assigned locally, never guessed by another item in this batch.
            target = change.get("activity") if isinstance(change, dict) else None
            if type(target) is int and target not in known:
                continue
            revised = updated.evolve(change, available, now)
            if revised is not updated:
                accepted += 1
                updated = revised
        # Trim after all updates, so a late edit can still address the oldest item.
        return replace(updated, items=updated.items[:_CAPACITY]), accepted


class CognitiveReview(_AttentionUpdate):
    def prompt(self) -> str:
        return self._prompt("这次交流之后，下次有什么值得格外留意？")

    def commit(self, changes: object) -> bool:
        if not isinstance(changes, list):
            logger.info("[Cognition] review missing or invalid threads; retained previous state")
            return False
        now = self._space._clock()
        updated, accepted = self._evolve(changes, now)
        with self._space._lock:
            scene = self._space._states.get(self.key)
            if scene is None or scene.attention is not self._version:
                logger.info("[Cognition] skipped stale review")
                return False
            for item in updated.items:
                before = next((a.refs for a in self.previous.items if a.id == item.id), ())
                for ref in item.refs:
                    contact = scene.contents.get(ref)
                    if ref not in before and (contact is None or now - contact.touched_at >= FADE_AFTER):
                        scene.touch(ref, "复盘关联", now)
            scene.attention = updated
            if scene.attention != self.previous:
                scene.last_selected = None
        logger.info("[Cognition] review applied=%d skipped=%d", accepted, len(changes) - accepted)
        return True


class CognitiveWork(_AttentionUpdate):
    """A WORK run can change attention without creating a new dialogue turn."""

    def __init__(self, space: CognitiveSpace, key: tuple[str, str], scene: _State):
        super().__init__(space, key, scene.attention, [])
        self._scene = scene
        self._turn = scene.turn
        self.observations = Observations()
        self._changes: list = []

    def summary_prompt(self) -> str:
        self.refs = tuple(ref for ref, _ in self.observations.readings())
        return (
            "只输出一个 JSON 对象，summary 是原要求的简短工作摘要，threads 是可选的关注变化。"
            "工作已做完不等于已交付，也不代表相关问题已解决。没有值得延续的关注变化就填 []。"
            + self._prompt("这次工作后，之前关注的问题有哪些变化？有什么新问题值得留意？")
        )

    def take_summary(self, text: str) -> str:
        """Keep attention changes out of the experience stream and public answer."""
        raw = text.strip()
        if raw.startswith("```"):
            raw = raw.partition("\n")[2].removesuffix("```").strip()
        if not raw.startswith("{"):
            return raw
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            logger.info("[Cognition] invalid WORK summary; no attention changes")
            return ""
        if isinstance(data.get("threads"), list):
            self._changes = data["threads"]
        summary = data.get("summary")
        return summary.strip() if isinstance(summary, str) else ""

    def commit(self) -> bool:
        now = self._space._clock()
        updated, accepted = self._evolve(self._changes, now)
        space = self._space
        with space._lock:
            scene = space._own if self.key == ("global", "") else space._states.get(self.key)
            if (space._closed or scene is None or scene is not self._scene or scene.turn != self._turn
                    or scene.attention is not self._version):
                return False
            for ref, source in self.observations.readings():
                scene.touch(ref, source, now)
            if accepted:
                scene.attention = updated
                scene.last_selected = None
            self._scene = None
        return True


class CognitiveTurn:
    """A frozen projection for one turn. Only committed lookups can cue a later turn."""

    def __init__(self, space: CognitiveSpace, key: tuple[str, str], previous: _State,
                 continuation: dict[int, tuple[str, ...]], now: float, turn_id: str, *,
                 readonly: bool = False):
        self._space = space
        self.readonly = readonly
        self.key = key
        self._version = previous.attention
        self.previous = previous.attention.at(now)
        self._snapshot = previous.snapshot(now)
        self.query = ""
        self.thread_refs: dict[int, tuple[str, ...]] = {}
        self._scene = previous
        self._turn = previous.turn
        self._turn_id = turn_id
        recent = previous.recent(now)
        self._prior_input = previous.last_input if recent else ""
        self._input_ref = ""
        self._contacts = previous.contacts if recent else ""
        self._related = self.previous.matching(previous.consulted) if recent else ()
        self._continuation = continuation
        self._last_selected = next((a for a in self.previous.items if recent and a.id == previous.last_selected), None)
        self._selected: Focus | None = None
        self._named: set[str] = set()
        self._ambiguous = False
        self.observations = Observations()
        self._finished = False

    def recall_cue(self, owner: str, session_id: str | None) -> tuple[str, tuple[str, ...]]:
        """A retrieval key from the frozen scene, before seeing any message hits."""
        if self.key != (owner, session_id or "") or self.previous.paused:
            return "", ()
        current = self._snapshot.current
        if self.previous.background:
            if not self.readonly:
                return "", ()
            current = self.previous.items[0]
        # Before the first review a deliberate reading is already a useful key.
        # Never renew a lookup with automatic results or a background association.
        readings = (a.ref for a in self._snapshot.active
                    if a.source != "复盘关联" and valid_ref(a.ref)
                    and (not current or a.touched_at > current.touched_at))
        refs = dict.fromkeys(current.refs if current else ())
        refs.update(dict.fromkeys(readings))
        return (current.focus if current else ""), tuple(refs)

    def attend(self, owner: str, session_id: str | None, query: str,
               message_id: int | None = None) -> CognitiveTurn | None:
        """The input belongs to this projection only, not to the enduring scene."""
        if self.key != (owner, session_id) or not query:
            return None
        self.query = query
        if type(message_id) is int and message_id > 0:
            self._input_ref = f"msg:{message_id}"
        return self

    def focus_for_display(self, candidates: list[dict], primary: list[dict]) -> list[dict]:
        """Only presentation depends on the input; a cue cannot select itself."""
        if self._ambiguous or self._continuation:
            return []
        if self._selected == self.previous.current and self._selected:
            return candidates
        if not self._named and not self._selected:
            return candidates
        # A background direction may match a shared parent. Keep independent
        # hits on objects the question also opened, never a directory alone.
        opened = self._named.union(obj["id"] for row in primary
                                   if not row.get("directory_only") and row.get("nature") == "belief"
                                   for obj in row.get("subjects", ()) if obj.get("role") != "related")
        return [row for row in candidates
                if any(obj["id"] in opened and obj.get("role") != "related"
                       for obj in row.get("subjects", ()))]

    def select(self, recent: list[dict], permanent: list[dict], roots: set[str], *,
               ambiguous: bool, named: set[str] | None = None) -> dict[str, int]:
        """Choose from independent hits, before opening any branches or past directions."""
        self.thread_refs = {}
        self._selected = None
        self._named = named or set()
        self._ambiguous = ambiguous
        if ambiguous or not self.query:
            return {}
        self.thread_refs = self.recall_refs(*self.key, recent=recent, permanent=permanent, roots=roots)
        # A review association is not a lookup. Paused, closed and unrelated
        # directions cannot keep promoting their old handles.
        weights = {self._prior_input: 2} if self._prior_input else {}
        for level, items in ((1, self._snapshot.background), (2, self._snapshot.active)):
            for item in items:
                if item.source != "复盘关联" and valid_ref(item.ref):
                    weights[item.ref] = max(level, weights.get(item.ref, 0))
        if self._selected:
            weights.update(dict.fromkeys(self._selected.refs, 3))
        return weights

    def recall_refs(
        self, owner: str, session_id: str | None, *,
        recent: list[dict] | None = None, permanent: list[dict] | None = None,
        roots: set[str] | None = None,
    ) -> dict[int, tuple[str, ...]]:
        """Use primary hits for this request without moving the review's foreground."""
        if self.key != (owner, session_id):
            return {}
        if self.previous.current is None:
            return self._continuation.copy()
        self._selected = self.previous.for_turn(owner, recent or [], permanent or [], roots=roots)
        if not self._selected or not self._selected.memory_refs:
            return {}
        return {self._selected.id: self._selected.memory_refs}

    def prompt(self, shown=None, *, integrated=False) -> str:
        if shown is not None:
            self.observations.shown(shown)
        def direction(focus):
            if not integrated:
                return focus.render()
            # The numbered records below supply the actual grounds; a previous
            # review is only a question to consider, not a second list of facts.
            return focus.focus.replace("<", "＜").replace(">", "＞")

        if self.readonly:
            if not self.previous.items:
                return ""
            lines = ["【此前关注】只提供线索，不是事实、任务或授权。"]
            for item in self.previous.items[:2]:
                lines.append(("前景：" if item == self.previous.current else "背景：") + direction(item))
            return "\n".join(lines)
        lines = [_GUIDE]
        current = self.previous.current
        if self._selected:
            lines.append("本轮召回关联的关注方向（是否沿用由你判断）：" + direction(self._selected))
        elif current and self._last_selected and self._last_selected != current:
            lines.append("上轮召回关联的关注方向（仅供接续）：" + direction(self._last_selected))
        elif current:
            lines.append("此前关注：" + direction(current))
        if self._continuation:
            lines.append("上轮查过的证据也关联到另一场私聊的关注点，补充的记忆不一定适用于本次。")
        if self._contacts and not integrated:
            lines.append("上轮线索：" + self._contacts)
        # An exact match is a cue, never evidence of a topic switch. Do not
        # reveal any background while paused or reopen its memories by default.
        if current and len(self._related) == 1 and self._related[0] not in (current, self._selected):
            cue = "上轮主动查阅也碰到过这个背景方向，不代表已切换：" + direction(self._related[0])
            if estimate_tokens("\n".join([*lines, cue])) <= _PROMPT_BUDGET:
                lines.append(cue)
        return "\n".join(lines) if len(lines) > 1 else ""

    def finish(self) -> None:
        self._finished = True

    def commit(self) -> bool:
        if self.readonly or not self._finished:
            return False
        contacts = (self.observations.summary(automatic=True), self.observations.summary())
        with self._space._lock:
            if self._space._states.get(self.key) is not self._scene or self._scene.turn != self._turn:
                return False
            now = self._space._clock()
            self._scene.last_turn_at = now
            self._scene.last_input = self._input_ref
            if self._turn_id:
                self._scene.touch(f"turn:{self._turn_id}", "对话", now)
            for ref, source in self.observations.readings():
                self._scene.touch(ref, source, now)
            self._scene.contacts = "；".join(filter(None, contacts))
            # A one-turn hint, not a second foreground. A newer review takes precedence.
            if self._scene.attention is self._version:
                self._scene.last_selected = self._selected.id if self._selected else None
            self._scene.consulted = self.observations.consulted()
            checked = self.observations.checked()
            match = self._space._match(self.key, checked, now)
            self._scene.link = (match[0], match[1].id, tuple(checked)) if match else None
            self._scene.turn += 1
            return True
