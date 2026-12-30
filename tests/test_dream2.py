"""Dream2 exercises the real four tools and ReAct, without inference or a live Agent."""
import hashlib
import json
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.base.shared_embedder import SharedEmbedder
from xiaomei_brain.consciousness.dream.dream2 import Dream2, _citations
from xiaomei_brain.consciousness.dream import Dream0Report, Dream1Report, DreamEngine
from xiaomei_brain.llm.types import NormalizedResponse, ToolCall
from xiaomei_brain.memory import sources, subjects
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.scope import MemoryScope
from xiaomei_brain.memory.short_term import ShortTermMemoryStore
from xiaomei_brain.people.store import PeopleStore


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(SharedEmbedder, "get_or_create", Mock(return_value=SimpleNamespace(_remote=None)))
    path = tmp_path / "brain.db"
    with closing(PeopleStore(path)) as people, closing(ConversationDB(path)) as db, \
            closing(ShortTermMemoryStore(str(path))) as short:
        for sid, who in (("old", "alice"), ("new", "alice"), ("other", "bob")):
            people.ensure_session(sid, "person", who)
        people.ensure_session("shared", "conversation", "room")
        digest = sources.preserve(tmp_path, b"sample")
        doc = dict(name="ref.txt", mime_type="text/plain", size=6, id="f", _original_digest=digest)
        db.log("old", "user", "设备的原记录", "alice", metadata={"attachments": [doc]})
        db.log("new", "user", "设备的更正", "alice")
        db.log("new", "assistant", "设备猜想", "alice")
        db.log("other", "user", "设备不公开", "bob")
        db.log("shared", "user", "设备群内讨论", "alice")
        conn = short._get_conn()
        subjects.identify(conn, MemoryScope.from_key("alice"), "设备", create=True)
        subjects.identify(conn, MemoryScope.from_key("bob"), "其他设备", create=True)
        subjects.identify(conn, MemoryScope.from_key("conversation:room"), "群内设备", create=True)
        conn.commit()
    return path


def call(name, **args):
    return ToolCall(name, name, json.dumps(args, ensure_ascii=False))


def candidate(*refs, sid="s:1"):
    return dict(subject_id=sid, aspect="沿革", content="旧记录有更正", state="current", supports=refs)


def answer(*items):
    return NormalizedResponse(json.dumps(dict(syntheses=items)))


def choose(sid="s:1", tokens=0):
    return NormalizedResponse(json.dumps({"subject_id": sid}), usage={"total_tokens": tokens})


def test_read_only_react_and_citations(snapshot):
    llm = Mock()
    llm.chat.side_effect = [
        choose(),
        NormalizedResponse("", [call("history_search", query="设备", source="both")]),
        NormalizedResponse("", [call("history_read", ref="source:1")]),
        answer(candidate("msg:1", "msg:2", "source:1"), candidate("msg:1", "msg:3"),
               candidate("msg:1", "msg:4"), candidate("msg:1", "msg:2", sid="s:2")),
    ]
    digest = hashlib.sha256(snapshot.read_bytes()).digest()
    report = Dream2(llm).run(snapshot, person_id="alice", session_id="new")
    assert hashlib.sha256(snapshot.read_bytes()).digest() == digest
    assert len(report.candidates) == 1 and len(report.rejected) == 3
    assert report.subject_id == "s:1" and report.calls == 4
    assert llm.chat.call_args_list[0].kwargs["tools"] is None
    final = llm.chat.call_args.kwargs
    assert {t["function"]["name"] for t in final["tools"]} == {
        "history_search", "history_read", "memory_evidence", "memory_search",
    }
    received = str(final["messages"])
    assert "sample" in received and "设备的更正" in received
    assert "不公开" not in received and "群内" not in received
    assert report.exploration[0]["sources"] == ["msg:1", "msg:2"]
    assert report.exploration[1]["sources"] == ["source:1"]


def test_cannot_borrow_session_or_cite_unread_sources(snapshot):
    llm = Mock()
    with pytest.raises(ValueError, match="identity"):
        Dream2(llm).run(snapshot, person_id="bob", session_id="new")
    llm.chat.assert_not_called()
    llm.chat.side_effect = [choose(), answer(candidate("msg:1", "msg:2"))]
    report = Dream2(llm).run(snapshot, person_id="alice", session_id="new")
    assert not report.candidates and report.rejected


def test_model_chooses_one_object_and_can_follow_a_different_object(snapshot):
    with closing(ShortTermMemoryStore(str(snapshot))) as short:
        conn = short._get_conn()
        sid = subjects.identify(conn, MemoryScope.from_key("alice"), "实验室", create=True)
        conn.commit()
    target = f"s:{sid}"
    llm = Mock()
    llm.chat.side_effect = [
        choose(target),
        NormalizedResponse("", [call("history_search", query="设备")]),
        answer(candidate("msg:1", "msg:2", sid=target), candidate("msg:1", "msg:2")),
    ]
    report = Dream2(llm).run(snapshot, person_id="alice", session_id="new")
    selection, exploration, _ = llm.chat.call_args_list
    options = json.loads(selection.kwargs["messages"][1]["content"])["近期对象"]
    assert {s["id"] for s in options} == {"s:1", target}
    start = json.loads(exploration.kwargs["messages"][1]["content"])
    assert start["本次对象"] == {"name": "实验室", "id": target, "aliases": []}
    assert "近期对象" not in start
    assert [item["subject_id"] for item in report.candidates] == [target]
    assert report.rejected[0]["reason"] == "outside the chosen subject"


def test_invalid_focus_never_falls_back_to_another_object_or_advances(snapshot):
    llm = Mock()
    llm.chat.return_value = choose("s:2")  # Bob's object
    with closing(ConversationDB(snapshot)) as db:
        with pytest.raises(ValueError, match="unknown subject"):
            Dream2(llm).review(db, time.time())
        assert not db.get_memory_review_checkpoint("alice", "new", review_type="dream2")["last_message_id"]
    llm.chat.assert_called_once()


def test_soft_budget_and_group_isolation(snapshot):
    llm = Mock()
    llm.chat.side_effect = [
        choose("s:3", tokens=22),
        NormalizedResponse("", [call("history_search", query="设备")], usage={"total_tokens": 79}),
        answer(),
    ]
    report = Dream2(llm, token_budget=100).run(snapshot, person_id="alice", session_id="shared")
    assert report.calls == 3 and report.tokens == 101
    assert llm.chat.call_args.kwargs["tools"] is None
    assert report.exploration[0]["sources"] == ["msg:5"]
    assert "设备的原记录" not in str(llm.chat.call_args)


def test_source_metadata_and_failed_reads_are_not_evidence():
    header = dict(ref="source:1", name="doc.txt", source="attachment")
    assert not _citations("history_read", json.dumps(header))
    assert not _citations("history_search", json.dumps({"messages": [header]}))
    result = dict(ref="tool:2", source="tool_result", tool="history_read")
    for body in ({"error": "missing"}, {"source": "agent", "text": "an old reply"}):
        assert not _citations("history_read", json.dumps(dict(result, text=json.dumps(body))))
    body = dict(header, document={"content": "contents"})
    assert _citations("history_read", json.dumps(dict(result, text=json.dumps(body)))) == {"tool:2"}


def test_cycle_stages_scoped_evidence_and_skips_unchanged_input(snapshot):
    llm = Mock()
    llm.chat.side_effect = [
        choose(),
        NormalizedResponse("", [call("history_search", query="设备")]),
        NormalizedResponse("", [call("history_read", ref="source:1")]),
        answer(candidate("msg:1", "msg:2", "source:1")),
        choose("s:2"),
        NormalizedResponse("", [call("history_search", query="设备")]),
        answer(),
        choose(None),
    ]
    with closing(ConversationDB(snapshot)) as db, closing(ShortTermMemoryStore(str(snapshot))) as short:
        formation = SimpleNamespace(conversation_db=db, short_term=short)
        engine = DreamEngine(None, None, None, SimpleNamespace(formation_service=formation), llm)
        engine.dream0.run = Mock(return_value=Dream0Report(time.time()))
        engine.dream1.run = Mock(return_value=Dream1Report(summary="旧梦"))
        report = engine.run()
        stage = report.stages[-1]
        assert stage.name == "dream2" and stage.status == "completed" and stage.metrics["written"] == 1
        assert "设备" not in str(report.to_dict())
        conn = db._get_conn()
        row, = conn.execute("SELECT * FROM memories0 WHERE formation_source='dream2'")
        assert (row["scope_id"], row["status"], row["basis"], row["belief_level"]) == (
            "alice", "staged", "inferred", "synthesis")
        assert not short.recall("旧记录", person_id="alice")
        assert {tuple(r) for r in conn.execute(
            "SELECT evidence_type, evidence_id FROM memory_evidence_links WHERE memory_id=?", (row["id"],)
        )} == {("message", "1"), ("message", "2"), ("source_file", "1")}
        assert db.get_memory_review_checkpoint("alice", "new", review_type="dream2")["last_message_id"] == 2
        assert engine.run().stages[-1].status == "completed"  # Bob, a separate scope
        seen = str(llm.chat.call_args.kwargs["messages"])
        assert "设备不公开" in seen and "设备的原记录" not in seen and "设备群内讨论" not in seen
        group = engine.run().stages[-1]  # The group is separate and can decline to write.
        assert group.status == "completed" and group.metrics["written"] == group.metrics["tools"] == 0
        overview = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
        assert [s["id"] for s in overview["近期对象"]] == ["s:3"]
        assert engine.run().stages[-1].status == "skipped"
        assert llm.chat.call_count == 8


def test_cycle_failure_does_not_hide_earlier_stages_or_advance(snapshot):
    llm = Mock()
    llm.chat.side_effect = RuntimeError("private input")
    with closing(ConversationDB(snapshot)) as db:
        extractor = SimpleNamespace(formation_service=SimpleNamespace(conversation_db=db))
        engine = DreamEngine(None, None, None, extractor, llm)
        engine.dream0.run = Mock(return_value=Dream0Report(time.time(), memories_consolidated=2))
        engine.dream1.run = Mock(return_value=Dream1Report(summary="旧梦"))
        report = engine.run()
        assert report.summary == "旧梦" and report.memories_consolidated == 2
        assert report.errors == 1 and report.stages[-1].error == "RuntimeError"
        assert "private input" not in str(report.to_dict())
        assert not db.get_memory_review_checkpoint("alice", "new", review_type="dream2")["last_message_id"]
