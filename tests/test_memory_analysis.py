"""Desktop observations only; real SQLite, no inference or live services."""
from types import SimpleNamespace

from xiaomei_brain.consciousness.dream import diagnostics as diag
from xiaomei_brain.gateway.server_methods import MethodRouter
from xiaomei_brain.llm.trace_store import ModelTraceStore

from tests.test_memory_evolution import BELIEF, case, reviewed_turn


def _router(case, tmp_path):
    db, _, _ = case
    store = ModelTraceStore(tmp_path / "traces")
    cycle = SimpleNamespace(id="sleep", source_type="living_state", source_id="dreaming", steps=[],
                            started_at=11, completed_at=12, status=SimpleNamespace(value="completed"))
    activity = SimpleNamespace(store=SimpleNamespace(get=lambda key: cycle, list=lambda **kw: [cycle]))
    living = SimpleNamespace(agent=SimpleNamespace(conversation_db=db), model_trace_store=store,
                             _activity_service=activity)
    router = MethodRouter(living=living)
    for person in ("alice", "bob"):
        router._auth_sessions.add(person)
        router._identity_contexts[person] = SimpleNamespace(person_id=person)

    def rpc(view, ref="", person="alice", **options):
        return router.dispatch(person, "1", "analysis.memory", dict(view=view, ref=ref, **options))
    return store, rpc


def test_personal_object_history_and_versions(case, tmp_path):
    _, rpc = _router(case, tmp_path)
    old = dict(BELIEF, subject="入库单", aspect="签收量", content="入库单签收138米。")
    reviewed_turn(case, "1", old["content"], [old])
    new = dict(old, id="b1", quote="是136米", content="入库单签收136米。")
    reviewed_turn(case, "2", "入库单不是138米，是136米。", [new],
                  changes=[dict(old="m0:1", new="b1", relation="corrects")])
    obj, = rpc("objects", query="入库")["result"]["objects"]
    timeline = rpc("object", obj["id"])["result"]["rows"]
    assert [r["section"] for r in timeline] == ["current", "history"]
    detail = rpc("item", "m0:2")["result"]
    assert detail["links"][0]["content"] == old["content"]
    assert detail["links"][0]["outgoing"]
    assert "是136米" in detail["sources"][0]["text"]
    assert rpc("item", "m0:1")["result"]["sources"][0]["text"] == old["content"]
    assert rpc("timeline", person="bob", person_id="alice")["result"]["rows"] == []
    assert "error" in rpc("item", "m0:2", "bob")
    assert "error" in rpc("object", obj["id"], "bob")
    assert "error" in rpc("source", "msg:1", "bob")
    assert "error" in rpc("objects", person="anonymous")


def test_dream_phases_never_publish_private_logs(case, tmp_path):
    store, rpc = _router(case, tmp_path)
    reviewed_turn(case, "1", BELIEF["content"], [BELIEF])
    assert "calls" not in rpc("dreams")["result"]["cycles"][0]
    with diag.observe_sleep("sleep", store), diag.trace_dream():
        with diag.measure("dream0"):
            diag.record_usage(SimpleNamespace(total_tokens=63))
            diag.committed("alice", "m0:1")
        with diag.measure("dream2"):
            diag.record_usage(SimpleNamespace(total_tokens=42))
            diag.focus("alice", "s:1")
            diag.lookup("history_search", ["msg:1", "msg:987"])
            diag.failure("dream2", ValueError("SECRET"))
    cycle, = rpc("dream", "sleep")["result"]["cycles"]
    assert cycle["tokens"] == 105 and cycle["calls"] == 2 and cycle["partial"]
    assert rpc("item", "m0:1")["result"]["observed"] == [dict(id="sleep", phase="dream0", started=11)]
    first, last = cycle["phases"]
    assert first["tokens"] == 63 and first["rows"][0]["content"] == BELIEF["content"]
    assert last["lookups"][0]["refs"] == ["msg:1"]
    assert last["errors"][0]["type"] == "ValueError" and "SECRET" not in str(cycle)
    other = rpc("dream", "sleep", "bob")["result"]["cycles"][0]
    assert not other["phases"][0]["rows"]
    assert "lookups" not in other["phases"][1] and "object" not in other["phases"][1]
    assert rpc("source", "msg:1")["result"]["sources"][0]["text"] == BELIEF["content"]


def test_follow_original_number_after_promotion(case, tmp_path):
    from tests.test_memory_evolution import turn
    db, service, _ = case
    _, rpc = _router(case, tmp_path)
    turn(db, "1", BELIEF["content"])
    service.form_actions([dict(BELIEF, importance=0.9)], source="turn_batch_review",
                         user_id="alice", session_id="a", turn_id="1")
    assert service.consolidate_for_dream()["created"] == 1
    for ref in ("m0:1", "m1:1"):
        detail = rpc("item", ref)["result"]
        assert detail["item"]["ref"] == "m1:1"
        assert detail["promotions"][0]["original"] == "m0:1"
        assert detail["sources"][0]["text"] == BELIEF["content"]
        assert "error" in rpc("item", ref, "bob")
    assert len(rpc("timeline")["result"]["rows"]) == 1


def test_synthesis_is_only_visible_with_both_originals(case, tmp_path):
    from xiaomei_brain.memory import synthesis
    from xiaomei_brain.memory.evolution import Meaning
    from tests.test_memory_evolution import ALICE, turn
    db, _, _ = case
    _, rpc = _router(case, tmp_path)
    reviewed_turn(case, "1", BELIEF["content"], [BELIEF])
    turn(db, "2", "请明天复核。")
    conn = db._get_conn()
    with conn:
        synthesis.stage(conn, ALICE, Meaning("belief", "inferred", BELIEF["subject"], "概况",
                                             "current", "s:1", belief_level="synthesis"),
                        "需要再核验", evidence_refs=[("message", "1"), ("message", "2"), ("message", "3")])
    result = rpc("item", "m0:2")["result"]
    assert result["item"]["section"] == "synthesis"
    assert [entry["ref"] for entry in result["sources"]] == ["msg:1", "msg:2", "msg:3"]
    assert result["sources"][1]["source"] == "agent"
    assert result["sources"][1]["text"] == "我记录了这次确认。"
    with conn:
        conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='a'")
    assert "error" in rpc("item", "m0:2")
    assert [r["ref"] for r in rpc("timeline")["result"]["rows"]] == ["m0:1"]

def test_symmetric_conflict_and_resolution(case, tmp_path):
    _, rpc = _router(case, tmp_path)
    first = dict(BELIEF, subject="展览甲", aspect="场馆", content="展览甲场馆为北馆。")
    reviewed_turn(case, "1", first["content"], [first])
    reviewed_turn(case, "2", "有人说展览甲在南馆，等核实。", [
        dict(first, content="展览甲另有南馆的说法。", conflicts=["m0:1"], state="pending")])
    rows = rpc("object", "s:1")["result"]["rows"]
    assert len(rows) == 2 and all(r["section"] == "pending" and r["disputed"] for r in rows)
    reviewed_turn(case, "3", "展览甲最终安排在东馆。", [
        dict(first, content="展览甲最终安排在东馆。", supersedes=["m0:1", "m0:2"])])
    assert [r["section"] for r in rpc("object", "s:1")["result"]["rows"]] == ["current", "history", "history"]


def test_engine_and_gateway_observe_only_committed_dream2(case, tmp_path):
    import json
    import sqlite3
    import time
    from contextlib import closing
    from unittest.mock import Mock
    from xiaomei_brain.consciousness.dream import Dream0Report, Dream1Report, DreamEngine
    from xiaomei_brain.llm.types import NormalizedResponse
    from tests.test_dream2 import answer, call, candidate, choose
    from tests.test_memory_evolution import turn
    db, service, extractor = case
    store, rpc = _router(case, tmp_path)
    reviewed_turn(case, "1", "设备的原记录", [dict(BELIEF, subject="设备", content="设备的原记录")])
    turn(db, "2", "设备的更正")
    llm = Mock()
    llm.chat.side_effect = [choose(), NormalizedResponse("", [call("history_search", query="设备")]),
                            answer(candidate("msg:1", "msg:3"))]
    engine = DreamEngine(None, None, service.long_term, extractor, llm)
    engine.dream0.run = Mock(return_value=Dream0Report(time.time()))
    engine.dream1.run = Mock(return_value=Dream1Report(summary="私人梦境全文"))
    with diag.observe_sleep("sleep", store):
        report = engine.run()
    assert report.stages[-1].metrics["written"] == 1
    cycle = rpc("dream", "sleep")["result"]["cycles"][0]
    phase = cycle["phases"][2]
    assert phase["object"]["name"] == "设备"
    assert phase["lookups"] == [{"tool": "history_search", "refs": ["msg:1", "msg:3"]}]
    item, = phase["rows"]
    assert item["section"] == "synthesis"
    assert rpc("item", item["ref"])["result"]["observed"][0]["phase"] == "dream2"
    with closing(sqlite3.connect(tmp_path / "dream-analysis.sqlite3")) as traces:
        raw = traces.execute("SELECT phases FROM cycles").fetchone()[0]
        assert "设备" not in json.dumps(json.loads(raw), ensure_ascii=False)
        assert "私人梦境" not in json.dumps(json.loads(raw), ensure_ascii=False)
