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


def test_revise_switch_pause_and_resume():
    space = CognitiveSpace()
    scene = chat()
    update(space.begin_chat(scene), activity="new", focus="准备展览", understanding="周五开幕", open="场地待定")
    update(space.begin_chat(scene), activity="new", focus="写游记", open="照片待选")
    assert space.begin_chat(scene).previous.activities[0].understanding == ""
    update(space.begin_chat(scene), activity="pause")
    assert "上次复盘关注：" not in space.begin_chat(scene).prompt([])
    update(space.begin_chat(scene), activity=1, understanding="周四在东馆开幕", open=None)
    exhibition, diary = space.begin_chat(scene).previous.activities
    assert (exhibition.focus, exhibition.understanding, exhibition.open) == (
        "准备展览", "周四在东馆开幕", "",
    )
    assert diary.open == "照片待选"
    no_update = space.begin_chat(scene)
    no_update.finish()
    assert no_update.commit()
    assert "周五" not in space.begin_chat(scene).prompt([])
    assert "周四" in space.begin_chat(scene).prompt([])
    update(space.begin_chat(scene), activity=2, open=None, done=True)
    update(space.begin_chat(scene), activity=1)
    assert space.begin_chat(scene).previous.activities[1].done
    update(space.begin_chat(scene), activity=2, done=False, open="需要重排")
    assert not space.begin_chat(scene).previous.activities[0].done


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


def test_staged_turns_do_not_clobber_newer_or_evicted_activities():
    space = CognitiveSpace(capacity=1)
    scene = space.begin_chat(chat())
    stale = space.begin_review(*scene.key, [])
    assert not space.begin_chat(chat()).previous.activities
    update(space.begin_chat(chat()), activity="new", focus="新想法")
    assert not stale.commit([dict(activity="new", focus="旧想法")])
    for change in ({"activity": 500, "open": "?"}, {"activity": 1, "focus": []},
                   {"activity": 1, "understanding": "大" * 900}, {"focus": "未选编号"}):
        update(space.begin_chat(chat()), **change)
    turn = space.begin_chat(chat())
    assert turn.previous.activities[0].focus == "新想法"
    assert not turn.previous.activities[0].open
    review = space.begin_review(*turn.key, [])
    turn.finish()
    space.begin_chat(chat("bob"))
    assert not turn.commit()
    assert not review.commit([dict(activity=1, focus="过期")])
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
    current, other = space.begin_chat(chat()).previous.activities
    assert not other.consulted
    assert current.consulted == "s:43、source:3"
    assert "source:4" not in space.begin_chat(chat()).prompt([])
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
    reply = "收到。"
    reply += "<MEMORY>" + json.dumps(payload, ensure_ascii=False) + "</MEMORY>"
    agent.llm.chat_stream.return_value = iter([reply[:6], reply[6:]])
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "first", "先看看这份说明")
    assert "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list) == "收到。"
    assert agent.conversation_db.get_recent(1, session_id="main")[0]["content"] == "收到。"
    assert json.loads(agent.memory_extractor.execute_block.call_args.args[0]) == payload
    assert not driver.cognition.begin_chat(agent).previous.activities
    update(driver.cognition.begin_chat(agent), activity="new", focus="核对修订", open="缺少签收依据")

    # Remove every previous chat message. Only the driver's live space can supply this clue.
    agent.messages.clear()
    reply = "已补齐。"
    agent.llm.chat_stream.return_value = iter(["已补齐。"])
    agent.llm._last_stream_response = NormalizedResponse(content=reply, finish_reason="stop")
    run(driver, "second", "现在呢？")
    sent = agent.llm.chat_stream.call_args.args[0]
    assert sent[0]["role"] == "system"
    assert "缺少签收依据" in sent[0]["content"]
    assert "上次复盘关注：" in sent[0]["content"]
    assert "## 记忆决策" in sent[0]["content"]
    assert "COGNITION" not in sent[0]["content"]
    assert all("缺少签收依据" not in m["content"] for m in sent[1:])
    assert driver.cognition.begin_chat(agent).previous.activities[0].open == "缺少签收依据"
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
    update(driver.cognition.begin_chat(agent), activity="new", focus="原来的思路")
    text = "回复" + decision(activity=1, focus="新的思路")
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
    for i, truncated in enumerate((text.split("</COGNITION>")[0], text)):
        agent.llm.chat_stream.return_value = iter(truncated)
        agent.llm._last_stream_response = NormalizedResponse(content=truncated, finish_reason="length")
        run(driver, f"incomplete-{i}", "继续")
    assert agent.messages[-1]["content"] == "回复"
    assert "新的思路" not in "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list)
    assert driver.cognition.begin_chat(agent).previous.activities[0].focus == "原来的思路"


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
    assert not driver.cognition.begin_chat(agent).previous.activities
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
    assert not driver.cognition.begin_chat(agent).previous.activities
    assert json.loads(agent.memory_extractor.execute_block.call_args.args[0])["actions"][0]["content"] == "交接"
    assert agent.messages[-1]["content"] == "已收到。"
    assert "".join(c.args[0] for c in parent.on_chat_chunk.call_args_list) == "已收到。"


def test_stream_separates_private_blocks_in_either_order():
    suffix = decision(activity="new", focus="处理问题")
    mem = '<MEMORY>{"actions":[]}</MEMORY>'
    answer = "普通文本 < 3，<CODE>。"
    for text in (answer + suffix + mem, answer + mem + suffix, answer + suffix):
        assert "".join(visible_reply(iter(text))) == answer
