"""Exercise chat continuity without an external model or an Agent's real data."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.test_conversation_driver_steer import FakeParent, _make_driver, _make_goal_manager
from xiaomei_brain.agent.core import Agent
from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.cognition import CognitiveSpace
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


def update(turn, **delta):
    assert turn.receive(json.dumps({"actions": [], "cognition": delta})) == ""
    assert turn.commit()


def test_revise_switch_pause_and_resume():
    space = CognitiveSpace()
    scene = chat()
    update(space.begin_chat(scene), focus="准备展览", understanding="周五开幕", open="场地待定")
    update(space.begin_chat(scene), activity="new", focus="写游记", open="照片待选")
    assert space.begin_chat(scene).previous.activities[0].understanding == ""
    update(space.begin_chat(scene), activity="pause")
    assert "当前：" not in space.begin_chat(scene).prompt([])
    update(space.begin_chat(scene), activity=1, understanding="周四在东馆开幕", open=None)
    exhibition, diary = space.begin_chat(scene).previous.activities
    assert (exhibition.focus, exhibition.understanding, exhibition.open) == (
        "准备展览", "周四在东馆开幕", "",
    )
    assert diary.open == "照片待选"
    no_update = space.begin_chat(scene)
    assert no_update.receive("") == ""
    assert no_update.commit()
    assert "周五" not in space.begin_chat(scene).prompt([])
    assert "周四" in space.begin_chat(scene).prompt([])


def test_scope_owned_by_runtime_not_model():
    space = CognitiveSpace()
    update(space.begin_chat(chat()), focus="私事", owner="bob")
    group = chat(group="conversation:g")
    for other in (chat("bob"), chat(session="two"), group):
        assert "私事" not in space.begin_chat(other).prompt([])
    update(space.begin_chat(group), focus="共同讨论")
    assert "共同讨论" in space.begin_chat(chat("bob", group="conversation:g")).prompt([])
    assert "共同讨论" not in space.begin_chat(chat()).prompt([])
    assert "共同讨论" not in space.begin_chat(chat(group="conversation:h")).prompt([])
    assert "私事" not in CognitiveSpace().begin_chat(chat()).prompt([])
    assert space.begin_chat(chat("global")) is None
    assert space.begin_chat(chat(group="alice")) is None
    disabled = chat()
    disabled._living_cfg = SimpleNamespace(context=SimpleNamespace(prompt_sections={"memory_policy": False}))
    assert space.begin_chat(disabled) is None


def test_staged_turns_do_not_clobber_newer_or_evicted_activities():
    space = CognitiveSpace(capacity=1)
    stale = space.begin_chat(chat())
    stale.receive('{"cognition":{"focus":"旧想法"}}')
    assert not space.begin_chat(chat()).previous.activities
    update(space.begin_chat(chat()), focus="新想法")
    assert not stale.commit()
    for change in ({"activity": 500, "open": "?"}, {"focus": []}, {"understanding": "大" * 900}):
        update(space.begin_chat(chat()), **change)
    turn = space.begin_chat(chat())
    assert turn.previous.activities[0].focus == "新想法"
    assert not turn.previous.activities[0].open
    turn.receive('{"cognition":{"focus":"过期"}}')
    space.begin_chat(chat("bob"))
    assert not turn.commit()
    assert not space.begin_chat(chat()).previous.activities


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
    turn.receive("")
    assert turn.commit()
    following = space.begin_chat(chat())
    prompt = following.prompt([])
    for label in ("自动呈现 m0:1", "搜索返回 m1:2", "查过证据 m0:3", "查阅 source:4", "文档阅读结果 tool:6"):
        assert label in prompt
    for item in ("私密内容", "source:5", "source:7"):
        assert item not in prompt
    following.receive("")
    assert following.commit()
    assert "source:4" not in space.begin_chat(chat()).prompt([])


def test_contacts_follow_an_explicit_activity_not_the_last_question():
    space = CognitiveSpace()
    first = space.begin_chat(chat())
    first.observations.tool("memory_search", "", 2, subject_ref="s:43")
    first.observations.tool("history_read", '{"ref":"source:3","document":{"text":"资料"}}', 3)
    first.observations.tool("history_read", '{"ref":"source:4","name":"目录"}', 4)
    update(first, focus="展览")
    update(space.begin_chat(chat()), activity="new", focus="游记")
    update(space.begin_chat(chat()), activity=1)
    current, other = space.begin_chat(chat()).previous.activities
    assert not other.consulted
    assert "查询对象 s:43" in current.consulted
    assert "查阅 source:3" in current.consulted
    assert "仅见索引 source:4" in current.consulted
    for i in range(5):
        update(space.begin_chat(chat()), activity="new", focus=f"焦点{i}", understanding="事" * 200)
    turn = space.begin_chat(chat())
    assert len(turn.previous.activities) == 4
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
    block = {**payload, "cognition": {"focus": "核对修订", "open": "缺少签收依据"}}
    reply = "收到。<MEMORY>" + json.dumps(block, ensure_ascii=False) + "</MEMORY>"
    agent.llm.chat_stream.return_value = iter([reply[:6], reply[6:]])
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "first", "先看看这份说明")
    assert "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list) == "收到。"
    assert agent.conversation_db.get_recent(1, session_id="main")[0]["content"] == "收到。"
    assert json.loads(agent.memory_extractor.execute_block.call_args.args[0]) == payload

    # Remove every previous chat message. Only the driver's live space can supply this clue.
    agent.messages.clear()
    reply = '已补齐。<MEMORY>{"actions":[],"cognition":{"open":null}}</MEMORY>'
    agent.llm.chat_stream.return_value = iter(["已补齐。"])
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "second", "现在呢？")
    sent = agent.llm.chat_stream.call_args.args[0]
    assert sent[0]["role"] == "system"
    assert "缺少签收依据" in sent[0]["content"]
    assert all("缺少签收依据" not in m["content"] for m in sent[1:])
    assert not driver.cognition.begin_chat(agent).previous.activities[0].open
    assert agent.memory_extractor.execute_block.call_count == 1
    assert agent.llm.chat_stream.call_count == 2
    agent.llm.chat.assert_not_called()


def test_chat_only_inherits_successful_tool_handles(runtime):
    agent, parent, driver = runtime

    @tool(name="history_read", description="Test reader")
    def read(ref: str) -> dict:
        return {"ref": ref, "text": "原件内容"} if ref == "source:1" else {"ref": ref, "error": "missing"}

    agent.tools.register(read)

    def stream(*args, **kwargs):
        if agent.llm.chat_stream.call_count == 1:
            agent.llm._last_stream_response = NormalizedResponse(
                content="", finish_reason="tool_calls", tool_calls=[
                    ToolCall(id=str(i), name="history_read", arguments=json.dumps({"ref": f"source:{i}"}))
                    for i in (1, 2)
                ],
            )
            return iter(())
        agent.llm._last_stream_response = NormalizedResponse(content="好了", finish_reason="stop")
        return iter(["好了"])

    agent.llm.chat_stream.side_effect = stream
    run(driver, "tools", "查看原件")
    prompt = driver.cognition.begin_chat(agent).prompt([])
    assert "source:1" in prompt
    assert "source:2" not in prompt and "原件内容" not in prompt


def test_cancel_after_stream_and_incomplete_reply_do_not_replace_current_activity(runtime):
    agent, parent, driver = runtime
    agent.user_id = "alice"
    update(driver.cognition.begin_chat(agent), focus="原来的思路")
    text = '回复<MEMORY>{"cognition":{"focus":"新的思路"}}</MEMORY>'
    agent.llm.chat_stream.return_value = iter([text])
    agent.llm._last_stream_response = NormalizedResponse(content=text, finish_reason="stop")
    parent.on_chat_flush = lambda: setattr(parent, "_cancel_requested", True)
    driver._run_react(LivingMessage(
        content="打断", user_id="alice", session_id="main", source="human", turn_id="stop",
    ))
    assert driver.status_updates[-1] == ("stop", "interrupted")
    assert driver.cognition.begin_chat(agent).previous.activities[0].focus == "原来的思路"
    parent.on_chat_flush = None
    parent._cancel_requested = False
    for i, truncated in enumerate((text.split("</MEMORY>")[0], text)):
        agent.llm.chat_stream.return_value = iter(truncated)
        agent.llm._last_stream_response = NormalizedResponse(content=truncated, finish_reason="length")
        run(driver, f"incomplete-{i}", "继续")
    assert agent.messages[-1]["content"] == "回复"
    assert "新的思路" not in "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list)
    assert driver.cognition.begin_chat(agent).previous.activities[0].focus == "原来的思路"
