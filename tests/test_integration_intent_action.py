"""Integration tests for Intent → ActionDispatcher rule matching."""

import time
import pytest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xiaomei_brain.drive.engine import DriveEngine
from xiaomei_brain.drive.config import DriveConfig
from xiaomei_brain.consciousness.self_image_proxy import SelfImage
from xiaomei_brain.consciousness.action_dispatcher import ActionDispatcher
from xiaomei_brain.consciousness.action_item import ActionItem, ActionType
from xiaomei_brain.consciousness.rules import RULES, _init_rules


# ── Helpers ───────────────────────────────────────────────────────────

def _setup():
    """Create DriveEngine + SelfImage + ActionDispatcher, wired together."""
    drive = DriveEngine(agent_id="test", load=False, config=DriveConfig())
    si = SelfImage(drive=drive)
    # Clear and re-init rules to avoid stale state between tests
    RULES.clear()
    _init_rules()
    dispatcher = ActionDispatcher()
    dispatcher.load_rules(list(RULES))
    return drive, si, dispatcher


def _push_intent(si, intent_type: str, **kwargs):
    """Push an intent to the SelfImage intent buffer."""
    entry = {"type": intent_type.upper(), "priority": kwargs.get("priority", 50), "content": kwargs.get("content", "")}
    si.intent.intent_buffer.append(entry)


# ── Intent → Action mapping ───────────────────────────────────────────

def test_greet_intent_produces_proactive():
    drive, si, dispatcher = _setup()
    _push_intent(si, "GREET")
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    assert queue[0].action_type.value == "proactive"
    assert queue[0].metadata.get("intent_type") == "GREET"
    assert queue[0].source == "intent"


def test_reflect_intent_produces_trigger_l3():
    drive, si, dispatcher = _setup()
    _push_intent(si, "REFLECT")
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    assert queue[0].action_type.value == "trigger_l3"
    assert queue[0].priority == pytest.approx(0.9)


def test_care_intent_produces_proactive():
    drive, si, dispatcher = _setup()
    _push_intent(si, "CARE")
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    assert queue[0].metadata.get("intent_type") == "CARE"
    assert queue[0].priority == pytest.approx(0.7)


def test_work_intent_produces_work_action():
    drive, si, dispatcher = _setup()
    _push_intent(si, "WORK")
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    assert queue[0].action_type.value == "work"


def test_work_dispatch_selects_one_concrete_scoped_intent():
    drive, si, dispatcher = _setup()
    si.contribute_intent({
        "type": "WORK", "priority": 40, "content": "乙的 Word",
        "scope_type": "session", "user_id": "person-b", "session_id": "session-b",
    })
    si.contribute_intent({
        "type": "WORK", "priority": 80, "content": "甲的 PPT",
        "scope_type": "session", "user_id": "person-a", "session_id": "session-a",
    })

    queue = dispatcher.tick(si)
    work = next(item for item in queue if item.action_type.value == "work")
    assert work.content == "甲的 PPT"
    assert work.metadata["user_id"] == "person-a"
    assert work.metadata["session_id"] == "session-a"
    assert work.metadata["intent_id"]


def test_work_uses_reason_for_recall_and_execution_but_retains_action():
    from xiaomei_brain.consciousness.action_dispatcher import ActionExecutor
    from xiaomei_brain.consciousness.l2_engine import L2Engine
    _, si, dispatcher = _setup()
    engine = L2Engine(SimpleNamespace())
    decision = engine._parse_intent_response(
        "---INTENT---\nINTENT: work\nREASON: 现在可以核对约好的排期了\n"
        "ACTION: 复核排期并制作日历\nTARGET_USER: alice\nTARGET_SESSION: a\n"
        "MESSAGE: -\nTARGET_USER: bob\nACTION: 改做另一件事")
    si.contribute_intent(decision.to_dict())
    work = next(item for item in dispatcher.tick(si) if item.action_type.value == "work")
    assert work.content == work.reason == "现在可以核对约好的排期了"
    assert work.metadata["user_id"] == "alice" and work.metadata["session_id"] == "a"
    dispatcher._conscious_living = SimpleNamespace(
        consciousness=SimpleNamespace(self_image=si, get_self_image=lambda: si), agent=None, drive=None,
    )
    runtime = SimpleNamespace(
        user_id="alice", memory_scope_id="alice", memory_extractor=None,
        work=Mock(return_value=""),
    )
    with patch("xiaomei_brain.consciousness.action_dispatcher.build_simple_context",
               return_value="context") as build:
        assert ActionExecutor(dispatcher).execute(work, runtime=runtime)
    assert build.call_args.kwargs["user_input"] == work.reason
    captured = runtime.work.call_args.kwargs
    assert captured["origin_session_id"] == "a"
    prompt = captured["messages"][1]["content"]
    assert prompt.count(work.reason) == 1
    assert work.metadata["intent_params"]["action"] == "复核排期并制作日历"
    assert "制作日历" not in prompt


def test_work_without_reason_falls_back_to_selected_action():
    _, si, dispatcher = _setup()
    si.contribute_intent({"type": "WORK", "content": "", "params": {"action": "核对排期"}})
    work = next(item for item in dispatcher.tick(si) if item.action_type.value == "work")
    assert work.content == "核对排期"


def test_express_intent_produces_proactive():
    drive, si, dispatcher = _setup()
    _push_intent(si, "EXPRESS")
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    assert queue[0].action_type.value == "proactive"
    assert queue[0].metadata.get("intent_type") == "EXPRESS"


def test_reserved_act_intent_has_no_execution_rule():
    drive, si, dispatcher = _setup()
    _push_intent(si, "ACT")
    queue = dispatcher.tick(si)
    assert queue == []


def test_deferred_talk_agent_intent_has_no_execution_rule():
    drive, si, dispatcher = _setup()
    _push_intent(si, "TALK_AGENT")
    queue = dispatcher.tick(si)
    assert queue == []


def test_alarm_intent_produces_alarm_action():
    drive, si, dispatcher = _setup()
    _push_intent(si, "ALARM")
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    assert queue[0].action_type.value == "alarm"
    assert queue[0].priority == pytest.approx(0.85)


def test_progress_intent_produces_tool_action():
    drive, si, dispatcher = _setup()
    _push_intent(si, "PROGRESS")
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    assert queue[0].action_type.value == "tool"
    assert queue[0].content == "progress_goal"


def test_progress_intent_without_goal_is_consumed_as_terminal_noop():
    _drive, si, dispatcher = _setup()
    si.contribute_intent({
        "type": "PROGRESS",
        "priority": 60,
        "content": "continue the current goal",
    })
    intent_id = si.intent.intent_buffer[0]["intent_id"]
    dispatcher.inject_conscious_living(SimpleNamespace(
        purpose=SimpleNamespace(get_current=lambda: None),
        consciousness=SimpleNamespace(get_self_image=lambda: si),
    ))
    item = ActionItem(
        action_type=ActionType.TOOL,
        priority=0.6,
        content="progress_goal",
        reason="received PROGRESS intent",
        source="intent",
        cooldown_key="intent_progress",
        metadata={"intent_id": intent_id, "intent_type": "PROGRESS"},
    )

    assert dispatcher._executor._do_progress_goal(item) is True
    assert not si.intent.intent_buffer


# ── No intent → empty queue ───────────────────────────────────────────

def test_no_intent_no_actions():
    drive, si, dispatcher = _setup()
    queue = dispatcher.tick(si)
    # Only system/energy rules might fire; verify no intent-driven actions
    intent_actions = [a for a in queue if a.source == "intent"]
    assert len(intent_actions) == 0


# ── Multiple intents ──────────────────────────────────────────────────

def test_multiple_intents_all_produce_actions():
    drive, si, dispatcher = _setup()
    _push_intent(si, "GREET")
    _push_intent(si, "REFLECT")
    _push_intent(si, "CARE")
    queue = dispatcher.tick(si)
    intent_actions = [a for a in queue if a.source == "intent"]
    assert len(intent_actions) == 3


# ── Cooldown ──────────────────────────────────────────────────────────

def test_cooldown_blocks_repeat():
    drive, si, dispatcher = _setup()
    _push_intent(si, "GREET")
    # First tick produces action and records cooldown
    queue1 = dispatcher.tick(si)
    assert len(queue1) == 1
    dispatcher._record_fired(queue1[0].cooldown_key)
    # Second tick with same intent should be blocked by cooldown
    _push_intent(si, "GREET")  # push another one (first was consumed? no, tick doesn't consume)
    # Actually, tick doesn't consume intents. Let's just verify cooldown check.
    queue2 = dispatcher.tick(si)
    # GREET intent is still in buffer, but cooldown should block it
    greet_actions = [a for a in queue2 if a.metadata.get("intent_type") == "GREET"]
    assert len(greet_actions) == 0


def test_urgent_intent_only_bypasses_cooldown_for_first_submission():
    drive, si, dispatcher = _setup()
    si.intent.urgent_intents.add("greet")
    _push_intent(si, "GREET")
    dispatcher.inject_conscious_living(SimpleNamespace(
        consciousness=SimpleNamespace(get_self_image=lambda: si),
    ))
    dispatcher._autonomous_executor = SimpleNamespace(submit=lambda _item: True)

    first = dispatcher.tick(si)
    assert len(first) == 1
    assert dispatcher.process_queue() is True
    assert "greet" not in si.intent.urgent_intents

    second = dispatcher.tick(si)
    assert not [
        item for item in second
        if item.metadata.get("intent_type") == "GREET"
    ]


def test_inflight_intent_is_skipped_before_it_reaches_the_action_queue():
    _drive, si, dispatcher = _setup()
    si.contribute_intent({
        "type": "TALK",
        "priority": 70,
        "content": "继续聊聊",
        "scope_type": "person",
        "user_id": "person-a",
    })
    intent_id = si.intent.intent_buffer[0]["intent_id"]
    dispatcher._autonomous_executor = SimpleNamespace(
        has_inflight_intent=lambda candidate: candidate == intent_id,
        submit=lambda _item: pytest.fail("inflight intent must not be submitted again"),
    )

    assert dispatcher.tick(si) == []
    assert dispatcher.process_queue() is False


def _add_message(si, kind, person, message, *, priority=50, at=1, session=""):
    si.contribute_intent({
        "type": kind, "user_id": person, "session_id": session,
        "params": {"message": message}, "priority": priority, "trigger_time": at,
    })
    return si.intent.intent_buffer[-1]["intent_id"]


@pytest.mark.parametrize("kind", ["EXPRESS", "TALK", "CARE", "GREET"])
def test_unreachable_recipient_does_not_block_other_people(kind):
    _, si, dispatcher = _setup()
    send = Mock(side_effect=[False, True])
    dispatcher.inject_conscious_living(SimpleNamespace(
        consciousness=SimpleNamespace(get_self_image=lambda: si),
        _send_proactive=send, agent=None, drive=None,
    ))
    low = _add_message(si, kind, "a", "low", priority=60)
    later = _add_message(si, kind, "a", "later", priority=70, at=3)
    first = _add_message(si, kind, "a", "first", priority=70, at=2)
    other = _add_message(si, kind, "b", "other", session="chat-b")

    actions = dispatcher.tick(si)
    assert [a.metadata["intent_id"] for a in actions] == [first, other]
    assert dispatcher.process_queue()
    assert [call.args for call in send.call_args_list] == [("first",), ("other",)]
    assert [call.kwargs for call in send.call_args_list] == [
        {"user_id": "a", "session_id": None},
        {"user_id": "b", "session_id": "chat-b"},
    ]
    assert {i["intent_id"] for i in si.intent.intent_buffer} == {first, low, later}


def test_proactive_cooldown_is_per_person_not_per_session_or_global():
    _, si, dispatcher = _setup()
    dispatcher._autonomous_executor = SimpleNamespace(submit=lambda _item: True)
    _add_message(si, "EXPRESS", "a", "one", session="a1")
    assert len(dispatcher.tick(si)) == 1
    assert dispatcher.process_queue()
    _add_message(si, "EXPRESS", "a", "two", priority=90, session="a2")
    _add_message(si, "EXPRESS", "b", "other")
    _add_message(si, "TALK", "a", "different")
    assert {item.content for item in dispatcher.tick(si)} == {"other", "different"}
    si.intent.urgent_intents.add("express")
    assert {item.content for item in dispatcher.tick(si)} == {"other", "different"}


def test_inflight_is_scoped_to_one_recipient_even_when_priority_changes():
    _, si, dispatcher = _setup()
    sending = _add_message(si, "EXPRESS", "a", "sending", priority=80)
    dispatcher._autonomous_executor = SimpleNamespace(
        has_inflight_intent=lambda candidate: candidate == sending,
    )
    _add_message(si, "EXPRESS", "b", "ready")
    assert [item.content for item in dispatcher.tick(si)] == ["ready"]
    _add_message(si, "EXPRESS", "a", "new", priority=90)
    assert [item.content for item in dispatcher.tick(si)] == ["ready"]


def test_cooldown_expires():
    drive, si, dispatcher = _setup()
    _push_intent(si, "GREET")
    queue1 = dispatcher.tick(si)
    assert len(queue1) == 1
    dispatcher._record_fired(queue1[0].cooldown_key)
    # Manually expire cooldown
    dispatcher._cooldown[queue1[0].cooldown_key] = time.time() - 99999
    # Now it should fire again
    queue2 = dispatcher.tick(si)
    greet_actions = [a for a in queue2 if a.metadata.get("intent_type") == "GREET"]
    assert len(greet_actions) == 1


# ── Energy gating ─────────────────────────────────────────────────────

def test_energy_critical_blocks_proactive():
    drive, si, dispatcher = _setup()
    drive.energy.level = 0.1  # below 0.15 silent threshold
    _push_intent(si, "GREET")
    queue = dispatcher.tick(si)
    proactive = [a for a in queue if a.action_type.value == "proactive"]
    assert len(proactive) == 0


def test_energy_low_allows_intent():
    """At energy 0.2 (between 0.15 and 0.3), intent-driven actions still pass."""
    drive, si, dispatcher = _setup()
    drive.energy.level = 0.2  # below 0.3 low threshold, above 0.15 silent
    _push_intent(si, "GREET")
    queue = dispatcher.tick(si)
    # Intent source should still pass (only desire/idle blocked at low energy)
    intent_actions = [a for a in queue if a.source == "intent"]
    assert len(intent_actions) == 1


# ── Idle trigger ──────────────────────────────────────────────────────

def test_unowned_idle_rule_does_not_create_external_action():
    drive, si, dispatcher = _setup()
    si.perception.user_idle_duration = 3600
    queue = dispatcher.tick(si)
    idle_actions = [a for a in queue if a.source == "idle"]
    assert idle_actions == []


def test_idle_below_threshold_no_trigger():
    drive, si, dispatcher = _setup()
    si.perception.user_idle_duration = 100  # below default 600s
    queue = dispatcher.tick(si)
    idle_actions = [a for a in queue if a.source == "idle"]
    assert len(idle_actions) == 0


# ── Energy low notification ───────────────────────────────────────────

def test_energy_low_notification():
    drive, si, dispatcher = _setup()
    drive.energy.level = 0.05  # very low
    queue = dispatcher.tick(si)
    notify_actions = [a for a in queue if a.action_type.value == "notify"]
    assert len(notify_actions) == 1


# ── Desire rules ──────────────────────────────────────────────────────

def test_desire_cognition_threshold():
    """Cognition desire threshold is > 1.0 (deliberately high). At 0.8 it should not fire."""
    drive, si, dispatcher = _setup()
    drive.desire.cognition = 0.8  # below threshold 1.0
    queue = dispatcher.tick(si)
    desire_actions = [a for a in queue if a.source == "desire"]
    assert len(desire_actions) == 0


# ── Edge cases ─────────────────────────────────────────────────────────

def test_unknown_intent_no_match():
    """Unknown intent type should not crash — just no match."""
    drive, si, dispatcher = _setup()
    _push_intent(si, "UNKNOWN_INTENT_TYPE_XYZ")
    queue = dispatcher.tick(si)
    intent_actions = [a for a in queue if a.source == "intent"]
    assert len(intent_actions) == 0


def test_intent_buffer_not_consumed_by_tick():
    """tick() reads intents but does NOT remove them from buffer.

    This means the same intent can fire on every tick if not cleared externally.
    """
    drive, si, dispatcher = _setup()
    _push_intent(si, "GREET")
    initial_len = len(si.intent.intent_buffer)

    dispatcher.tick(si)
    # Buffer should still contain the GREET intent
    assert len(si.intent.intent_buffer) == initial_len


def test_cooldown_key_isolation():
    """Different intents have different cooldown keys — one doesn't block the other."""
    drive, si, dispatcher = _setup()
    _push_intent(si, "GREET")
    queue1 = dispatcher.tick(si)
    dispatcher._record_fired(queue1[0].cooldown_key)

    # GREET cooldown should NOT block CARE
    _push_intent(si, "CARE")
    queue2 = dispatcher.tick(si)
    care_actions = [a for a in queue2 if a.metadata.get("intent_type") == "CARE"]
    assert len(care_actions) == 1


def test_empty_intent_buffer_system_rules_still_fire():
    """Even with no intents, system rules (energy notif) can fire."""
    drive, si, dispatcher = _setup()
    drive.energy.level = 0.05  # very low → energy notification fires
    si.intent.intent_buffer.clear()
    queue = dispatcher.tick(si)
    # System rules should still work
    assert len(queue) >= 1


def test_intent_priority_from_rule_not_buffer():
    """Action priority comes from the rule definition, NOT the intent buffer entry."""
    drive, si, dispatcher = _setup()
    _push_intent(si, "GREET", priority=90)  # buffer entry priority is ignored
    queue = dispatcher.tick(si)
    assert len(queue) == 1
    # GREET rule hardcodes priority=0.8, buffer priority=90 has no effect
    assert queue[0].priority == pytest.approx(0.8)
