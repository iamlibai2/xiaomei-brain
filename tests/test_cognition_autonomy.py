"""A live conversation sees its own decisions and the actual execution receipts."""

from types import SimpleNamespace

import pytest

from xiaomei_brain.activity import ActivityService, ActivityStore
from xiaomei_brain.agent.render_execution_context import render_execution_context
from xiaomei_brain.cognition import CognitiveSpace
from xiaomei_brain.consciousness.action_item import ActionItem, ActionType
from xiaomei_brain.consciousness.autonomous_executor import AutonomousBehaviorExecutor
from xiaomei_brain.consciousness.event_hub import EventHub
from xiaomei_brain.consciousness.intent import Intent, IntentType
from xiaomei_brain.consciousness.self_modules import SelfIntent


@pytest.fixture
def chat(tmp_path):
    slot = SelfIntent()
    hub = EventHub()
    space = CognitiveSpace(pending_intents=lambda: slot.intent_buffer)
    hub.subscribe(space.observe_activity)
    agent = SimpleNamespace(
        user_id="alice", memory_scope_id="alice", session_id="one", shared_conversation=False,
        activity_service=ActivityService(ActivityStore(tmp_path / "agent.db"), publish=hub.publish),
        cognitive_space=space, slot=slot,
    )
    space.begin_chat(agent)
    return agent


def decide(chat, action="核对草图", person="alice", session="one", **params):
    kind = IntentType.ADVANCE_MISSION if "mission_id" in params else IntentType.WORK
    row = Intent(kind, 55, "交稿前需要核实", params={
        "action": action, "user_id": person, "session_id": session, **params,
    }).to_dict()
    chat.slot.intent_buffer.append(row)
    return row


def dispatch(chat, row):
    kind = ActionType.MISSION if "mission_id" in row["params"] else ActionType.WORK
    item = ActionItem(kind, .5, "", row["content"], "intent", "same-key",
                      metadata={**row, "intent_params": row["params"]})
    return AutonomousBehaviorExecutor(chat, lambda *_: True)._create_activity(item)


def prompt(chat):
    text = render_execution_context(chat, "刚才在做什么？")
    assert text.count("<shared_experience>") <= 1
    return text.partition("<shared_experience>")[2].partition("</shared_experience>")[0]


def test_chat_sees_one_decision_then_progress_and_separate_delivery(chat):
    row = decide(chat, message="未发送的草稿")
    text = prompt(chat)
    assert "核对草图" in text and "交稿前需要核实" in text
    assert "未发送的草稿" not in text and "execution=" not in text
    ref = dispatch(chat, row)
    text = prompt(chat)
    assert text.count("核对草图") == 1 and "execution=queued" in text
    service = chat.activity_service
    service.start(ref, runtime_session_id="autonomous:work:a")
    service.report_progress(ref, summary="比对完成一半", current_step="尺寸")
    text = prompt(chat)
    assert "execution=running" in text and "尺寸" in text and "比对完成一半" in text
    assert chat.cognitive_space.snapshot(chat).active[0].ref == f"activity:{ref}"
    service.pause(ref, reason="realtime_message")
    text = prompt(chat)
    assert "execution=paused" in text and "realtime_message" in text
    service.resume(ref)
    chat.slot.consume(row["intent_id"])
    service.complete(ref, summary="图纸有两处偏差")
    text = prompt(chat)
    assert "核对草图" in text and "图纸有两处偏差" in text and "execution=completed" in text
    assert "delivery=pending" in text and "realtime_message" not in text
    service.report_delivery(ref, delivered=True)
    assert "delivery=delivered" in prompt(chat)
    assert not chat.slot.intent_buffer


def test_scope_before_and_after_dispatch(chat):
    private = decide(chat, "私人工作", session="")
    local = decide(chat, "会话工作")
    decide(chat, "他人工作", person="bob")
    decide(chat, "全局工作", person="", session="")
    decide(chat, "群内工作", session="room")
    for dispatched in (False, True):
        if dispatched:
            for row in (private, local):
                ref = dispatch(chat, row)
                chat.activity_service.start(ref, runtime_session_id="autonomous:work:b")
                chat.slot.consume(row["intent_id"])
        text = prompt(chat)
        assert "私人工作" in text and "会话工作" in text
        assert "他人工作" not in text and "全局工作" not in text and "群内工作" not in text
        chat.session_id = "two"
        assert "私人工作" in prompt(chat) and "会话工作" not in prompt(chat)
        chat.memory_scope_id, chat.shared_conversation, chat.session_id = "conversation:g", True, "room"
        text = prompt(chat)
        assert "群内工作" in text and "私人工作" not in text and "会话工作" not in text
        chat.memory_scope_id, chat.shared_conversation, chat.session_id = "alice", False, "one"
    chat.user_id = "bob"
    assert not prompt(chat)
    chat.memory_scope_id = "bob"
    assert "他人工作" in prompt(chat) and "私人工作" not in prompt(chat)
    chat.cognitive_space.close()
    assert not prompt(chat)


def test_failure_preserves_decision_without_consuming_or_joining_sibling(chat):
    row = decide(chat, "相同的打算")
    decide(chat, "相同的打算")
    ref = dispatch(chat, row)
    service = chat.activity_service
    service.start(ref, runtime_session_id="autonomous:work:c", summary="正在准备")
    service.fail(ref, message="原件无法打开")
    service.report_delivery(ref, delivered=False)
    text = prompt(chat)
    assert "execution=failed" in text and "原件无法打开" in text and "正在准备" not in text
    assert "delivery=not_delivered" in text and "仍在队列中" in text
    assert text.count("相同的打算") == 2 and len(chat.slot.intent_buffer) == 2


def test_mission_link_does_not_replace_mission_source(chat):
    row = decide(chat, "", mission_id="mission-123")
    ref = dispatch(chat, row)
    chat.slot.consume(row["intent_id"])
    assert chat.activity_service.require(ref).source_id == "mission-123"
    chat.mission_service = SimpleNamespace(
        require=lambda key: SimpleNamespace(checkpoint={"next_step": "等待样品：" + key})
    )
    text = prompt(chat)
    assert "advance_mission" in text and "等待样品：mission-123" in text
    chat._living_cfg = SimpleNamespace(context=SimpleNamespace(prompt_sections={"shared_experience": False}))
    assert not prompt(chat)


def test_ongoing_work_survives_a_busy_activity_log(chat):
    service = chat.activity_service
    ref = dispatch(chat, decide(chat))
    service.start(ref, runtime_session_id="autonomous:work:d")
    for index in range(41):
        run = service.create(
            category="work", kind="scheduled_work", title=f"另一项工作{index}",
            scope_type="session", scope_id="one", origin_session_id="one", person_id="alice",
        )
        service.start(run.id, runtime_session_id=f"autonomous:work:{index}")
        service.complete(run.id, summary="已完成")
    text = prompt(chat)
    assert "核对草图" in text and "execution=running" in text
    assert text.count("execution=") == 6 and "仅有意图记录" not in text
