"""Exercise chat continuity without an external model or an Agent's real data."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.test_conversation_driver_steer import FakeParent, _make_driver, _make_goal_manager
from xiaomei_brain.agent.core import Agent
from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.cognition import CognitiveSpace
from xiaomei_brain.cognition.reply import visible_reply
from xiaomei_brain.consciousness.config import LivingConfig
from xiaomei_brain.consciousness.conversation_driver import ConversationDriver
from xiaomei_brain.consciousness.living import LivingMessage
from xiaomei_brain.llm.types import NormalizedResponse, ToolCall
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.extractor import MemoryExtractor
from xiaomei_brain.tools import tool
from xiaomei_brain.tools.registry import ToolRegistry


def chat(person="alice", session="one", group=None):
    return SimpleNamespace(
        user_id=person, session_id=session, memory_extractor=True,
        shared_conversation=bool(group), memory_scope_id=group or person,
    )


def decision(**fields):
    return "<COGNITION>" + json.dumps(fields, ensure_ascii=False) + "</COGNITION>"


def update(turn, **delta):
    review = turn._space.begin_review(*turn.key, [])
    assert review.commit([delta])


def test_readings_live_without_review_and_fade_without_another_chat():
    now = 0
    space = CognitiveSpace(clock=lambda: now)
    scene = chat()
    turn = space.begin_chat(scene)
    turn.prompt([{"id": "m0:7"}])
    turn.observations.tool("history_read", '{"ref":"source:1","text":"内容"}', 1)
    turn.observations.tool("history_read", '{"ref":"source:2","name":"目录"}', 2)
    turn.observations.tool("memory_search", "- [m1:6] [event] 结果", 3, subject_ref="s:5")
    turn.observations.tool("memory_search", "", 4, subject_ref="s:8")
    assert "s:8" not in turn.observations.consulted()
    assert turn.observations.summary().count("s:5") == 1
    turn.observations.tool("memory_evidence", '{"memories":[{"ref":"m0:3","sources":[{"source":"message"}]}]}', 5)
    assert not turn.commit() and not space.snapshot(scene).active
    turn.finish()
    assert turn.commit()
    initial = space.snapshot(scene)
    assert not initial.current
    assert {item.ref for item in initial.active} == {"source:1", "s:5", "m0:3"}
    assert not space.snapshot().active
    for other in (chat("bob"), chat(session="two"), chat(group="conversation:g")):
        assert not space.snapshot(other).active
    now = 10
    assert space.snapshot(scene) == initial
    now = 300
    assert not turn.commit()
    assert space.snapshot(scene).background == initial.active
    now = 3600
    assert not space.snapshot(scene).background and not space.snapshot(scene).active
    again = space.begin_chat(scene)
    assert not again.prompt([])
    again.observations.tool("history_read", '{"ref":"source:1","text":"内容"}', 6)
    again.finish()
    assert again.commit()
    assert [a.ref for a in space.snapshot(scene).active] == ["source:1"]


def test_work_readings_stand_on_their_own_without_guessing_a_focus():
    space = CognitiveSpace()
    work = space.begin_work("alice", "one")
    work.observations.tool("history_read", '{"ref":"source:7","name":"目录"}', None)
    work.observations.tool("memory_search", "- [m0:9] [event] 旁支", None, subject_ref="s:5")
    work.observations.tool("memory_evidence", '{"memories":[{"ref":"m0:3","sources":[{"source":"message"}]}]}', None)
    assert not space.snapshot(chat()).active
    prompt = work.summary_prompt()
    assert "m0:3" in prompt and "s:5" in prompt and "m0:9" not in prompt and "source:7" not in prompt
    assert work.take_summary('{"threads": [') == ""
    assert work.commit()
    assert not work.commit()
    focus, refs = space.begin_chat(chat()).recall_cue("alice", "one")
    assert not focus and set(refs) == {"s:5", "m0:3"}
    assert not space.decision_keys()
    assert not space.begin_work("alice", "")
    assert not space.snapshot(chat(session="other")).active


def test_work_can_change_a_direction_but_not_override_newer_activity():
    space = CognitiveSpace()
    scene = chat()
    turn = space.begin_chat(scene)
    update(turn, activity="new", focus="版本差异")
    work = space.begin_work(*turn.key)
    assert "版本差异" in work.summary_prompt()
    work.take_summary('{"threads":[{"activity":1,"focus":"缺少修订记录"}]}')
    assert work.commit()
    assert "缺少修订记录" in space.begin_chat(scene).prompt(integrated=True)
    assert not work.commit()
    for change in ("chat", "review", "close"):
        late = space.begin_work(*turn.key)
        late.take_summary('{"threads":[{"activity":1,"done":true}]}')
        if change == "chat":
            newer = space.begin_chat(scene)
            newer.finish()
            assert newer.commit()
        elif change == "review":
            update(turn, activity=1, focus="已经收到修订记录，留意版本")
        else:
            space.close()
        before = space.snapshot(scene)
        assert not late.commit()
        assert space.snapshot(scene) == before


def test_agent_own_work_never_becomes_personal_attention():
    space = CognitiveSpace()
    work = space.begin_work("global", "")
    work.take_summary('{"threads":[{"activity":"new","focus":"仍有哪些方法可比较"}]}')
    assert work.commit()
    assert space.snapshot().current.focus == "仍有哪些方法可比较"
    assert not space.snapshot(chat()).current and not space.decision_keys()


def test_passive_decision_does_not_revive_or_extend_a_focus():
    now = 0
    space = CognitiveSpace(clock=lambda: now)
    scene = chat()
    turn = space.begin_chat(scene)
    update(turn, activity="new", focus="先了解船期")
    now = 301
    assert not space.snapshot(scene).current
    assert space.decision_keys() == [turn.key]
    read = space.for_action(*turn.key)
    assert "背景：先了解船期" in read.prompt(integrated=True)
    assert read.recall_cue(*turn.key) == ("先了解船期", ())
    assert not space.for_action("bob", "one") and not space.for_action("global", "")
    read.finish()
    assert not read.commit() and not space.snapshot(scene).current
    now = 3600
    assert not space.decision_keys() and space.for_action(*turn.key) is None
    update(turn, activity="new", focus="明确搁置")
    update(turn, activity="pause")
    assert not space.decision_keys() and space.for_action(*turn.key) is None
    assert space.begin_work(*turn.key) is None
    update(turn, activity=2)
    update(turn, activity=2, done=True)
    assert not space.decision_keys() and space.for_action(*turn.key) is None


def test_same_photo_two_uses_and_independent_time_of_reading():
    now = 0
    space = CognitiveSpace(clock=lambda: now)
    scene = chat()
    key = space.begin_chat(scene).key
    assert space.begin_review(*key, ["source:6"]).commit([
        dict(activity="new", focus="辨认老屋", refs=["source:6"]),
        dict(activity="new", focus="挑选相册", refs=["source:6"]),
    ])
    view = space.snapshot(scene)
    assert view.current.refs == view.other_focuses[0].refs == ("source:6",)
    now = 120
    update(space.begin_chat(scene), activity=2, done=True)
    assert not space.snapshot(scene).current
    update(space.begin_chat(scene), activity=1)
    now = 300
    view = space.snapshot(scene)
    assert view.current.id == 1 and not view.other_focuses
    assert view.background[0].ref == "source:6"
    now = 420
    assert not space.snapshot(scene).current
    photo = space.begin_chat(scene)
    photo.observations.tool("history_read", '{"ref":"source:6","text":"照片"}', 1)
    photo.finish()
    assert photo.commit()
    view = space.snapshot(scene)
    assert view.active[0].ref == "source:6" and not view.current
    assert view.other_focuses[0].touched_at == 120
    now = 3720
    assert not space.snapshot(scene).other_focuses
    assert space.snapshot(scene).background[0].ref == "source:6"


def test_agent_space_outlives_drivers_and_rejects_late_writes_after_close():
    space = CognitiveSpace()
    parent = SimpleNamespace(cognition=space)
    thought = space.notice("窗框上的花纹在哪里见过？")
    assert thought and space.snapshot().current == thought
    own = SimpleNamespace(scope_type="agent", scope_id="global", person_id=None, id="a")
    assert space.activate_activity(own)
    assert space.snapshot().active[0].ref == "activity:a"
    scene = chat()
    scene.turn_id = "t1"
    first = ConversationDriver(parent, None, None, None, None)
    turn = first.cognition.begin_chat(scene)
    turn.finish()
    assert turn.commit()
    second = ConversationDriver(parent, None, None, None, None)
    assert first.cognition is second.cognition is space
    view = second.cognition.snapshot(scene)
    assert not view.current and [item.ref for item in view.active] == ["turn:t1"]
    run = SimpleNamespace(scope_type="person", scope_id="alice", person_id="alice",
                          origin_session_id="one", id="work-1")
    assert not space.activate_activity(run) and not space.activate_activity(run, chat("bob"))
    assert space.activate_activity(run, scene)
    assert space.snapshot(scene).active[0].ref == "activity:work-1"
    late = space.begin_chat(scene)
    review = space.begin_review(*late.key, [])
    space.close()
    late.finish()
    assert not late.commit() and not review.commit([dict(activity="new", focus="迟到")])
    assert not space.begin_chat(scene) and not space.notice("迟到")
    assert not space.snapshot().current and not space.snapshot(scene).active


def test_revise_switch_pause_and_resume():
    space = CognitiveSpace()
    scene = chat()
    update(space.begin_chat(scene), activity="new", focus="核对展览场地", understanding="周五开幕", open="场地待定")
    update(space.begin_chat(scene), activity="new", focus="挑选游记照片")
    assert "核对展览场地" not in space.begin_chat(scene).prompt([])
    update(space.begin_chat(scene), activity="pause")
    assert not space.begin_chat(scene).prompt([])
    review = space.begin_review("alice", "one", [])
    assert "核对展览场地" in review.prompt() and "挑选游记照片" in review.prompt()
    assert "周五开幕" not in review.prompt() and "场地待定" not in review.prompt()
    assert review.commit([dict(activity=1, focus="留意展览日期变化")])
    no_update = space.begin_chat(scene)
    no_update.finish()
    assert no_update.commit()
    assert "周五" not in space.begin_chat(scene).prompt([])
    assert "留意展览日期变化" in space.begin_chat(scene).prompt([])
    update(space.begin_chat(scene), activity=1, done=True)
    assert not space.begin_chat(scene).prompt([])
    update(space.begin_chat(scene), activity=1)
    assert not space.begin_chat(scene).prompt([])
    update(space.begin_chat(scene), activity=2)
    assert "挑选游记照片" in space.begin_chat(scene).prompt([])


def test_review_keeps_focus_without_usable_refs():
    space = CognitiveSpace()
    key = space.begin_chat(chat()).key
    assert space.begin_review(*key, []).commit([
        dict(activity="new", focus="保护隐私与保留现场感", refs=["T2", "T3"]),
        dict(activity="new", focus="入口从何时开始计时", refs=["T3"]),
    ])
    turn = space.begin_chat(chat())
    assert [(a.focus, a.refs) for a in turn.previous.items] == [
        ("入口从何时开始计时", ()), ("保护隐私与保留现场感", ()),
    ]
    assert "入口从何时开始计时" in turn.prompt([])
    assert not turn.recall_refs(*key)


@pytest.mark.parametrize("invalid", [["T3", "m0:99"], "m0:2"])
def test_bad_refs_do_not_erase_prior_links_or_block_focus_changes(invalid):
    space = CognitiveSpace()
    key = space.begin_chat(chat()).key
    assert space.begin_review(*key, ["m0:2"]).commit([
        dict(activity="new", focus="选取片段", refs=["T2", "m0:2", "s:99"]),
    ])
    update(space.begin_chat(chat()), activity=1, focus="核对许可", refs=invalid)
    turn = space.begin_chat(chat())
    assert turn.previous.current.focus == "核对许可"
    assert turn.previous.current.refs == ("m0:2",)
    update(turn, activity=1, refs=[])
    assert not space.begin_chat(chat()).previous.current.refs


def test_scope_owned_by_runtime_not_model():
    space = CognitiveSpace()
    update(space.begin_chat(chat()), activity="new", focus="私事", owner="bob")
    group = chat(group="conversation:g")
    for other in (chat("bob"), chat(session="two"), group):
        assert "私事" not in space.begin_chat(other).prompt([])
    update(space.begin_chat(group), activity="new", focus="共同讨论")
    assert "共同讨论" in space.begin_chat(chat("bob", group="conversation:g")).prompt([])
    assert "共同讨论" not in space.begin_chat(chat()).prompt([])
    assert "共同讨论" not in space.begin_chat(chat(group="conversation:h")).prompt([])
    assert "私事" not in CognitiveSpace().begin_chat(chat()).prompt([])
    assert space.begin_chat(chat("global")) is None
    assert space.begin_chat(chat(group="alice")) is None


def test_cross_chat_only_after_evidence_and_without_other_chat_text():
    space = CognitiveSpace()
    first = space.begin_chat(chat())
    refs = ["m1:7", "m0:9", "source:6", "s:2"]
    assert space.begin_review(*first.key, refs).commit([dict(
        activity="new", focus="私聊中的关注点", refs=refs)])

    def after_reading(scene):
        prior = space.begin_chat(scene)
        prior.observations.tool("memory_evidence", json.dumps({
            "memories": [{"ref": "m1:7", "sources": [{"source": "message"}]}]}), 4)
        prior.finish()
        assert prior.commit()
        return space.begin_chat(scene)

    second = chat(session="two")
    start = space.begin_chat(second)
    assert not start.recall_refs(*start.key) and not start.prompt([])
    for outsider in (chat("bob", "two"), chat(session="two", group="conversation:g")):
        turn = after_reading(outsider)
        assert not turn.recall_refs(*turn.key) and "私聊" not in turn.prompt([])
    turn = after_reading(second)
    assert turn.recall_refs(*turn.key) == {1: ("m0:9", "s:2")}
    assert "私聊中的关注点" not in turn.prompt([]) and "source:6" not in turn.prompt([])
    turn.finish()
    assert turn.commit()
    assert not space.begin_chat(second).recall_refs(*turn.key)
    update(space.begin_chat(chat()), activity="pause")
    assert not after_reading(second).recall_refs(*turn.key)
    update(space.begin_chat(chat()), activity=1)
    assert not space.begin_chat(second).recall_refs(*turn.key)
    assert after_reading(second).recall_refs(*turn.key)
    update(space.begin_chat(chat()), activity=1, done=True)
    assert not space.begin_chat(second).recall_refs(*turn.key)


def test_staged_turns_do_not_clobber_newer_or_evicted_activities():
    space = CognitiveSpace(capacity=1)
    scene = space.begin_chat(chat())
    stale = space.begin_review(*scene.key, [])
    assert not space.begin_chat(chat()).previous.items
    update(space.begin_chat(chat()), activity="new", focus="新想法")
    assert not stale.commit([dict(activity="new", focus="旧想法")])
    for change in ({"activity": 500, "open": "?"}, {"activity": 1, "focus": []},
                   {"activity": 1, "focus": "大" * 900}, {"focus": "未选编号"}):
        update(space.begin_chat(chat()), **change)
    turn = space.begin_chat(chat())
    assert turn.previous.items[0].focus == "新想法"
    assert not turn.previous.items[0].refs
    review = space.begin_review(*turn.key, [])
    turn.finish()
    space.begin_chat(chat("bob"))
    assert not turn.commit()
    assert not review.commit([dict(activity=1, focus="过期")])
    assert not space.begin_chat(chat()).previous.items


def test_only_deliberate_lookup_cues_background_without_switching_or_self_reinforcement():
    space = CognitiveSpace()
    key = space.begin_chat(chat()).key
    assert space.begin_review(*key, ["m1:5", "source:3", "source:6"]).commit([
        dict(activity="new", focus="辨认老屋", refs=["m1:5", "source:3", "source:6"]),
        dict(activity="new", focus="选相册照片", refs=["source:6"]),
    ])
    passive = space.begin_chat(chat())
    passive.prompt([dict(id="m1:5")])
    passive.observations.tool("memory_search", "- [m1:5] [event] 照片", 1)
    passive.observations.tool("history_read", '{"ref":"source:3","name":"老照片"}', 2)
    passive.finish()
    assert passive.commit()
    direct = space.begin_chat(chat())
    assert "辨认老屋" not in direct.prompt([])
    direct.observations.tool("history_read", '{"ref":"source:3","text":"正文"}', 3)
    direct.finish()
    assert direct.commit()
    following = space.begin_chat(chat())
    assert "辨认老屋" in following.prompt([]) and "选相册照片" in following.prompt([])
    assert following.previous.current.id == 2 and not following.recall_refs(*key)
    following.finish()
    assert following.commit()
    ambiguous = space.begin_chat(chat())
    assert "辨认老屋" not in ambiguous.prompt([])
    ambiguous.observations.tool("history_read", '{"ref":"source:6","text":"正文"}', 4)
    ambiguous.finish()
    assert ambiguous.commit()
    assert "辨认老屋" not in space.begin_chat(chat()).prompt([])


def test_observations_retain_only_bounded_handles_for_one_turn():
    space = CognitiveSpace()
    turn = space.begin_chat(chat())
    turn.prompt([{"id": "m0:1", "summary": "私密内容"}])
    turn.observations.tool("memory_search", "- [m1:2] [event] 私密内容", 2)
    turn.observations.tool("memory_evidence", json.dumps({
        "memories": [{"ref": "m0:3", "sources": [{"source": "message", "text": "私密内容"}]}],
    }), 3)
    turn.observations.tool("history_read", '{"ref":"source:4","text":"私密内容"}', 4)
    turn.observations.tool("history_read", '{"ref":"source:5","error":"missing"}', 5)
    turn.observations.tool("read_document", "私密内容", 6)
    turn.observations.tool("other", '{"ref":"source:7"}', 7)
    turn.finish()
    assert turn.commit()
    following = space.begin_chat(chat())
    prompt = following.prompt([])
    for label in ("自动呈现 m0:1", "搜索返回 m1:2", "查过证据 m0:3", "查阅 source:4", "文档阅读结果 tool:6"):
        assert label in prompt
    for item in ("私密内容", "source:5", "source:7"):
        assert item not in prompt
    following.finish()
    assert following.commit()
    assert "source:4" not in space.begin_chat(chat()).prompt([])


def test_review_and_chat_can_finish_in_either_order_without_losing_newer_contacts():
    space = CognitiveSpace()
    first = space.begin_chat(chat())
    first.observations.tool("memory_search", "", 2, subject_ref="s:43")
    first.observations.tool("history_read", '{"ref":"source:3","document":{"text":"资料"}}', 3)
    first.observations.tool("history_read", '{"ref":"source:4","name":"目录"}', 4)
    review = space.begin_review(*first.key, ["s:43", "source:3"])
    first.finish()
    assert first.commit()
    assert review.commit([dict(activity="new", focus="展览", refs=["s:43", "source:3", "source:99"]),
                          dict(activity="new", focus="游记")])
    second = space.begin_chat(chat())
    assert "查询对象 s:43" in second.prompt([])
    assert "查阅 source:3" in second.prompt([])
    assert "仅见索引 source:4" in second.prompt([])
    update(second, activity=1)
    second.finish()
    assert second.commit()
    current, other = space.begin_chat(chat()).previous.items
    assert not other.refs
    assert current.refs == ("s:43", "source:3")
    assert "source:4" not in space.begin_chat(chat()).prompt([])
    for i in range(5):
        update(space.begin_chat(chat()), activity="new", focus=f"焦点{i}" + "事" * 95)
    turn = space.begin_chat(chat())
    assert len(turn.previous.items) == 4
    assert "焦点4" in turn.prompt([])
    assert estimate_tokens(turn.prompt([])) <= 900


@pytest.fixture
def runtime(tmp_path):
    db = ConversationDB(tmp_path / "chat.db")
    agent = Agent(llm=Mock(), tools=ToolRegistry(), system_prompt="", max_steps=3)
    agent.conversation_db = db
    agent.memory_extractor = MemoryExtractor(conversation_db=db)
    agent.memory_extractor.execute_block = Mock()
    agent.memory_scope_id = "alice"
    agent.llm._reasoning_end_yielded = False
    parent = FakeParent(agent)
    parent.assemble_context = True
    parent.on_chat_chunk = Mock()
    driver = _make_driver(parent, _make_goal_manager(), agent)
    driver.cognition = CognitiveSpace()
    try:
        yield agent, parent, driver
    finally:
        db.close()


def run(driver, turn, message):
    driver._run_react(LivingMessage(
        content=message, user_id="alice", session_id="main", source="human", turn_id=turn,
    ))
    assert driver.status_updates[-1] == (turn, "complete")


def test_two_real_chat_turns_inherit_without_message_history(runtime):
    agent, parent, driver = runtime
    payload = {"actions": [{"type": "ADD", "content": "已收到修改说明"}]}
    reply = "收到。"
    reply += "<MEMORY>" + json.dumps(payload, ensure_ascii=False) + "</MEMORY>"
    agent.llm.chat_stream.return_value = iter([reply[:6], reply[6:]])
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "first", "先看看这份说明")
    assert "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list) == "收到。"
    assert agent.conversation_db.get_recent(1, session_id="main")[0]["content"] == "收到。"
    assert json.loads(agent.memory_extractor.execute_block.call_args.args[0]) == payload
    assert not driver.cognition.begin_chat(agent).previous.items
    update(driver.cognition.begin_chat(agent), activity="new", focus="核对修订的签收依据")

    # Remove every previous chat message. Only the driver's live space can supply this clue.
    agent.messages.clear()
    reply = "已补齐。"
    agent.llm.chat_stream.return_value = iter(["已补齐。"])
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "second", "现在呢？")
    sent = agent.llm.chat_stream.call_args.args[0]
    assert sent[0]["role"] == "system"
    assert "核对修订的签收依据" in sent[0]["content"]
    assert "此前关注：" in sent[0]["content"]
    assert "## 记忆决策" in sent[0]["content"]
    assert "COGNITION" not in sent[0]["content"]
    assert all("核对修订的签收依据" not in m["content"] for m in sent[1:])
    assert driver.cognition.begin_chat(agent).previous.items[0].focus == "核对修订的签收依据"
    assert agent.memory_extractor.execute_block.call_count == 1
    assert agent.llm.chat_stream.call_count == 2
    agent.llm.chat.assert_not_called()


def test_realtime_answer_matches_history_even_when_stream_mentions_memory(runtime):
    from xiaomei_brain.consciousness.event_hub import EventHub
    from xiaomei_brain.llm.client import LLMClient

    agent, parent, driver = runtime
    answer = "登记表做好了，空白行也有公式。"
    client = agent.llm
    client._cancel_response_on_signal = LLMClient._cancel_response_on_signal
    client._transport.get_headers.return_value = {}
    client._transport.convert_messages.return_value = []
    client._transport.stream_iter.return_value = [
        ("\n\x1b[2m", {"is_reasoning": True}),
        ("草稿 <MEM", {"is_reasoning": True}),
        ("ORY> 和 <COGNITION>", {"is_reasoning": True}),
        ("\x1b[0m\n\n", None),
        (answer, None),
        ("", {"content_raw": answer + '<MEMORY>{"actions":[]}</MEMORY>', "finish_reason": "stop"}),
    ]
    client.chat_stream.side_effect = lambda *a, **kw: LLMClient.chat_stream(client, *a, **kw)
    events = []
    parent._event_hub = EventHub()
    parent._event_hub.subscribe(events.append)
    parent._event_hub.subscribe(driver.cognition.observe_realtime)
    driver._deliver_response = ConversationDriver._deliver_response
    driver._scheduler.tick = Mock()
    msg = LivingMessage("做登记表", user_id="alice", session_id="main", turn_id="report")
    driver.cognition.start_realtime("alice", msg)
    driver._run_react(msg)

    assert "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list).endswith("\x1b[0m\n\n" + answer)
    saved = agent.conversation_db.get_recent(1, session_id="main")[0]["content"]
    assert events[-1].name == "message.complete"
    assert events[-1].payload["text"] == saved == answer
    assert driver._scheduler.tick.call_args.kwargs["display_content"] == answer
    scene, ids = driver.cognition.realtime_view("alice", "alice", "main")
    assert ids == {"report"} and answer in scene and "草稿" not in scene
    client.chat.assert_not_called()
    agent.memory_extractor.execute_block.assert_called_once()


def test_empty_final_does_not_reuse_a_previous_answer_or_display_text(runtime):
    agent, parent, driver = runtime
    driver._deliver_response = Mock()
    for turn, text, display in (("one", "上轮答复", "上轮答复"), ("two", "", "中途输出")):
        agent.llm.chat_stream.return_value = iter([display])
        agent.llm._last_stream_response = NormalizedResponse(content=text, finish_reason="stop")
        run(driver, turn, "继续")
        assert driver._deliver_response.call_args.args[3] == text


def test_chat_only_inherits_successful_tool_handles(runtime):
    agent, parent, driver = runtime

    @tool(name="history_read", description="Test reader")
    def read(ref: str) -> dict:
        return {"ref": ref, "text": "原件内容"} if ref == "source:1" else {"ref": ref, "error": "missing"}

    agent.tools.register(read)

    def stream(*args, **kwargs):
        if agent.llm.chat_stream.call_count == 1:
            agent.llm._last_stream_response = NormalizedResponse(
                content="我先看一下。", finish_reason="tool_calls", tool_calls=[
                    ToolCall(id=str(i), name="history_read", arguments=json.dumps({"ref": f"source:{i}"}))
                    for i in (1, 2)
                ],
            )
            return iter(["我先看一下。"])
        agent.llm._last_stream_response = NormalizedResponse(content="好了", finish_reason="stop")
        return iter(["好了"])

    agent.llm.chat_stream.side_effect = stream
    driver._deliver_response = Mock()
    run(driver, "tools", "查看原件")
    assert driver._deliver_response.call_args.args[3] == "好了"
    assert {item.ref for item in driver.cognition.snapshot(agent).active} == {"turn:tools", "source:1"}
    prompt = driver.cognition.begin_chat(agent).prompt([])
    assert "source:1" in prompt
    assert "source:2" not in prompt and "原件内容" not in prompt


def test_cancel_after_stream_and_incomplete_reply_do_not_replace_current_activity(runtime):
    agent, parent, driver = runtime
    agent.user_id = "alice"
    update(driver.cognition.begin_chat(agent), activity="new", focus="原来的思路")
    text = "回复" + decision(activity=1, focus="新的思路")
    agent.llm.chat_stream.return_value = iter([text])
    agent.llm._last_stream_response = NormalizedResponse(content=text, finish_reason="stop")
    parent.on_chat_flush = lambda: setattr(parent, "_cancel_requested", True)
    driver._run_react(LivingMessage(
        content="打断", user_id="alice", session_id="main", source="human", turn_id="stop",
    ))
    assert driver.status_updates[-1] == ("stop", "interrupted")
    assert driver.cognition.begin_chat(agent).previous.items[0].focus == "原来的思路"
    parent.on_chat_flush = None
    parent._cancel_requested = False
    for i, truncated in enumerate((text.split("</COGNITION>")[0], text)):
        agent.llm.chat_stream.return_value = iter(truncated)
        agent.llm._last_stream_response = NormalizedResponse(content=truncated, finish_reason="length")
        run(driver, f"incomplete-{i}", "继续")
    assert agent.messages[-1]["content"] == "回复"
    assert "新的思路" not in "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list)
    assert driver.cognition.begin_chat(agent).previous.items[0].focus == "原来的思路"


def test_chat_cannot_update_thoughts_even_with_legacy_suffix(runtime):
    agent, parent, driver = runtime
    agent.memory_extractor = None
    agent._living_cfg = LivingConfig()
    agent._living_cfg.context.prompt_sections["memory_policy"] = False
    reply = "继续。" + decision(activity="new", focus="核对交接", open="份数未知")
    agent.llm.chat_stream.return_value = iter(reply)
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "no-memory", "先帮我看看")
    system = agent.llm.chat_stream.call_args.args[0][0]["content"]
    assert "## 记忆决策" not in system and "COGNITION" not in system
    assert not driver.cognition.begin_chat(agent).previous.items
    assert agent.conversation_db.get_recent(1, session_id="main")[0]["content"] == "继续。"
    assert agent.llm.chat_stream.call_count == 1


def test_unavailable_or_malformed_review_does_not_clear_existing_thoughts():
    space = CognitiveSpace()
    assert space.begin_review("alice", "one", []) is None
    turn = space.begin_chat(chat())
    update(turn, activity="new", focus="核对")
    for changes in (None, {}, "bad", [], [[], {"activity": 8, "done": True}]):
        space.begin_review(*turn.key, []).commit(changes)
        assert "核对" in space.begin_chat(chat()).prompt([])


@pytest.mark.parametrize("suffix", [
    "<COGNITION>oops</COGNITION>",
    "<COGNITION>{",
    "",
])
def test_bad_or_missing_decision_does_not_block_memory_or_trigger_retries(runtime, suffix):
    agent, parent, driver = runtime
    reply = '已收到。' + suffix + '<MEMORY>{"actions":[{"type":"ADD","content":"交接"}]}</MEMORY>'
    agent.llm.chat_stream.return_value = iter(reply)
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "bad", "交接")
    assert agent.llm.chat_stream.call_count == 1
    assert not driver.cognition.begin_chat(agent).previous.items
    assert json.loads(agent.memory_extractor.execute_block.call_args.args[0])["actions"][0]["content"] == "交接"
    assert agent.messages[-1]["content"] == "已收到。"
    assert "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list) == "已收到。"


def test_stream_separates_private_blocks_in_either_order():
    suffix = decision(activity="new", focus="处理问题")
    mem = '<MEMORY>{"actions":[]}</MEMORY>'
    answer = "普通文本 < 3，<CODE>。"
    for text in (answer + suffix + mem, answer + mem + suffix, answer + suffix):
        assert "".join(visible_reply(iter(text))) == answer
