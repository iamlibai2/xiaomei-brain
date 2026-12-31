"""Dream2 exercises the real four tools and ReAct, without inference or a live Agent."""
import hashlib
import json
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.base.shared_embedder import SharedEmbedder
from xiaomei_brain.consciousness.dream.diagnostics import record_usage, trace_dream
from xiaomei_brain.llm.usage import current_usage_context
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
        answer(candidate("msg:1", "msg:2", "source:1"),
               dict(candidate("msg:1", "msg:3"), aspect="交互", content="我提出过猜想"),
               candidate("msg:1", "msg:4"), candidate("msg:1", "msg:2", sid="s:2")),
    ]
    digest = hashlib.sha256(snapshot.read_bytes()).digest()
    report = Dream2(llm).run(snapshot, person_id="alice", session_id="new")
    assert hashlib.sha256(snapshot.read_bytes()).digest() == digest
    assert [item["aspect"] for item in report.candidates] == ["沿革", "交互"]
    assert len(report.rejected) == 2
    assert report.rejected[0]["candidate"]["supports"] == ["msg:1", "msg:4"]
    assert report.subject_id == "s:1" and report.calls == 4
    assert llm.chat.call_args_list[0].kwargs["tools"] is None
    final = llm.chat.call_args.kwargs
    assert {t["function"]["name"] for t in final["tools"]} == {
        "history_search", "history_read", "memory_evidence", "memory_search",
    }
    received = str(final["messages"])
    assert "sample" in received and "设备的更正" in received
    assert "不公开" not in received and "群内" not in received
    assert report.exploration[0]["sources"] == ["msg:1", "msg:2", "msg:3"]
    assert report.exploration[1]["sources"] == ["source:1"]


def test_cannot_borrow_session_or_cite_unread_sources(snapshot):
    llm = Mock()
    with pytest.raises(ValueError, match="identity"):
        Dream2(llm).run(snapshot, person_id="bob", session_id="new")
    llm.chat.assert_not_called()
    llm.chat.side_effect = [choose(), answer(candidate("msg:1", "msg:2"))]
    report = Dream2(llm).run(snapshot, person_id="alice", session_id="new")
    assert not report.candidates and report.rejected


def test_cli_explains_unread_missing_and_repeated_sources(snapshot, caplog):
    llm = Mock()
    llm.chat.side_effect = [
        choose(), NormalizedResponse("", [call("history_read", ref="msg:3")]),
        answer(candidate("msg:3", "msg:1"), candidate("msg:3", "msg:999"), candidate("msg:3", "msg:3")),
    ]
    lines = []
    with trace_dream(lines.append):
        report = Dream2(llm).run(snapshot, person_id="alice", session_id="new")
    assert not report.candidates and len(report.rejected) == 3
    lines = [line for line in lines if "未采纳综合认知" in line]
    assert len(lines) == 3
    assert "msg:1" in lines[0] and "msg:999" in lines[1] and "两份不同" in lines[2]
    assert all("沿革" in line for line in lines)
    assert "沿革" not in caplog.text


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
        db.log("new", "user", "请重看设备", "alice")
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
    messages = llm.chat.call_args.kwargs["messages"]
    assert messages[-2]["role"] == "tool"
    assert messages[-1]["role"] == "user"
    assert "工具已关闭" in messages[-1]["content"] and "syntheses" in messages[-1]["content"]
    assert report.exploration[0]["sources"] == ["msg:5"]
    assert "设备的原记录" not in str(llm.chat.call_args)


@pytest.mark.parametrize("steps", [1, 10])
def test_budget_finish_once_with_evidence_and_no_extra_call(snapshot, steps):
    llm = Mock()
    llm.chat.side_effect = [
        choose(tokens=20),
        NormalizedResponse("", [call("history_search", query="设备")], usage={"total_tokens": 80}),
        answer(candidate("msg:1", "msg:2")),
    ]
    report = Dream2(llm, max_steps=steps, token_budget=100).run(
        snapshot, person_id="alice", session_id="new")
    request = llm.chat.call_args.kwargs
    assert llm.chat.call_count == 3 and request["tools"] is None
    assert request["messages"][-1]["role"] == "user"
    assert str(request["messages"]).count("工具已关闭") == 1
    assert report.candidates[0]["supports"] == ["msg:1", "msg:2"]


def test_source_metadata_and_failed_reads_are_not_evidence():
    reply = dict(ref="msg:3", source="agent", text="这是我的回答")
    assert _citations("memory_evidence", json.dumps({"memories": [{"sources": [reply]}]})) == {"msg:3"}
    for extra in (dict(seen=True), dict(purpose="仅作线索"), dict(text=" ")):
        assert not _citations("history_read", json.dumps(dict(reply, **extra)))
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
        choose(None),
        choose("s:2"),
        NormalizedResponse("", [call("history_search", query="设备")]),
        answer(),
        choose(),
        NormalizedResponse("", [call("history_search", query="设备")]),
        NormalizedResponse("", [call("history_read", ref="source:1")]),
        answer(candidate("msg:1", "msg:2", "source:1")),
    ]
    with closing(ConversationDB(snapshot)) as db, closing(ShortTermMemoryStore(str(snapshot))) as short:
        formation = SimpleNamespace(conversation_db=db, short_term=short)
        engine = DreamEngine(None, None, None, SimpleNamespace(formation_service=formation), llm)
        engine.dream0.run = Mock(return_value=Dream0Report(time.time()))
        engine.dream1.run = Mock(return_value=Dream1Report(summary="旧梦"))
        group = engine.run().stages[-1]  # The latest message is in the group.
        assert group.status == "completed" and group.metrics["written"] == group.metrics["tools"] == 0
        overview = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
        assert [s["id"] for s in overview["近期对象"]] == ["s:3"]
        assert engine.run().stages[-1].status == "completed"  # Bob, a separate scope
        seen = str(llm.chat.call_args.kwargs["messages"])
        assert "设备不公开" in seen and "设备的原记录" not in seen and "设备群内讨论" not in seen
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
        assert engine.run().stages[-1].status == "skipped"
        assert llm.chat.call_count == 8


def _only_alice(db):
    with db._get_conn() as conn:
        conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id IN ('other','shared')")


def test_agent_replies_alone_can_support_a_scoped_inference(snapshot):
    from xiaomei_brain.memory import history, synthesis
    from xiaomei_brain.memory.history_read import read_source

    with closing(ConversationDB(snapshot)) as db:
        _only_alice(db)
        earlier = db.log("old", "assistant", "<think>隐藏内容</think>设备待核对", "alice")
        db.log("old", "assistant", "设备内部调用", "alice", metadata={"tool_calls": [{"id": "t"}]})
        db.log("old", "assistant", "<memory>设备内部记忆</memory>", "alice")
        refs = ["msg:3", f"msg:{earlier}"]
        llm = Mock()
        llm.chat.side_effect = [
            choose(), NormalizedResponse("", [call("history_search", query="设备", source="agent")]),
            answer(dict(candidate(*refs), content="我对设备的解释有过保留")),
        ]
        result = Dream2(llm).review(db, time.time())
        assert result["written"] == 1 and result["sources"] == 2
        conn = db._get_conn()
        owner = MemoryScope.from_key("alice")
        params = history.access(conn, "alice", "new", "")
        row, = conn.execute("SELECT basis,status,belief_level FROM memories0 WHERE formation_source='dream2'")
        assert tuple(row) == ("inferred", "staged", "synthesis")
        assert synthesis.prior_understanding(conn, owner, 1, params)["m0:1"]["original_refs"] == refs
        ctx = SimpleNamespace(person_id="alice", session_id="new", turn_id="now")
        originals = [read_source(SimpleNamespace(conversation_db=db), ctx, ref) for ref in refs]
        assert [(m["source"], m["text"]) for m in originals] == [
            ("agent", "设备猜想"), ("agent", "设备待核对")]
        with conn:
            conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='old'")
        assert not synthesis.prior_understanding(conn, owner, 1, params)


def test_dream2_recent_speaker_beats_old_subjects_and_can_decline(snapshot):
    llm = Mock()
    llm.chat.return_value = choose(None)
    with closing(ConversationDB(snapshot)) as db:
        with db._get_conn() as conn:
            conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='shared'")
        # Earlier conversations are fully processed but Alice still has subjects.
        for session, last in (("old", 1), ("new", 2)):
            db.advance_memory_review_checkpoint("alice", session, last_message_id=last,
                                                reviewed_turn_count=1, review_type="dream2")
        db.log("other", "user", "本次改了交接时间", "bob")
        dream = Dream2(llm)
        first = dream.review(db, time.time())
        assert first["calls"] == 1 and first["tools"] == first["written"] == 0
        selection = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
        assert [o["id"] for o in selection["近期对象"]] == ["s:2"]
        assert "本次改了交接时间" in str(selection) and "设备的原记录" not in str(selection)
        assert dream.review(db, time.time())["calls"] == 1
        assert "其他设备" not in str(llm.chat.call_args)
        assert dream.review(db, time.time()) is None
        assert llm.chat.call_count == 2


def _facts(snapshot, *pairs):
    from xiaomei_brain.memory.evolution import Meaning
    from xiaomei_brain.memory.short_term import ShortTermMemoryCandidate
    with closing(ShortTermMemoryStore(str(snapshot))) as short:
        return [short.remember(ShortTermMemoryCandidate(
            content=content, scope_type="person", scope_id="alice", session_id="new",
            meaning=Meaning("belief", "stated", subject, "用途", "current"),
            evidence_refs=(("message", str(mid)),),
        )) for subject, content, mid in pairs]


def test_each_object_gets_its_own_turn_even_when_sessions_have_advanced(snapshot):
    llm = Mock()
    dream = Dream2(llm)
    with closing(ConversationDB(snapshot)) as db:
        _only_alice(db)
        _facts(snapshot, ("设备", "设备原有记录", 1), ("场馆", "场馆移交", 2), ("实验室", "实验室开放", 2))
        llm.chat.side_effect = [choose(), answer(), choose("s:5"), answer(), choose("s:4"), answer()]
        for remaining in ({"s:1", "s:4", "s:5"}, {"s:4", "s:5"}, {"s:4"}):
            result = dream.review(db, time.time())
            assert result["calls"] == 2
            overview = json.loads(llm.chat.call_args_list[-2].kwargs["messages"][1]["content"])
            assert {o["id"] for o in overview["近期对象"]} == remaining
        assert dream.review(db, time.time()) is None
        # A later review binds an old turn. Neither source session has new messages.
        mid, = _facts(snapshot, ("场馆", "后来才关联的原记录", 1))
        llm.chat.side_effect = [choose("s:4"), answer()]
        dream.review(db, time.time())
        fresh = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
        assert list(fresh["上次审视后新增或有变化的认知线索"]) == [f"m0:{mid}"]
        assert "场馆移交" not in str(fresh) and "设备的原记录" in str(fresh)
        assert dream.review(db, time.time()) is None


def test_subject_limit_keeps_recent_changes_questions_and_old_work(snapshot):
    llm = Mock()
    llm.chat.return_value = choose(None)
    with closing(ConversationDB(snapshot)) as db:
        _only_alice(db)
        owner = MemoryScope.from_key("alice")
        with db._get_conn() as conn:
            ids = [subjects.identify(conn, owner, f"对象{i}", create=True) for i in range(90)]
        _link(snapshot, "设备", "对象15")
        with db._get_conn() as conn:
            # Reproduce a single bulk write with equal timestamps, not a
            # timing-dependent race between rapid SQLite inserts.
            stamp = time.time()
            conn.execute("UPDATE subjects SET created_at=? WHERE scope_id='alice'", (stamp,))
            conn.execute("INSERT INTO dream2_revisits VALUES (?,1,'需重新审视',?)",
                         (ids[15], stamp - 1))
        dream = Dream2(llm)
        dream.review(db, time.time())
        selection = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
        first = [o["id"] for o in selection["近期对象"]]
        assert len(first) == 64 and first[0] == f"s:{ids[-1]}"
        assert "s:1" in first and f"s:{ids[15]}" in first
        assert "需重新审视" in str(selection["上次留下的疑问（不是事实）"])
        dream.review(db, time.time())
        selection = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
        rest = {o["id"] for o in selection["近期对象"]}
        assert rest.isdisjoint(first) and len(rest) == 27
        assert dream.review(db, time.time()) is None


def _first_view(db, llm):
    _only_alice(db)
    initial = candidate("msg:1", "msg:2")
    llm.chat.side_effect = [
        choose(), NormalizedResponse("", [call("history_search", query="设备")]),
        answer(initial, dict(initial, aspect="其他方面", content="暂时尚有疑点", state="pending")),
    ]
    assert Dream2(llm).review(db, time.time())["written"] == 2


def test_independent_observation_then_revision_preserves_other_views_and_sources(snapshot):
    from xiaomei_brain.memory import history, synthesis
    llm = Mock()
    dream = Dream2(llm)
    with closing(ConversationDB(snapshot)) as db:
        _first_view(db, llm)
        mid = db.log("new", "user", "设备的原记录其实是另一台", "alice")
        _facts(snapshot, ("设备", "原记录并非本机", mid))
        update = dict(candidate("msg:2", f"msg:{mid}"), aspect="记录边界", content="应分开理解两台设备的沿革",
                      replaces="m0:1", reason="原记录指向不同对象")
        llm.chat.side_effect = [
            choose(), NormalizedResponse("新材料提示需要检查设备身份"),
            NormalizedResponse("", [call("history_search", query="设备")]), answer(update),
        ]
        details = []
        with trace_dream(details.append):
            assert dream.review(db, time.time())["written"] == 1
        assert "修正综合认知" in details[-1] and "旧记录有更正" in details[-1]
        assert update["content"] in details[-1]
        selection, initial, comparison, _ = llm.chat.call_args_list[-4:]
        overview = json.loads(selection.kwargs["messages"][1]["content"])
        recent = overview["最近深入整理过的对象"]
        assert [o["id"] for o in recent] == ["s:1"] and recent[0]["时间"]
        assert "其他方面" in str(overview) and "待核实" in str(overview)
        assert "暂时尚有疑点" not in str(overview)
        assert "旧记录有更正" not in str(selection) + str(initial)
        assert "原记录并非本机" in str(initial) and initial.kwargs["tools"] is None
        assert "旧记录有更正" in str(comparison) and "新材料提示" in str(comparison)
        conn = db._get_conn()
        old = conn.execute("SELECT * FROM memories0 WHERE id=1").fetchone()
        assert old["valid_until"] and old["state"] == "superseded" and old["status"] == "staged"
        assert old["content"] == "旧记录有更正"
        assert {r[0] for r in conn.execute(
            "SELECT evidence_id FROM memory_evidence_links WHERE memory_id=1")} == {"1", "2"}
        relation, = conn.execute("SELECT * FROM memory_links WHERE relation='supersedes'")
        assert relation["target_uid"] == old["memory_uid"] and relation["reason"] == update["reason"]
        views = synthesis.prior_understanding(conn, MemoryScope.from_key("alice"), 1,
                                              history.access(conn, "alice", "new", ""))
        assert set(views) == {"m0:2", "m0:4"}
        assert views["m0:2"]["state"] == "pending" and views["m0:4"]["content"] == update["content"]
        assert views["m0:4"]["original_refs"] == ["msg:2", f"msg:{mid}"]
        assert dream.review(db, time.time()) is None


def test_large_increment_resumes_across_sleep_even_with_same_timestamp(snapshot):
    llm = Mock()
    llm.chat.side_effect = [choose(), answer()] * 3
    dream = Dream2(llm)
    with closing(ConversationDB(snapshot)) as db:
        _only_alice(db)
        dream.review(db, time.time())
        ids = _facts(snapshot, *(("设备", f"改动{i}", 2) for i in range(50)))
        stamp = time.time()
        with db._get_conn() as conn:
            conn.execute("UPDATE memory_evidence_links SET created_at=?", (stamp,))
        batches = []
        for _ in range(2):
            dream.review(db, time.time())
            data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
            batches.append(set(data["上次审视后新增或有变化的认知线索"]))
        assert list(map(len, batches)) == [48, 2]
        assert batches[0] | batches[1] == {f"m0:{i}" for i in ids}
        assert dream.review(db, time.time()) is None


def test_old_citations_and_unknown_versions_cannot_authorize_a_revision(snapshot):
    llm = Mock()
    dream = Dream2(llm)
    with closing(ConversationDB(snapshot)) as db:
        _first_view(db, llm)
        db.log("new", "user", "设备有新情况", "alice")
        change = dict(candidate("msg:1", "msg:2"), content="不能仅沿用旧引用", replaces="m0:1", reason="变化")
        llm.chat.side_effect = [
            choose(), NormalizedResponse("观察"), answer(change),
            choose(), NormalizedResponse("观察"), NormalizedResponse("", [call("history_search", query="设备")]),
            answer(dict(change, replaces="m0:999")),
            choose(), NormalizedResponse("观察"), answer(),
        ]
        for _ in range(2):
            metrics = dream.review(db, time.time())
            assert metrics["rejected"] == 1 and metrics["written"] == 0
            assert db.get_memory_review_checkpoint("alice", "new", review_type="dream2")["last_message_id"] == 2
        assert dream.review(db, time.time())["written"] == 0
        assert dream.review(db, time.time()) is None
        conn = db._get_conn()
        assert conn.execute("SELECT COUNT(*) FROM memories0 WHERE valid_until IS NULL").fetchone()[0] == 2
        assert not conn.execute("SELECT * FROM memory_links WHERE relation='supersedes'").fetchone()


def _link(snapshot, source, target, message=1):
    from xiaomei_brain.memory.evolution import Meaning
    from xiaomei_brain.memory.short_term import ShortTermMemoryCandidate
    with closing(ShortTermMemoryStore(str(snapshot))) as short:
        return short.remember(ShortTermMemoryCandidate(
            content=f"{source}属于{target}", scope_type="person", scope_id="alice", session_id="old",
            meaning=Meaning("belief", "stated", source, "归属", "current", related_subject=target),
            evidence_refs=(("message", str(message)),),
        ))


def _ask(*targets):
    return NormalizedResponse(json.dumps({
        "syntheses": [],
        "revisit": [{"subject_id": target, "reason": f"此次变化会影响{target}原有安排吗？"} for target in targets],
    }, ensure_ascii=False))


def _reviewed_graph(snapshot, db):
    _only_alice(db)
    _link(snapshot, "设备", "实验室")
    _link(snapshot, "实验室", "场馆")
    llm = Mock()
    llm.chat.side_effect = [choose("s:5"), answer(), choose("s:4"), answer(), choose(), answer()]
    dream = Dream2(llm)
    for _ in range(3):
        assert dream.review(db, time.time())["revisits"] == 0
    assert dream.review(db, time.time()) is None
    mid = db.log("new", "user", "设备需要提前更换", "alice")
    _facts(snapshot, ("设备", "设备需要提前更换", mid))


def test_revisit_follows_one_edge_per_sleep_without_new_messages_or_loops(snapshot):
    llm = Mock()
    with closing(ConversationDB(snapshot)) as db:
        _reviewed_graph(snapshot, db)
        llm.chat.side_effect = [choose(), _ask("s:4"), choose("s:4"), _ask("s:1", "s:5"),
                                choose("s:5"), _ask("s:4")]
        for sid, count in (("s:1", 1), ("s:4", 1), ("s:5", 0)):
            metrics = Dream2(llm).review(db, time.time())
            assert metrics["revisits"] == count and metrics["written"] == 0
            selection, task = llm.chat.call_args_list[-2:]
            context = json.loads(selection.kwargs["messages"][1]["content"])
            assert [o["id"] for o in context["近期对象"]] == [sid]
            if sid == "s:1":
                assert "实验室" in str(context) and "场馆" not in str(context)
            else:
                assert f"此次变化会影响{sid}" in str(context) and f"此次变化会影响{sid}" in str(task)
        assert Dream2(llm).review(db, time.time()) is None
        conn = db._get_conn()
        assert not conn.execute("SELECT * FROM dream2_revisits").fetchall()
        assert not conn.execute("SELECT * FROM memories0 WHERE formation_source='dream2'").fetchall()


def test_revisit_only_authorized_direct_edges_and_keeps_work_after_failure(snapshot):
    llm = Mock()
    with closing(ConversationDB(snapshot)) as db:
        _reviewed_graph(snapshot, db)
        llm.chat.side_effect = [choose(), _ask("s:1", "s:2", "s:3", "s:5", "s:4", "s:4"),
                                choose("s:4"), RuntimeError("interrupted")]
        metrics = Dream2(llm).review(db, time.time())
        assert metrics["revisits"] == 1 and metrics["ignored_revisits"] == 5
        with pytest.raises(RuntimeError, match="interrupted"):
            Dream2(llm).review(db, time.time())
        conn = db._get_conn()
        waiting, = conn.execute("SELECT * FROM dream2_revisits")
        assert (waiting["subject_id"], waiting["source_id"]) == (4, 1)
        with conn:
            conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='old'")
        llm.chat.side_effect = [choose(None)]
        Dream2(llm).review(db, time.time())
        assert "此次变化会影响" not in str(llm.chat.call_args)
        assert not conn.execute("SELECT * FROM dream2_revisits").fetchall()
        assert Dream2(llm).review(db, time.time()) is None


def test_revisit_new_question_after_target_review_shows_topics_not_old_verdict(snapshot):
    llm = Mock()
    with closing(ConversationDB(snapshot)) as db:
        _only_alice(db)
        _link(snapshot, "设备", "实验室")
        prior = dict(candidate("msg:1", "msg:2", sid="s:4"), aspect="运行安排", content="原先判断可照常运行")
        llm.chat.side_effect = [
            choose("s:4"), NormalizedResponse("", [call("history_search", query="设备")]), answer(prior),
            choose(), _ask("s:4"), choose("s:4"), NormalizedResponse("先核实安排"), answer(),
        ]
        dream = Dream2(llm)
        assert dream.review(db, time.time())["written"] == 1
        assert dream.review(db, time.time())["revisits"] == 1
        task = str(llm.chat.call_args)
        assert "运行安排" in task and "原先判断可照常运行" not in task
        assert dream.review(db, time.time())["written"] == 0
        initial, compare = llm.chat.call_args_list[-2:]
        assert "此次变化会影响s:4" in str(initial) and "原先判断可照常运行" not in str(initial)
        assert "原先判断可照常运行" in str(compare)
        assert dream.review(db, time.time()) is None


def test_invalid_finish_keeps_usage_and_tool_counts_without_advancing(snapshot, caplog):
    categories = []

    def phase(report):
        categories.append(current_usage_context().category)
        return report

    responses = iter([
        choose(tokens=15),
        NormalizedResponse("", [call("history_search", query="设备")], usage={"total_tokens": 90}),
        NormalizedResponse("<｜｜DSML｜｜ calls>private response", usage={"total_tokens": 35}),
    ])

    def respond(**kwargs):
        categories.append(current_usage_context().category)
        response = next(responses)
        record_usage(SimpleNamespace(**response.usage))
        return response

    llm = Mock()
    llm.chat.side_effect = respond
    with closing(ConversationDB(snapshot)) as db:
        db.log("new", "user", "请重看设备", "alice")
        extractor = SimpleNamespace(formation_service=SimpleNamespace(conversation_db=db))
        engine = DreamEngine(None, None, None, extractor, llm)
        engine.dream2.token_budget = 100
        engine.dream0.run = lambda cutoff: phase(Dream0Report(cutoff))
        engine.dream1.run = lambda first: phase(Dream1Report(summary="旧梦"))
        report = engine.run()
        assert categories == ["dream0", "dream1", "dream2", "dream2", "dream2"]
        assert current_usage_context().category == "other"
        stage = report.stages[-1]
        assert stage.status == "failed" and stage.error == "MemoryReviewProtocolError"
        assert "综合认知失败" in stage.summary and "部分完成" in report.outcome()
        assert (report.calls, report.tokens) == (3, 140)
        assert stage.metrics["budget_reached"] == 1 and stage.metrics["history_search"] == 1
        assert stage.metrics["written"] == 0 and stage.metrics["tokens"] == 140
        assert "private response" not in caplog.text + str(report.to_dict())
        assert not db.get_memory_review_checkpoint("alice", "new", review_type="dream2")["last_message_id"]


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
