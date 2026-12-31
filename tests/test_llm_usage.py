from __future__ import annotations

from types import SimpleNamespace

from xiaomei_brain.gateway.server_methods import MethodRouter
from xiaomei_brain.llm.usage import (
    LLMUsageRecord,
    current_usage_context,
    estimate_input_breakdown,
    estimate_detailed_input_breakdown,
    scale_detailed_input_breakdown,
    scale_input_breakdown,
    usage_context,
    vision_usage_context,
)
from xiaomei_brain.llm.usage_store import UsageStore


def _record(**overrides) -> LLMUsageRecord:
    values = {
        "provider": "test-provider",
        "model": "test-model",
        "input_tokens": 100,
        "output_tokens": 40,
        "cached_input_tokens": 10,
        "reasoning_tokens": 5,
        "total_tokens": 140,
        "exact": True,
        "latency_ms": 250.0,
        "person_id": "person-1",
        "session_id": "session-1",
        "turn_id": "turn-1",
        "category": "conversation",
        "input_breakdown": {
            "messages": 40,
            "system": 30,
            "tools": 20,
            "skills": 5,
            "workspace": 5,
        },
    }
    values.update(overrides)
    return LLMUsageRecord(**values)


def test_usage_context_is_scoped_and_restored():
    assert current_usage_context().session_id == ""
    with usage_context(
        person_id="person-1",
        session_id="session-1",
        turn_id="turn-1",
        category="conversation",
    ):
        current = current_usage_context()
        assert current.person_id == "person-1"
        assert current.session_id == "session-1"
        assert current.turn_id == "turn-1"
        assert current.category == "conversation"
    assert current_usage_context().session_id == ""


def test_input_breakdown_attributes_tools_skills_and_workspace():
    messages = [
        {
            "role": "system",
            "content": (
                "base system\n<available_skills>documents</available_skills>\n"
                "<focused_workspace>客户经营</focused_workspace>"
            ),
        },
        {"role": "user", "content": "生成一份文档"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-1",
                "function": {"name": "skill_view", "arguments": '{"name":"documents"}'},
            }],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "完整 Skill 内容"},
    ]
    tools = [{"type": "function", "function": {"name": "skill_view"}}]
    breakdown = estimate_input_breakdown(messages, tools)
    assert breakdown["messages"] > 0
    assert breakdown["system"] > 0
    assert breakdown["tools"] > 0
    assert breakdown["skills"] > 0
    assert breakdown["workspace"] > 0
    scaled = scale_input_breakdown(breakdown, 1000)
    assert sum(scaled.values()) == 1000

    detailed = estimate_detailed_input_breakdown(messages, tools)
    assert detailed["system"] > 0
    assert detailed["user"] > 0
    assert detailed["tool_definitions"] > 0
    assert detailed["tool_calls"] > 0
    assert detailed["skills"] > 0
    assert detailed["workspace"] > 0
    assert detailed["tool_results"] == 0  # skill_view result is attributed to Skill
    scaled_detailed = scale_detailed_input_breakdown(detailed, 1000)
    assert sum(scaled_detailed.values()) == 1000


def test_usage_store_aggregates_period_session_and_turn(tmp_path):
    store = UsageStore(tmp_path / "brain.db")
    store.record(_record())
    store.record(_record(
        turn_id="turn-2",
        category="conversation_vision",
        input_tokens=20,
        output_tokens=10,
        total_tokens=30,
        exact=False,
    ))
    store.record(_record(
        session_id="session-2",
        turn_id="turn-3",
        total_tokens=50,
    ))
    # Even an exact turn-id match does not make a review part of the chat.
    store.record(_record(category="memory_review"))
    store.record(_record(category="dream2", turn_id="dream2_01"))
    summary = store.summary(session_id="session-1")
    for period, totals in summary["periods"].items():
        assert totals["total_tokens"] == 500
        assert totals["exact_calls"] == 4 and totals["estimated_calls"] == 1
        for rows in summary["breakdowns"][period].values():
            assert sum(item["total_tokens"] for item in rows) == 500
            assert sum(item["calls"] for item in rows) == 5
    assert summary["current_session"]["total_tokens"] == 170
    assert summary["current_session"]["calls"] == 2
    assert {item["turn_id"] for item in summary["turns"]} == {"turn-1", "turn-2"}
    turn_2 = next(item for item in summary["turns"] if item["turn_id"] == "turn-2")
    assert turn_2["estimated_calls"] == 1
    turn_1 = next(item for item in summary["turns"] if item["turn_id"] == "turn-1")
    assert turn_1["tool_input_tokens"] == 20
    assert turn_1["skill_input_tokens"] == 5
    assert {item["category"] for item in summary["categories"]} == {
        "conversation", "conversation_vision", "memory_review", "dream2",
    }
    assert summary["periods"]["today"]["tool_input_tokens"] == 100
    assert store.summary()["current_session"]["calls"] == 0
    assert store.list_records(session_id="session-1", category="dream2")["items"][0]["turn_id"] == "dream2_01"

    page = store.list_records(session_id="session-1", limit=1)
    assert len(page["items"]) == 1
    assert page["has_more"] is True


def test_internal_usage_categories_and_vision_scope():
    from xiaomei_brain.agent.core import Agent

    classify = Agent._internal_usage_category
    assert classify("intent") == "intent_decision"
    assert classify("l2_emergence") == "emergence"
    assert classify("mission:abc") == "mission"
    assert classify("work") == "autonomous"
    for caller, expected in [("conversation", "conversation_vision"), ("work", "autonomous"),
                             ("dream2", "dream2"), ("other", "vision")]:
        category = caller if caller == "conversation" else classify(caller)
        with usage_context(category=category, session_id="current", turn_id="t"):
            with vision_usage_context():
                current = current_usage_context()
                assert (current.category, current.session_id, current.turn_id) == (expected, "current", "t")
            assert current_usage_context().category == category


def test_usage_gateway_methods_require_auth_and_return_summary(tmp_path):
    store = UsageStore(tmp_path / "brain.db")
    store.record(_record())
    router = MethodRouter(living=SimpleNamespace(usage_store=store))

    unauthenticated = router.dispatch("conn-1", "req-1", "usage.summary", {})
    assert "error" in unauthenticated

    router._auth_sessions.add("conn-1")
    response = router.dispatch(
        "conn-1",
        "req-2",
        "usage.summary",
        {"session_id": "session-1"},
    )
    assert response["result"]["usage"]["current_session"]["total_tokens"] == 140


def test_usage_summary_includes_current_context_pressure(tmp_path):
    store = UsageStore(tmp_path / "brain.db")
    store.record(_record())
    pressure = {
        "available": True,
        "session_id": "session-1",
        "message_tokens": 12000,
        "message_count": 24,
        "turn_count": 8,
        "max_tokens": 50000,
        "trigger_tokens": 25000,
        "target_tokens": 17500,
        "pressure_ratio": 0.48,
        "reached": False,
    }
    core = SimpleNamespace(
        get_context_compaction_status=lambda session_id: {
            **pressure,
            "session_id": session_id,
        }
    )
    living = SimpleNamespace(
        usage_store=store,
        agent=SimpleNamespace(_agent=core),
    )
    router = MethodRouter(living=living)
    router._auth_sessions.add("conn-1")

    response = router.dispatch(
        "conn-1",
        "req-1",
        "usage.summary",
        {"session_id": "session-1"},
    )

    assert response["result"]["usage"]["context_pressure"] == pressure
