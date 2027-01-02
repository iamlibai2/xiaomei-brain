import pytest

from xiaomei_brain.agent.context_guard import ContextGuard, _count_total, _trim_messages
from xiaomei_brain.llm.usage import usage_context


def _assistant_call(*call_ids: str, content: str = "") -> dict:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": "test_tool", "arguments": "{}"},
            }
            for call_id in call_ids
        ],
    }


def _tool_result(call_id: str, content: str = "ok") -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def test_trim_keeps_multi_tool_exchange_as_one_atomic_unit():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "old " * 200},
        _assistant_call("call-1", "call-2"),
        _tool_result("call-1"),
        _tool_result("call-2"),
        {"role": "assistant", "content": "done"},
    ]

    trimmed = _trim_messages(messages, max_tokens=80)

    assert [message["role"] for message in trimmed] == [
        "system",
        "assistant",
        "tool",
        "tool",
        "assistant",
    ]
    assert trimmed[1]["tool_calls"][0]["id"] == "call-1"
    assert trimmed[2]["tool_call_id"] == "call-1"
    assert trimmed[3]["tool_call_id"] == "call-2"


def test_trim_drops_entire_multi_tool_exchange_when_it_does_not_fit():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "old"},
        _assistant_call("call-1", "call-2"),
        _tool_result("call-1", "large " * 200),
        _tool_result("call-2", "large " * 200),
        {"role": "assistant", "content": "latest"},
    ]

    trimmed = _trim_messages(messages, max_tokens=30)

    assert trimmed == [
        {"role": "system", "content": "system"},
        {"role": "assistant", "content": "latest"},
    ]


def test_context_guard_removes_orphan_tool_results_even_without_trimming():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "hello"},
        _tool_result("missing-call"),
        {"role": "assistant", "content": "answer"},
    ]

    guarded = _trim_messages(messages, max_tokens=1000)

    assert guarded == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "answer"},
    ]


def test_context_guard_strips_incomplete_tool_call_and_results():
    messages = [
        {"role": "system", "content": "system"},
        _assistant_call("call-1", "call-2", content="working"),
        _tool_result("call-1"),
    ]

    guarded = _trim_messages(messages, max_tokens=1000)

    assert guarded == [
        {"role": "system", "content": "system"},
        {"role": "assistant", "content": "working"},
    ]


@pytest.mark.parametrize("stream", [False, True])
def test_guard_bounds_each_request_without_changing_the_actual_tool_results(stream):
    class Client:
        def chat(self, messages, **kwargs):
            return messages, kwargs

        def chat_stream(self, messages, **kwargs):
            yield messages, kwargs

    guard = ContextGuard(Client())
    tools = [{"name": "read"}]
    def cancel():
        return False

    text = "开头" + "a" * 274276 + "末尾"
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "核对报价"},
        dict(_assistant_call("list", "check"), reasoning_content="preserve"),
        _tool_result("list", text),
        _tool_result("check", "error: missing"),
    ]
    with usage_context(category="conversation" if stream else "autonomous"):
        def request():
            if stream:
                return next(guard.chat_stream(messages, tools, cancel_check=cancel))
            return guard.chat(messages, tools, cancel_check=cancel)

        first, kwargs = request()
        assert kwargs["tools"] is tools and kwargs["cancel_check"] is cancel
        assert first[:3] == messages[:3] and first[4] == messages[4]
        preview = first[3]["content"]
        assert first[3]["tool_call_id"] == "list"
        assert preview.startswith("开头") and preview.endswith("末尾")
        assert "已省略" in preview and "分段" in preview and "tool:" not in preview
        assert len(preview) <= 12000
        messages.extend([_assistant_call("more"), _tool_result("more", text)])
        second, _ = request()
        assert len(second[3]["content"]) <= 2000 < len(second[-1]["content"])
        assert second[4] == messages[4]
        assert messages[3]["content"] == messages[-1]["content"] == text


def test_pressure_retains_work_task_and_final_instruction_even_after_intermediate_answer():
    task = {"role": "user", "content": "核对原始任务" * 8}
    messages = [
        {"role": "system", "content": "system"}, task,
        _assistant_call("old"), _tool_result("old", "x" * 9000),
        {"role": "assistant", "content": "draft"},
        {"role": "user", "content": "continue"},
        _assistant_call("a", "b"), _tool_result("a", "资料" * 20000), _tool_result("b", "ok"),
        {"role": "user", "content": "finish"},
    ]
    with usage_context(category="autonomous"):
        last_step = _trim_messages(messages[:-1], 300)
        closing = _trim_messages(messages, 300)
    assert last_step[:2] == closing[:2] == messages[:2]
    assert last_step[-3] == messages[-4] and last_step[-1] == messages[-2]
    assert last_step[-2]["tool_call_id"] == "a" and "省略" in last_step[-2]["content"]
    assert closing[-1] == messages[-1]
    assert closing[-4] == messages[-4] and closing[-2] == messages[-2]
    assert closing[-3]["tool_call_id"] == "a" and "省略" in closing[-3]["content"]
    assert _count_total(last_step) <= 300 and _count_total(closing) <= 300


def test_trim_protects_chat_question_and_steering_not_old_turn():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "old" * 800, "turn_id": "past"},
        {"role": "user", "content": "question", "turn_id": "current"},
        _assistant_call("a"), _tool_result("a", "large " * 9000),
        {"role": "user", "content": "steer", "turn_id": "current"},
        _assistant_call("b"), _tool_result("b", "ok"),
    ]
    assert _trim_messages(messages, 80) == [messages[0], messages[2], *messages[5:]]
