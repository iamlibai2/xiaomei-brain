from types import SimpleNamespace

import pytest

from xiaomei_brain.base import vector_trace
from xiaomei_brain.consciousness.memory_window import _deduplicate_memories
from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
from xiaomei_brain.gateway.server_methods import MethodRouter
from xiaomei_brain.llm.trace_store import ModelTraceStore
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.recall_trace import capture_recall, observe, publish_recall


@pytest.fixture
def scene(tmp_path, monkeypatch):
    db = ConversationDB(tmp_path / "chat.db")
    store = ModelTraceStore(tmp_path / "traces")
    vectors = vector_trace.VectorTraceStore(tmp_path / "vectors.jsonl")
    monkeypatch.setattr(vector_trace, "_TRACE_CALLBACK", vectors.append)
    living = SimpleNamespace(agent=SimpleNamespace(conversation_db=db),
                             model_trace_store=store, vector_trace_store=vectors)
    router = MethodRouter(living=living)
    router._auth_sessions.update(("p", "q"))
    router._identity_contexts.update({n: SimpleNamespace(person_id=n) for n in ("p", "q")})

    def rpc(action, who="p", **kwargs):
        params = {"turn_id": "t", "session_id": "s", **kwargs}
        return router.dispatch(who, "1", "analysis." + action, params)

    yield db, store, vectors, rpc
    db.close()


def test_turn_scope_and_legacy_data(scene):
    db, models, vectors, rpc = scene
    for who, session, turn in [("p", "s", "t"), ("q", "s", "t"), ("p", "s", "u"), ("p", "x", "t")]:
        key = who + session + turn
        db.log(session, "user", key, who, metadata={"turn_id": turn})
        scope = dict(person_id=who, session_id=session, turn_id=turn)
        models.begin(dict(scope, id=key))
        with vector_trace.vector_trace_context(**scope):
            vector_trace.record_vector_trace(source="memory.recall", phase="retrieval", query=key,
                                             candidates=[dict(id="7", name=key, selected=True)])
    db.log("s", "user", "steer", "p", metadata={"turn_id": "u", "steered_into_turn_id": "t"})
    db.log("s", "assistant", "", "p", metadata={"turn_id": "t", "tool_calls": [{}]})
    db.log("s", "tool", "result", "p", tool_name="read", metadata={"turn_id": "t", "duration_ms": 4})
    db.log("s", "assistant", "answer", "p", metadata={"turn_id": "t", "memory_references": [
        dict(id="m0:7", summary="short")]})
    assert "error" in rpc("turn", "missing")
    report = rpc("turn", person_id="q")["result"]["report"]
    assert [m["text"] for m in report["messages"]] == ["pst", "steer", "result", "answer"]
    assert report["messages"][2]["duration_ms"] == 4
    assert [m["id"] for m in report["models"]] == ["pst"]
    assert [m["query"] for m in report["vectors"]] == ["pst"]
    assert [(r["id"], r["shown"]) for r in report["memories"]] == [("m0:7", True), ("m1:7", False)]
    assert report["memories"][1]["reason"] == "unverified"
    assert "error" in rpc("trace", trace_id="qst")
    assert "error" in rpc("trace", trace_id="psu")


def test_mark_is_private_and_survives_rotation(scene):
    db, models, vectors, rpc = scene
    scope = dict(session_id="s", person_id="p", turn_id="t")
    db.log("s", "user", "original", "p", metadata={"turn_id": "t"})
    uid = models.begin(dict(scope, model="sample", request={"temperature": 0.32, "messages": []}))
    models.complete(uid, latency_ms=50)
    with vector_trace.vector_trace_context(**scope), capture_recall(True):
        observe([dict(id=1, content="candidate")], "short", short=True)
        publish_recall(None, ready_ms=17)
    first = rpc("mark.save", note="private", report={"messages": []})["result"]["mark"]
    key = first["id"]
    assert not vectors.list_records()["items"]
    assert not vectors.list_records(session_id="s", source="memory.window")["items"]
    assert not rpc("mark.list", "q")["result"]["marks"]
    assert "error" in rpc("turn", "q", mark_id=key)
    assert "error" in rpc("trace", "q", trace_id=uid, mark_id=key)
    assert "error" in rpc("mark.save", "q", mark_id=key, note="overwrite")
    assert "error" in rpc("turn", turn_id="bad", mark_id=key)
    assert rpc("mark.delete", "q", mark_id=key)["result"]["removed"] == 0
    models.clear()
    vectors.clear()
    db.log("s", "assistant", "later", "p", metadata={"turn_id": "t"})
    assert rpc("mark.save", mark_id=key, note="updated")["result"]["mark"]["note"] == "updated"
    saved = rpc("turn", mark_id=key)["result"]["report"]
    assert saved["prep"]["ready_ms"] == 17
    assert saved["memories"][0]["id"] == "m0:1"
    assert [m["text"] for m in saved["messages"]] == ["original"]
    trace = rpc("trace", trace_id=uid, mark_id=key)["result"]["trace"]
    assert trace["request"]["temperature"] == 0.32
    assert "error" in rpc("trace", trace_id=uid)
    assert rpc("mark.delete", mark_id=key)["result"]["removed"] == 1
    assert not rpc("mark.list")["result"]["marks"]
    assert "error" in rpc("turn", mark_id=key)
    assert [m["text"] for m in rpc("turn")["result"]["report"]["messages"]] == ["original", "later"]


def test_trace_matches_real_rendering_and_does_not_change_it(scene):
    _, _, vectors, rpc = scene
    scope = dict(session_id="s", person_id="p", turn_id="t")
    rows = [dict(id=i, content="memory " + str(i), tags=["x"], score=0.3) for i in range(1, 4)]
    short = [dict(id=1, content="long content " * 1000, memory_layer="short_term")]
    si = SimpleNamespace(memory=SimpleNamespace(
        recalled_memories=rows[:2], short_term_memories=short, important_memories=[], recall_clues=[]))
    base = _render_memory_view(si, budget=500)
    shown = []
    with vector_trace.vector_trace_context(**scope), capture_recall(True):
        observe(rows, "semantic")
        observe(short, "short", short=True)
        assert _deduplicate_memories(rows) == rows[:2]
        assert _render_memory_view(si, budget=500, shown=shown) == base
        observe(shown, shown=True)
        publish_recall(si, ready_ms=8)
    assert vectors.list_records()["total"] == 0
    report = rpc("turn")["result"]["report"]
    lookup = {r["id"]: r for r in report["memories"]}
    assert lookup["m1:1"]["shown"]
    assert lookup["m1:3"]["reason"] == "tagLimit"
    assert lookup["m0:1"]["reason"] == "budget"
    assert not report["vectors"]
