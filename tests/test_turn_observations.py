"""P2: timing and receipts use observed data only, with no live model calls."""
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

from xiaomei_brain.gateway.methods.turn_analysis import _turn
from xiaomei_brain.llm.client import LLMClient
from xiaomei_brain.llm.trace_store import ModelTraceStore
from xiaomei_brain.llm.usage_store import UsageStore

from tests.test_memory_evolution import case


def test_work_requires_an_actual_read_and_access(case, tmp_path):
    db, _, _ = case
    store = ModelTraceStore(tmp_path / "traces")
    living = SimpleNamespace(agent=SimpleNamespace(conversation_db=db), model_trace_store=store)
    scope = dict(person_id="alice", session_id="a", turn_id="t")
    mid = db.log("a", "user", "original", "alice", metadata={"turn_id": "past"})
    other = db.log("b", "user", "private", "bob", metadata={"turn_id": "past"})
    db.log("a", "user", "check", "alice", metadata=dict(turn_id="t", attachments=[
        dict(name="input.xlsx", id="att", size=5, _original_digest="a"*64)]))

    def logged(name, data, status="completed"):
        db.log("a", "tool", json.dumps(data), "alice", tool_name=name,
               metadata=dict(turn_id="t", duration_ms=40, observation=dict(
                   started_at=12, approval_ms=15, execution_ms=24, status=status)))

    logged("history_search", dict(messages=[dict(ref=f"msg:{mid}", text="original")]))
    logged("history_read", dict(ref=f"msg:{other}", text="private", source="person"))
    logged("read_document", dict(attachment_id="att", name="input.xlsx", content="contents"), "failed")
    logged("write_document", dict(output_name="output.xlsx", validation=dict(valid=True)))
    logged("present_artifacts", dict(delivered=True))
    db.log("a", "assistant", "sent", "alice", metadata={"turn_id": "t"})
    one = _turn(living, scope)
    assert one["work"]["reads"] == []
    assert one["work"]["receipts"] == []
    assert one["work"]["checks"] == [dict(name="output.xlsx", valid=True)]
    assert one["messages"][3]["status"] == "failed"
    assert one["messages"][3]["timing"]["approval_ms"] == 15
    assert len(one["work"]["files"]) == 1

    logged("memory_evidence", dict(memories=[dict(ref="m0:1", state="pending", sources=[
        dict(source="person", text="original", ref=f"msg:{mid}")])]))
    logged("read_document", dict(name="input.xlsx", attachment_id="att", content="page"))
    logged("history_read", dict(ref=one["work"]["files"][0]["ref"], name="input.xlsx"))
    work = _turn(living, scope)["work"]
    assert work["unresolved"] == ["m0:1"]
    assert len(work["reads"]) == 2  # a header alone does not count
    assert {r["ref"] for r in work["reads"]} == {f"msg:{mid}", work["files"][0]["ref"]}
    assert "private" not in json.dumps(work)

    output = dict(id="file", turn_id="t", name="output.xlsx", size=2, _original_digest="b"*64)
    db.save_artifact("a", output, user_id="alice")
    db.save_artifact("a", dict(output, turn_id="later", presented=True), user_id="alice")
    original = _turn(living, scope)["work"]["files"][-1]
    assert original["kind"] == "artifact" and not original["presented"]
    db.log("a", "user", "show", "alice", metadata=dict(turn_id="later"))
    db.log("a", "tool", json.dumps(dict(attachment_id="att", content="table")), "alice",
           tool_name="read_document", metadata=dict(turn_id="later"))
    later = _turn(living, dict(scope, turn_id="later"))["work"]
    assert later["reads"][0]["ref"] == work["files"][0]["ref"]
    revision, = later["files"]
    assert revision["presented"] and revision["revision"] and revision["ref"] != original["ref"]


def test_trace_first_text_ignores_reasoning_and_style_resets(tmp_path):
    store = ModelTraceStore(tmp_path / "traces")
    llm = Mock()
    llm._cancel_response_on_signal = LLMClient._cancel_response_on_signal
    llm._transport.get_headers.return_value = {}
    llm._transport.convert_messages.return_value = []
    llm._begin_model_trace.return_value = store.begin(dict(id="x", stream=True))
    llm._finish_model_trace.side_effect = lambda *a, **kw: LLMClient._finish_model_trace(llm, *a, **kw)
    llm._resolve_call_usage.return_value = {}
    llm._last_call_latency_ms = 15
    llm._trace_callback = lambda event, data: store.complete(
        data["id"], response=data["response"], latency_ms=data["latency_ms"])

    def chunks():
        yield "thinking", {"is_reasoning": True}
        yield "\033[0m\n\n", None
        llm.after_reasoning = time.time()
        yield "first", None
        yield "last", None

    llm._transport.stream_iter.return_value = chunks()
    list(LLMClient.chat_stream(llm, []))
    summary, = store.list_records()["items"]
    assert summary["request_at"] <= llm.after_reasoning <= summary["first_text_at"] <= summary["last_text_at"]
    assert summary["latency_ms"] == 15


def test_overlap_excludes_another_person_and_own_turn(tmp_path):
    from xiaomei_brain.gateway.methods.turn_observations import concurrent_usage
    from contextlib import closing

    store = UsageStore(tmp_path / "usage.db")
    with closing(store._connect()) as conn, conn:
        for n, (person, turn, end) in enumerate([("alice", "t", 2), ("bob", "u", 2),
                                                 ("alice", "other", 5), ("alice", "v", 3.2)]):
            conn.execute("""INSERT INTO llm_usage
                (id, person_id, session_id, turn_id, category, provider, model, created_at, latency_ms)
                VALUES (?,?,'a',?,'other','p','m',?,500)""", (str(n), person, turn, end))
    overlaps = concurrent_usage(store, dict(person_id="alice", session_id="a", turn_id="t"),
                                [dict(role="user", time=1), dict(role="assistant", time=3)])
    assert overlaps == [dict(category="other", end=3.2, duration_ms=500)]
