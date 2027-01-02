"""Ordinary WORK has its own execution history; only the public result is delivered."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.agent.core import Agent
from xiaomei_brain.agent.runtime import bind_work_tools
from xiaomei_brain.consciousness.action_dispatcher import ActionDispatcher, ActionExecutor
from xiaomei_brain.consciousness.action_item import ActionItem, ActionType
from xiaomei_brain.llm.types import NormalizedResponse, ToolCall
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.sources import preserve
from xiaomei_brain.people.store import PeopleStore
from xiaomei_brain.tools.base import Tool
from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
from xiaomei_brain.tools.execution_context import current_tool_execution
from xiaomei_brain.tools.dynamic import DynamicToolLoader
from xiaomei_brain.tools.registry import ToolRegistry


def runtime(*responses):
    queue = iter(responses)

    def chat(**kwargs):
        value = next(queue)
        return value(**kwargs) if callable(value) else value

    agent = Agent(SimpleNamespace(chat=Mock(side_effect=chat)), ToolRegistry())
    agent.user_id = agent.memory_scope_id = "alice"
    agent.session_id = "autonomous:work:run"
    agent.turn_id = "work-turn"
    agent.messages = [{"role": "user", "content": "unrelated foreground message"}]
    agent._drain_steer = Mock(side_effect=AssertionError("must not consume chat"))
    return agent


def request():
    return [{"role": "system", "content": "initial context"}, {"role": "user", "content": "核对清单"}]


def call(name, args, ref="first"):
    return ToolCall(ref, name, json.dumps(args))


def test_work_uses_bound_history_and_not_the_runtime_or_live_chat(tmp_path):
    db = ConversationDB(tmp_path / "brain.db")
    people = PeopleStore(db.db_path)
    try:
        people.ensure_session("origin", "person", "alice")
        people.ensure_session("other", "person", "bob")
        data = b"archive-content"
        db.log("origin", "user", "附件已归档", "alice", metadata={"attachments": [{
            "id": "f", "name": "notes.txt", "mime_type": "text/plain", "size": len(data),
            "_original_digest": preserve(tmp_path, data),
        }]})
        db.log("other", "user", "附件不可见", "bob")

        def read(messages, **kwargs):
            page = json.loads(messages[-1]["content"])
            item, = page["messages"]
            assert item["text"] == "附件已归档"
            return NormalizedResponse("", tool_calls=[
                call("history_read", {"ref": item["files"][0]["ref"]}, "next"),
            ])

        agent = runtime(
            NormalizedResponse("", tool_calls=[call("history_search", {"query": "附件"})]),
            read, NormalizedResponse("核对完毕"), NormalizedResponse("摘要"),
        )
        agent.conversation_db = db
        for tool in create_memory_search_tools(agent):
            agent.tools.register(tool)
        assert agent.work(request(), origin_session_id="origin") == "核对完毕"
        sent = agent.llm.chat.call_args_list[2].kwargs["messages"]
        assert json.loads(sent[-1]["content"])["text"] == "archive-content"
        assert "unrelated foreground message" not in str(sent)
        assert len(agent.messages) == 1
        assert agent.session_id == "autonomous:work:run"
        assert db._get_conn().execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    finally:
        db.close()
        people.close()


def register(agent, name, func):
    agent.tools.register(Tool(name=name, description=name, parameters={"type": "object"}, func=func))


def test_work_delivery_route_does_not_grant_history_access(monkeypatch):
    agent = runtime()
    agent.work = Mock(return_value="已完成")
    dispatcher = ActionDispatcher()
    living = SimpleNamespace(
        consciousness=SimpleNamespace(self_image=None), drive=None, agent=None,
        _send_proactive=Mock(return_value=True),
    )
    dispatcher._conscious_living = living
    monkeypatch.setattr("xiaomei_brain.consciousness.action_dispatcher.build_simple_context",
                        Mock(return_value=""))
    item = ActionItem(ActionType.WORK, 0.6, "核对", "说明", "intent", "intent_work",
                      metadata={"scope_type": "person", "user_id": "alice", "session_id": "delivery"})
    assert ActionExecutor(dispatcher).execute(item, runtime=agent)
    assert agent.work.call_args.kwargs["origin_session_id"] == ""
    living._send_proactive.assert_called_once_with("已完成", user_id="alice", session_id="delivery")


def test_work_unconfirmed_publication_is_not_reported_as_delivered():
    agent = runtime(
        NormalizedResponse("", tool_calls=[call("present_artifacts", {"paths": ["sample.txt"]})]),
        NormalizedResponse("尚未交付"), NormalizedResponse("摘要"),
    )
    register(agent, "present_artifacts", lambda paths: {"path": paths, "delivered": True})
    agent.on_artifact = Mock(return_value=[])
    assert agent.work(request(), origin_session_id="origin") == "尚未交付"
    assert "尚未确认交付" in agent.llm.chat.call_args_list[1].kwargs["messages"][-1]["content"]


@pytest.mark.parametrize("explicit", [False, True])
def test_work_presents_valid_output_once_and_not_an_invalid_draft(tmp_path, explicit):
    target = str(tmp_path / "send.xlsx")
    draft = str(tmp_path / "draft.xlsx")
    outputs = iter([dict(success=True, output_path=draft, validation={"delivery_ready": False}),
                    dict(success=True, output_path=target)])
    steps = [NormalizedResponse("", tool_calls=[call("write_document", {}),
                                               call("write_document", {}, "second")])]
    if explicit:
        steps.append(NormalizedResponse("", tool_calls=[
            call("present_artifacts", {"paths": [target]}, "send"),
        ]))
    agent = runtime(*steps, NormalizedResponse("完成"), NormalizedResponse("摘要"))
    agent.on_artifact = Mock(return_value=[{"id": "file", "session_id": "origin"}])
    register(agent, "write_document", lambda: next(outputs))
    published = []

    def present(paths, message=""):
        published.extend(paths)
        return {"path": paths, "delivered": True}

    register(agent, "present_artifacts", present)
    assert agent.work(request(), origin_session_id="origin") == "完成"
    assert published == [target]
    assert sum(c.args[1] == "present_artifacts" for c in agent.on_artifact.call_args_list) == 1
    assert agent.llm.chat.call_count == len(steps) + 2


def test_work_cancel_during_tool_preserves_runtime_and_does_not_publish():
    agent = runtime(NormalizedResponse("", tool_calls=[
        call("write_document", {}), call("next", {}, "second"),
    ]))
    stopped = False

    def write():
        nonlocal stopped
        assert current_tool_execution().session_id == agent.session_id
        stopped = True
        return {"success": True, "output_path": "do-not-send.xlsx"}

    register(agent, "write_document", write)
    next_tool = Mock(return_value="unexpected")
    register(agent, "next", next_tool)
    register(agent, "present_artifacts", next_tool)
    agent.on_artifact = Mock()
    assert agent.work(request(), cancel_check=lambda: stopped) == ""
    next_tool.assert_not_called()
    assert agent.llm.chat.call_count == 1
    assert current_tool_execution() is None


def test_work_discovers_and_pins_only_on_isolated_runtime(monkeypatch):
    monkeypatch.setattr("xiaomei_brain.base.shared_embedder.SharedEmbedder.get_or_create", Mock())
    agent = runtime(
        NormalizedResponse("", tool_calls=[
            call("discover", {"query": "custom_export"}),
            call("skill_view", {"name": "check"}, "skill"),
        ]), NormalizedResponse("done"), NormalizedResponse("summary"),
    )
    for name in ("skill_view", "discover", "private_draft", "custom_export", "custom_check", "forbidden"):
        register(agent, name, Mock(return_value="not expected"))
    live_registry = agent.tools
    live_registry.set_disabled_names({"forbidden"})
    live = DynamicToolLoader(live_registry, top_k=0)
    live.begin_run("foreground")
    live.activate_required_tools(["private_draft"])
    agent._skill_loader = SimpleNamespace(
        list_skills=lambda **kw: [], record_usage=Mock(), build_skill_index_prompt=lambda *a, **kw: "",
        view_skill=lambda name: dict(name=name, description="check", tool_bindings=["custom_check"]),
    )
    agent._capability_registry = SimpleNamespace(discover=lambda *a, **kw: [])
    bind_work_tools(agent, SimpleNamespace(_dynamic_loader=live))
    assert agent.work(request()) == "done"
    steps = [{t["function"]["name"] for t in req.kwargs["tools"]}
             for req in agent.llm.chat.call_args_list[:2]]
    assert steps[0] == {"skill_view", "discover"}
    assert steps[1] == steps[0] | {"custom_export", "custom_check"}
    assert live._active_required_tools == {"private_draft"}
    assert not live._active_discovered_tools
    assert agent.tools is not live_registry and agent.tools.get("forbidden") is None
    assert agent._dynamic_loader._shared is live._shared
