"""Dream review with real SQLite evidence, identity and version transitions."""

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.base.sqlite_store import SQLiteStore
from xiaomei_brain.consciousness.dream.dream0 import Dream0, Dream0Report
from xiaomei_brain.consciousness.dream.dream1 import Dream1
from xiaomei_brain.consciousness.dream.review import DreamReview
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.evidence import read_evidence
from xiaomei_brain.memory import subjects
from xiaomei_brain.memory.evolution import Meaning
from xiaomei_brain.memory.experience import ExperienceMemory
from xiaomei_brain.memory.experience_stream import ExperienceStream
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.longterm import LongTermMemory
from xiaomei_brain.memory.review import MemoryReviewProtocolError
from xiaomei_brain.memory.scope import MemoryScope
from xiaomei_brain.memory.short_term import ShortTermMemoryCandidate, ShortTermMemoryStore
from xiaomei_brain.people.store import PeopleStore


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "brain.db"
    people = PeopleStore(path)
    db = ConversationDB(path)
    short = ShortTermMemoryStore(str(path))
    long = object.__new__(LongTermMemory)
    SQLiteStore.__init__(long, path)
    long._init_tables()
    long._embed_batch = Mock(return_value=[])
    long._add_to_lance = Mock()
    formation = MemoryFormationService(short_term=short, long_term=long, conversation_db=db)
    for sid, name in (("a", "alice"), ("b", "alice"), ("c", "bob")):
        people.ensure_session(sid, "person", name)
    people.ensure_session("g", "conversation", "room")
    first = db.log("a", "user", "设备R7位于东区", "alice")
    formation.form_actions(
        [dict(nature="belief", basis="stated", subject="东区设备R7", aspect="位置",
              content="设备R7位于东区", evidence=["person"], evidence_turn_ids=["a"])],
        source="turn_batch_review", session_id="a", user_id="alice",
        evidence_by_turn={"a": (("person", str(first)),)}, review_messages=[db.get_user_message(first, "a")],
    )
    db._get_conn().execute("UPDATE memories0 SET importance=0.9")
    db._get_conn().commit()
    try:
        yield db, SimpleNamespace(formation_service=formation)
    finally:
        for store in (short, db, long, people):
            store.close()


def reply(actions=(), explore=()):
    return SimpleNamespace(content=json.dumps(dict(actions=actions, explore=explore)))


def test_dream0_recent_first_preserves_gaps_across_sessions_and_restart(case):
    db, extractor = case
    llm = Mock()
    llm.chat.return_value = reply()
    review = DreamReview(llm, extractor.formation_service)
    old = [1] + [db.log("a", "user", f"积压{i}", "alice") for i in range(39)]
    recent = [db.log("a", "user", f"进展{i}", "alice") for i in range(17)]
    recent.append(db.log("b", "user", "另一会话的新信息", "alice"))
    # Split at an actual persisted turn. On Windows adjacent inserts can
    # share one wall-clock tick, while ConversationDB orders them strictly.
    cutoff = db.get_message_created_at(recent[-1], "b")
    later = db.log("a", "user", "下次再看", "alice")
    assert db.get_message_created_at(later, "a") > cutoff

    def checked():
        return [m["id"] for m in json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])["原话"]]

    review.check(cutoff)
    assert checked() == old[:6] + recent
    cursor = db.get_memory_review_checkpoint("alice", "a", review_type="dream0")
    assert cursor["last_message_id"] == old[5] and cursor["reviewed_turn_count"] == 6
    assert db.get_memory_review_checkpoint("alice", "b", review_type="dream0")["last_message_id"] == recent[-1]
    review = DreamReview(llm, extractor.formation_service)
    review.check(time.time())
    assert checked() == old[6:29] + [later]
    review.check(time.time())
    assert checked() == old[29:]
    assert review.check(time.time()) == (None, None)
    cursor = db.get_memory_review_checkpoint("alice", "a", review_type="dream0")
    assert cursor["last_message_id"] == later and cursor["reviewed_turn_count"] == 58
    assert not db._get_conn().execute("SELECT * FROM dream0_ahead").fetchall()


def test_dream0_rotates_without_mixing_owners_or_advancing_on_failure(case):
    db, extractor = case
    llm = Mock()
    llm.chat.side_effect = [TimeoutError(), reply(), reply(), reply(), reply(), reply()]
    review = DreamReview(llm, extractor.formation_service)
    waiting = db.log("c", "user", "另一人的旧信息", "bob")
    latest = db.log("b", "user", "刚才的进展", "alice")
    with pytest.raises(TimeoutError):
        review.check(time.time())
    assert not db._get_conn().execute("SELECT * FROM dream_visits").fetchall()

    def check():
        review.check(time.time())
        data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
        return [m["id"] for m in data["原话"]]

    assert check() == [1, latest]
    for i in range(2):
        db_id = db.log("b", "user", f"进展{i}", "alice")
        assert check() == [db_id]
    latest = db.log("b", "user", "又有新消息", "alice")
    assert check() == [waiting]
    assert check() == [latest]


def test_reflection_corrects_same_source_once_after_promotion(case):
    db, extractor = case
    conn = db._get_conn()
    conn.execute("UPDATE memories0 SET content='设备R7在东区，收到通知后再移交'")
    conn.commit()
    llm = Mock()
    change = dict(subject_id="s:1", aspect="位置", content="设备R7位于东区",
                  message_id=1, quote="设备R7位于东区", reason="对方没有提出移交条件")
    llm.chat.side_effect = [reply(), reply([
        dict(change, supersedes="m1:1"),              # no later evidence
        dict(change, corrects="m1:1", reason=""),     # no explanation
        dict(change, corrects="m1:1"),
    ])]
    first = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm)
    second = Dream1(consciousness=None, drive=None, ltm=None, extractor=extractor, llm=llm)
    second._synthesise = Mock()
    initial = first.run()
    assert initial.memories_consolidated == 1 and not initial.can_reflect
    second.run(initial)
    stage = second.run(first.run()).stages[0]
    assert stage.name == "reflection" and stage.metrics["revised"] == 1
    assert stage.metrics["rejected"] == 2
    old = conn.execute("SELECT * FROM memories WHERE id=1").fetchone()
    new = conn.execute("SELECT * FROM memories0 WHERE status='active'").fetchone()
    assert old["state"] == "corrected" and "移交" in old["content"]
    assert new["event_time"] == old["event_time"] and new["valid_from"] == old["valid_until"]
    ref = f"m0:{new['id']}"
    a, b = read_evidence(conn, "alice", "a", ["m1:1", ref])["memories"]
    assert a["sources"][0]["ref"] == b["sources"][0]["ref"] == "msg:1"
    assert b["changes"] == [{"relation": "corrects", "old": "m1:1", "reason": change["reason"]}]
    assert not read_evidence(conn, "bob", "c", [ref])["memories"][0]["sources"]
    assert second.run(first.run()).stages[0].status == "skipped"
    assert llm.chat.call_count == 2


def test_document_can_replace_provisional_statement_but_agent_cannot(case):
    db, extractor = case
    args = dict(user_id="alice", metadata={"turn_id": "one"})
    mid = db.log("b", "user", "收到了现场单", **args)
    tool = db.log("b", "tool", '{"content":"现场单：设备R7已移到西区"}', tool_name="read_document", **args)
    agent = db.log("b", "assistant", "我猜在南区", **args)
    db.log("b", "tool", '{"content":"未授权读取"}', tool_name="bash", **args)
    llm = Mock()
    proposal = dict(subject_id="s:1", aspect="位置", content="设备R7已移到西区",
                    tool_ref=f"tool:{tool}", quote="设备R7已移到西区", supersedes="m0:1",
                    reason="现场单记录了后来发生的移动")
    llm.chat.side_effect = [reply([
        dict(proposal, tool_ref=f"msg:{agent}", quote="我猜在南区"),
        dict(proposal, message_id=mid),
        dict(proposal, quote="我猜在南区"),
        proposal,
    ]), reply()]
    review = DreamReview(llm, extractor.formation_service)
    metrics, _ = review.check(time.time())
    assert metrics["rejected"] == 3 and metrics["revised"] == 1
    data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
    assert [m["source"] for m in data["原话"]] == ["person", "person"]
    assert {m["source"] for m in data["同轮材料"]} == {"agent", "tool_result"}
    assert "未授权读取" not in str(data)
    conn = db._get_conn()
    assert conn.execute("SELECT state FROM memories0 WHERE id=1").fetchone()[0] == "superseded"
    row = conn.execute("SELECT id,basis FROM memories0 WHERE status='active'").fetchone()
    assert row["basis"] == "observed"
    ref = f"m0:{row['id']}"
    saved = read_evidence(conn, "alice", "a", [ref])["memories"][0]
    assert saved["sources"][0]["ref"] == f"tool:{tool}"
    history = read_evidence(conn, "alice", "a", ["m0:1"])["evolution"]
    assert history["beliefs"][ref]["replaces"] == {"m0:1": "supersedes"}
    assert history["later_statements"][0]["ref"] == f"tool:{tool}"
    review.reflect(time.time())
    data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
    assert data["已有经历和认知"][ref]["sources"] == [f"tool:{tool}"]
    conn.execute("UPDATE conversation_sessions SET deleted_at=? WHERE session_id='b'", (time.time(),))
    conn.commit()
    history = read_evidence(conn, "alice", "a", ["m0:1", ref])
    assert not history["memories"][1]["sources"]
    assert ref not in history["evolution"]["beliefs"]
    assert "later_statements" not in history["evolution"]


def test_failed_reflection_does_not_skip_evidence(case):
    db, extractor = case
    llm = Mock()
    llm.chat.side_effect = [reply(), SimpleNamespace(content="invalid"), reply()]
    review = DreamReview(llm, extractor.formation_service)
    review.check(time.time())
    with pytest.raises(MemoryReviewProtocolError):
        review.reflect(time.time())
    assert review.reflect(time.time())["messages"] == 1
    assert review.reflect(time.time())["messages"] == 0
    assert not db.get_memory_review_checkpoint("alice", "a")["last_message_id"]


def test_dream0_cross_batch_revision_needs_the_old_record_and_preserves_checkpoint(case):
    db, extractor = case
    db.advance_memory_review_checkpoint("alice", "a", last_message_id=1, reviewed_turn_count=1,
                                        review_type="dream0")
    query = db.log("b", "user", "还记得东区设备R7吗？", "alice")
    llm = Mock()
    review = DreamReview(llm, extractor.formation_service)
    change = dict(subject_id="s:1", aspect="位置", content="只能确认有人询问过设备",
                  message_id=query, quote="还记得东区设备R7吗", corrects="m0:1", reason="只看到询问")
    llm.chat.return_value = reply([change, dict(change, checked_sources=["msg:99"]),
                                   dict(change, checked_sources=["msg:1"], message_id=1, quote="东区")])
    metrics, _ = review.check(time.time())
    data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
    assert metrics["rejected"] == 3 and metrics["written"] == 0
    assert data["已有经历和认知"]["m0:1"]["sources"] == ["msg:1"]
    assert data["补充原证据"][0]["text"] == "设备R7位于东区"
    assert [m["id"] for m in data["原话"]] == [query]
    assert db.get_memory_review_checkpoint("alice", "a", review_type="dream0")["reviewed_turn_count"] == 1
    moved = db.log("b", "user", "东区设备R7已搬到西区", "alice")
    llm.chat.return_value = reply([dict(subject_id="s:1", aspect="位置", content="设备R7现位于西区",
        message_id=moved, quote="已搬到西区", reason="设备从东区搬到了西区",
        checked_sources=["msg:1"], supersedes="m0:1")])
    assert review.check(time.time())[0]["revised"] == 1
    assert db._get_conn().execute("SELECT state FROM memories0 WHERE id=1").fetchone()[0] == "superseded"


def test_dream0_inaccessible_old_evidence_keeps_belief_read_only(case):
    db, extractor = case
    conn = db._get_conn()
    conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='a'")
    conn.commit()
    mid = db.log("b", "user", "还有东区设备R7吗？", "alice")
    llm = Mock()
    llm.chat.return_value = reply([dict(subject_id="s:1", aspect="位置", content="位置待查",
        message_id=mid, quote="还有东区设备R7吗", corrects="m0:1", checked_sources=["msg:1"], reason="猜测")])
    metrics, _ = DreamReview(llm, extractor.formation_service).check(time.time())
    data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
    assert "补充原证据" not in data
    assert "只读" in data["已有经历和认知"]["m0:1"]
    assert metrics["rejected"] == 1 and metrics["written"] == 0
    assert conn.execute("SELECT status FROM memories0 WHERE id=1").fetchone()[0] == "active"


def test_dream0_rechecks_prior_session_before_saving(case):
    db, extractor = case
    db.advance_memory_review_checkpoint("alice", "a", last_message_id=1, reviewed_turn_count=1,
                                        review_type="dream0")
    mid = db.log("b", "user", "东区设备R7已搬到西区", "alice")
    conn = db._get_conn()

    def remove_session(**kwargs):
        conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='a'")
        conn.commit()
        return reply([dict(subject_id="s:1", aspect="位置", content="设备R7现位于西区",
            message_id=mid, quote="已搬到西区", reason="已搬迁",
            checked_sources=["msg:1"], supersedes="m0:1")])

    llm = Mock()
    llm.chat.side_effect = remove_session
    with pytest.raises(ValueError, match="prior evidence changed"):
        DreamReview(llm, extractor.formation_service).check(time.time())
    assert conn.execute("SELECT state FROM memories0 WHERE id=1").fetchone()[0] == "current"
    assert db.get_memory_review_checkpoint("alice", "b", review_type="dream0")["last_message_id"] == 0


def test_dream_details_only_show_saved_changes_on_the_local_console(case, caplog):
    from xiaomei_brain.consciousness.dream.diagnostics import trace_dream
    db, extractor = case
    mid = db.log("b", "user", "设备R7改到了西区，在二楼", "alice")
    correction = dict(subject_id="s:1", aspect="位置", corrects="m0:1", content="设备R7改到了西区",
                      message_id=mid, quote="改到了西区")
    extra = dict(subject_id="s:1", aspect="楼层", content="二楼" + "地址说明" * 60 + "末尾标志",
                 message_id=mid, quote="二楼")
    llm = Mock()
    llm.chat.return_value = reply([correction, extra, dict(extra, quote="不存在", content="拒绝的内容")])
    details = []
    with trace_dream(details.append), caplog.at_level("INFO"):
        report = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm).run()
    assert report.stages[0].metrics["rejected"] == 1
    assert len(details) == 2
    assert "原 [m0:1] 设备R7位于东区" in details[0] and correction["content"] in details[0]
    assert "补记认知" in details[1] and extra["content"] in details[1]
    assert "拒绝的内容" not in str(details)
    assert "末尾标志" not in caplog.text + str(report.stages) + report.prompt_material()


def test_review_corrects_before_promotion_and_does_not_repeat(case):
    db, extractor = case
    mid = db.log("b", "user", "更正，R7位于西区", "alice")
    llm = Mock()
    action = dict(subject_id="s:1", aspect="位置", corrects="m0:1", content="设备R7位于西区",
                  message_id=mid, quote="R7位于西区", label="设备 R7")
    llm.chat.return_value = reply([action], explore=["s:1"])
    dream = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm)
    report = dream.run()
    assert not report.errors and report.stages[0].metrics["revised"] == 1
    assert report.memories_consolidated == 0
    assert "西区" not in report.prompt_material()
    conn = db._get_conn()
    assert [tuple(r) for r in conn.execute("SELECT status,state FROM memories0 ORDER BY id")] == [
        ("historical", "corrected"), ("active", "current")]
    assert conn.execute("SELECT name FROM subjects WHERE id=1").fetchone()[0] == "设备 R7"
    assert [r[0] for r in conn.execute("SELECT subject FROM memories0 ORDER BY id")] == [
        "东区设备R7", "设备 R7"]
    assert conn.execute("SELECT evidence_id FROM memory_evidence_links WHERE memory_id=2").fetchone()[0] == str(mid)
    dream1 = Dream1(consciousness=None, drive=None, ltm=None, extractor=extractor, llm=llm)
    dream1._synthesise = Mock()
    assert dream1.run(report).stages[0].status == "skipped"
    assert not dream.run().errors
    llm.chat.assert_called_once()
    assert db.get_memory_review_checkpoint("alice", "b")["last_message_id"] == 0


def test_followup_after_promotion_reopens_older_evidence_and_separates_owners(case):
    db, extractor = case
    db.advance_memory_review_checkpoint("alice", "a", last_message_id=1, reviewed_turn_count=1,
                                        review_type="dream0")
    db.log("b", "user", "东区设备R7还需要复查", "alice")
    other = db.log("c", "user", "别人的设备", "bob")
    group = db.log("g", "user", "群里的设备", "alice")
    db.log("a", "user", "未处理", "alice", metadata={"status": "queued"})
    db.log("a", "assistant", "我猜在北区", "alice")
    # The newest group and Bob go first. Neither is evidence for Alice.
    earlier = Mock()
    earlier.chat.return_value = reply()
    review = DreamReview(earlier, extractor.formation_service)
    for expected in (group, other):
        review.check(time.time())
        data = json.loads(earlier.chat.call_args.kwargs["messages"][1]["content"])
        assert [m["id"] for m in data["原话"]] == [expected]
    llm = Mock()
    llm.chat.side_effect = [reply(explore=["s:1", "s:500"]), reply([
        dict(subject_id="s:1", aspect="位置", message_id=other, quote="别人的设备", content="错误"),
        dict(subject_id="s:1", aspect="位置", message_id=1, quote="并不存在", content="不实"),
    ])]
    r0 = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm).run()
    assert r0.memories_consolidated == 1 and r0.followup
    dream1 = Dream1(consciousness=None, drive=None, ltm=None, extractor=extractor, llm=llm)
    dream1._synthesise = Mock()
    r1 = dream1.run(r0)
    assert r1.stages[0].metrics["rejected"] == 2
    assert r1.stages[0].metrics["written"] == 0
    data = [json.loads(call.kwargs["messages"][1]["content"]) for call in llm.chat.call_args_list]
    assert [[m["id"] for m in batch["原话"]] for batch in data] == [[2], [1, 2]]
    assert "m1:1" in data[1]["已有经历和认知"]
    assert data[0]["补充原证据"][0]["ref"] == "msg:1"


def test_explore_sees_other_objects_from_recent_statements_without_expanding_write_scope(case):
    db, extractor = case
    recent = db.log("b", "user", "周五验收，参加人三位。", "alice")
    formation = extractor.formation_service
    formation.short_term.remember(ShortTermMemoryCandidate(
        content="验收在周五", scope_type="person", scope_id="alice", session_id="b",
        meaning=Meaning("belief", "stated", "验收", "日期", "current"),
        evidence_refs=(("message", str(recent)),),
    ))
    llm = Mock()
    llm.chat.return_value = reply([dict(subject_id="s:2", aspect="日期", corrects="m0:2",
        content="有三位参加", message_id=recent, quote="参加人三位")])
    review = DreamReview(llm, formation)
    metrics = review.explore(time.time(), "alice", [1], [recent])
    data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
    outside = data["已有经历和认知"]["m0:2"]
    assert outside["content"] == "验收在周五" and "只读" in outside
    assert outside["sources"] == [f"msg:{recent}"]
    assert [item["id"] for item in data["对象"]] == ["s:1"]
    assert metrics["written"] == 0 and metrics["rejected"] == 1


def test_failed_review_does_not_consume_cursor_or_prevent_maintenance(case):
    db, extractor = case
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content="invalid")
    dream = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm)
    report = dream.run(cutoff=time.time())
    assert report.errors == 1 and report.memories_consolidated == 1
    assert db.get_memory_review_checkpoint("alice", "a", review_type="dream0")["last_message_id"] == 0


def test_shared_statement_follows_revisions_outside_focus_without_expanding_authority(case):
    db, extractor = case
    formation = extractor.formation_service
    conn = db._get_conn()
    original = db.log("a", "user", "R7配专用箱，检修约周一。", "alice")
    args = dict(nature="belief", basis="stated", evidence=["person"], evidence_turn_ids=["a"])
    formation.form_actions([
        dict(args, subject_id="s:1", subject="东区设备R7", aspect="包装", content="R7配专用箱"),
        dict(args, subject="检修", aspect="时间", content="检修约周一"),
    ], source="turn_batch_review", session_id="a", user_id="alice",
        evidence_by_turn={"a": (("person", str(original)),)},
        review_messages=[db.get_user_message(original, "a")])
    update = db.log("b", "user", "检修改到周三。", "alice")
    llm = Mock()
    review = DreamReview(llm, formation)
    change = dict(subject_id="s:2", aspect="时间", supersedes="m0:3", content="检修改到周三",
                  message_id=update, quote="检修改到周三")
    llm.chat.return_value = reply([change])
    assert review.check(time.time())[0]["revised"] == 1
    recent = db.log("a", "user", "帮我看看R7的包装。", "alice")
    llm.chat.return_value = reply([dict(change, subject_id="s:1", supersedes=None)])
    result = review.explore(time.time(), "alice", [1], [recent])
    data = json.loads(llm.chat.call_args.kwargs["messages"][1]["content"])
    assert result["rejected"] == 1 and result["written"] == 0
    assert update not in {m["id"] for m in data["原话"]}
    assert data["已有经历和认知"]["m0:2"]["state"] == "current"
    dream = data["原话的认知演化"]
    assert dream["beliefs"]["m0:3"]["state"] == "superseded"
    assert dream["beliefs"]["m0:4"]["replaces"] == {"m0:3": "supersedes"}
    assert [s["text"] for s in dream["later_statements"]] == ["检修改到周三。"]
    lookup = read_evidence(conn, "alice", "a", ["m0:2"])
    assert lookup["evolution"]["beliefs"]["m0:2"]["state"] == "current"
    assert lookup["evolution"]["beliefs"]["m0:4"] == dream["beliefs"]["m0:4"]
    assert "evolution" not in read_evidence(conn, "bob", "c", ["m0:2"])
    conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='b'")
    after = read_evidence(conn, "alice", "a", ["m0:2"])["evolution"]
    assert "m0:4" not in after["beliefs"] and "later_statements" not in after
    assert after["beliefs"]["m0:3"]["state"] == "superseded"


def _reflector(extractor, llm, stream=None):
    dream = Dream1(consciousness=None, drive=None, ltm=extractor.formation_service.long_term,
                   extractor=extractor, llm=llm, exp_stream=stream)
    dream._synthesise = Mock()
    dream._extract_patterns = Mock()
    return dream


def _fact(case, aspect, content, *, subject="东区设备R7", session="b", owner="alice",
          related="", state="current", role="user", basis="stated"):
    db, extractor = case
    mid = db.log(session, role, content, "alice" if session == "g" else owner)
    return extractor.formation_service.short_term.remember(ShortTermMemoryCandidate(
        content=content, scope_type="person", scope_id=owner, session_id=session,
        meaning=Meaning("belief", basis, subject, aspect, state, related_subject=related),
        evidence_refs=(("message", str(mid)),),
    ))


def test_dream1_no_longer_generates_object_syntheses(case):
    db, extractor = case
    _fact(case, "用途", "R7负责监测")
    llm = Mock()
    dream = _reflector(extractor, llm)
    report = dream.run(Dream0Report(time.time()))
    assert not report.errors and [stage.name for stage in report.stages] == ["experience"]
    dream._synthesise.assert_called_once()
    dream._extract_patterns.assert_called_once()
    llm.chat.assert_not_called()
    assert not db._get_conn().execute("SELECT 1 FROM memories0 WHERE belief_level='synthesis'").fetchone()


def test_dream2_focus_has_direct_scoped_facts_from_both_tiers_only(case):
    from xiaomei_brain.memory.synthesis import focus_material

    db, extractor = case
    formation = extractor.formation_service
    assert formation.consolidate_for_dream()["consolidated"] == 1
    _fact(case, "用途", "R7负责监测")
    _fact(case, "归属", "R7属于别人的项目", owner="bob", session="c")
    _fact(case, "归属", "群里另有安排", owner="conversation:room", session="g")
    _fact(case, "自述", "我猜在北区", role="assistant")
    _fact(case, "试算", "预计耗电", basis="calculated")
    _fact(case, "推断", "应该可靠", basis="inferred")
    edge = _fact(case, "部件", "R7有探头甲", related="探头甲")
    _fact(case, "检查", "探头甲已检测", subject="探头甲")
    pending = _fact(case, "投用", "R7何时投用待定", state="pending")
    conn = db._get_conn()
    owner = MemoryScope.from_key("alice")
    focus, = subjects.identities(conn, owner, [1])
    data = focus_material(conn, owner, focus)
    assert data["本次对象"]["name"] == "东区设备R7"
    facts = data["直接关联的已有认知（仅供查找，须核对原始依据）"]
    assert set(facts) == {"m1:1", "m0:2", f"m0:{edge}", f"m0:{pending}"}
    assert facts[f"m0:{pending}"]["state"] == "pending"
    assert facts[f"m0:{edge}"]["subjects"][1]["name"] == "探头甲"
    assert "探头甲已检测" not in str(data) and not data["材料因预算省略"]
    conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='b'")
    conn.commit()
    assert "R7负责监测" not in str(focus_material(conn, owner, focus))


def _method(origin, key, quote, **fields):
    return dict(origin=origin, evidence=[key], basis=dict(ref=key, quote=quote),
                context="安排检修", conditions="多个地点", lesson="先核验地点，避免派错人",
                decision="已派人", outcome="成功", **fields)


def _lessons(*items):
    return SimpleNamespace(content=json.dumps({"experiences": items}, ensure_ascii=False))


def test_experience_reflection_is_scoped_untried_and_incremental(case):
    db, extractor = case
    llm = Mock()
    db.log("c", "user", "别人的反馈", "bob")
    mid = db.log("b", "user", "请安排检修", "alice", metadata={"turn_id": "t"})
    aid = db.log("b", "assistant", "<think>隐藏思考</think>我派人了", "alice", metadata={"turn_id": "t"})
    thought = _method("reflection", f"msg:{mid}", "安排检修", user_id="global")
    thought["evidence"].append(f"msg:{aid}")
    llm.chat.side_effect = [reply(), _lessons(thought, thought,
        _method("success", f"msg:{aid}", "我派人了"))]
    report = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm).run()
    dream = _reflector(extractor, llm)
    assert not report.followup
    result = dream.run(report)
    assert result.experiences_extracted == 1
    assert result.stages[0].metrics == dict(messages=2, written=1, duplicates=1, reflections=1, rejected=1)
    data = llm.chat.call_args.kwargs["messages"][1]["content"]
    assert "隐藏思考" not in data and "别人的反馈" not in data and "我派人了" in data
    assert "多个地点" not in str(result.stages)
    store = ExperienceMemory(extractor.formation_service.long_term)
    exp, = store.get_by_project("", user_id="alice")
    assert not store.get_by_project("", user_id="bob") and not store.get_by_project("")
    assert exp.origin == "reflection" and exp.conditions == "多个地点"
    assert "待验证" in exp.to_text() and exp.outcome_type == "neutral"
    assert not exp.outcome and not exp.decision
    evidence = read_evidence(db._get_conn(), "alice", "a", [f"m1:{exp.memory_id}"])
    assert "请安排检修" in str(evidence) and "我派人了" in str(evidence)
    assert dream.run(report).stages[0].status == "skipped"
    assert llm.chat.call_count == 2

    # A later observation of the same method must not erase or duplicate the idea.
    feedback = db.log("b", "user", "核对了地点，派工正确", "alice")
    db.advance_memory_review_checkpoint("alice", "b", last_message_id=feedback,
                                        reviewed_turn_count=1, review_type="dream0")
    llm.chat.side_effect = [_lessons(_method("success", f"msg:{feedback}", "派工正确"))]
    assert dream.run(Dream0Report(cutoff=time.time())).experiences_extracted == 1
    assert [e.origin for e in store.recent_methods(MemoryScope.from_key("alice"))] == [
        "success", "reflection"]


def test_experience_uses_only_stream_pointers_and_real_feedback(case):
    db, extractor = case
    stream = ExperienceStream(db.db_path)
    stream.log("user_msg", "时间线不是证据", session_id="a", user_id="alice", related_id="1")
    stream.log("internal_thought", "梦中推测", session_id="a", user_id="alice")
    llm = Mock()
    llm.chat.side_effect = [reply(), _lessons()]
    r0 = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm).run()
    dream = _reflector(extractor, llm, stream)
    dream.run(r0)
    outsider = db.log("c", "user", "外部材料", "bob")
    stream.log("user_msg", "错误指针", session_id="c", user_id="alice", related_id=str(outsider))
    mid = db.log("b", "user", "核对铭牌后发现派错地点", "alice")
    correction = _method("correction", f"msg:{mid}", "派错地点")
    correction.update(outcome="派错地点", evidence=["msg:1", f"msg:{mid}"])
    # Only Alice's statements have gone through fact review so far.
    db.advance_memory_review_checkpoint("alice", "b", last_message_id=mid,
                                        reviewed_turn_count=1, review_type="dream0")
    llm.chat.side_effect = [_lessons(correction,
        _method("taught", "msg:1", "位于东区"), _method("failure", f"msg:{mid}", "编造的引文"))]
    result = dream.run(Dream0Report(cutoff=time.time()))
    data = llm.chat.call_args.kwargs["messages"][1]["content"]
    assert "设备R7位于东区" in data
    assert not any(text in data for text in ("时间线不是证据", "梦中推测", "外部材料"))
    assert result.stages[0].metrics["rejected"] == 2
    exp, = ExperienceMemory(extractor.formation_service.long_term).get_by_project("", user_id="alice")
    assert exp.origin == "correction" and exp.outcome == "派错地点"
    assert len(stream.get_recent()) == 3
    stream.close()


def test_experience_group_survives_interruption_and_rejects_foreign_evidence(case):
    db, extractor = case
    mid = db.log("g", "user", "建议每次核实地点", "alice")
    db.advance_memory_review_checkpoint("conversation:room", "g", last_message_id=mid,
                                        reviewed_turn_count=1, review_type="dream0")
    llm = Mock()
    llm.chat.side_effect = [TimeoutError(), _lessons(
        _method("taught", f"msg:{mid}", "核实地点"), _method("success", "msg:1", "位于东区"))]
    dream = _reflector(extractor, llm)
    r0 = Dream0Report(cutoff=time.time())
    assert dream.run(r0).errors == 1
    assert dream._synthesise.called and dream._extract_patterns.called
    result = dream.run(r0)
    assert result.stages[0].metrics["rejected"] == 1
    assert "设备R7" not in llm.chat.call_args.kwargs["messages"][1]["content"]
    store = ExperienceMemory(extractor.formation_service.long_term)
    assert not store.get_by_project("", user_id="alice")
    exp, = store.get_by_project("", user_id="conversation:room")
    assert exp.origin == "taught" and "尚未实践" in exp.to_text()
    assert not exp.outcome and exp.outcome_type == "neutral"


def test_experience_pins_artifact_and_document_and_excludes_late_or_hidden_results(case):
    db, extractor = case
    args = dict(user_id="alice", metadata={"turn_id": "one"})
    mid = db.log("a", "user", "请核对地点", **args)
    tid = db.log("a", "tool", '{"content":"核对通过"}', tool_name="read_document", **args)
    db.log("a", "tool", '{"content":"命令输出"}', tool_name="bash", **args)
    artifact = dict(id="note", name="现场单.txt", turn_id="one")
    db.save_artifact("a", artifact, user_id="alice")
    cutoff = artifact["updated_at"]
    db.log("a", "assistant", "睡着之后", **args)
    llm = Mock()
    method = _method("success", f"tool:{tid}", "核对通过")
    method.update(evidence=[f"msg:{mid}", f"tool:{tid}", "artifact:1"])
    llm.chat.side_effect = [reply(), _lessons(method)]
    report = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm).run(cutoff=cutoff)
    result = _reflector(extractor, llm).run(report)
    data = llm.chat.call_args.kwargs["messages"][1]["content"]
    assert "现场单.txt" in data and "命令输出" not in data and "睡着之后" not in data
    assert result.experiences_extracted == 1
    exp, = ExperienceMemory(extractor.formation_service.long_term).get_by_project("", user_id="alice")
    assert exp.origin == "success" and exp.outcome_type == "good"
    evidence = read_evidence(db._get_conn(), "alice", "a", [f"m1:{exp.memory_id}"])
    assert "现场单.txt" in str(evidence) and "核对通过" in str(evidence)


def _work_step(db, call, name, result, *, user_id="alice", turn="one", sid="a"):
    request = {"id": call, "function": {"name": name, "arguments": "私密执行参数"}}
    db.log(sid, "assistant", "", user_id, metadata={
        "turn_id": turn, "tool_calls": [request], "reasoning_content": "隐藏推理"})
    return db.log(sid, "tool", result, user_id, tool_name=name, tool_call_id=call,
                  metadata={"turn_id": turn})


def test_dream1_pairs_reverse_results_without_exposing_payloads_or_other_calls(case):
    db, extractor = case
    meta = {"turn_id": "jobs"}
    mid = db.log("a", "user", "比较两个版本", "alice", metadata=meta)
    calls = [
        ("one", {"command": "inspect source/version-one", "env": {"secret": "私有变量"}}),
        ("two", {"command": "inspect output/version-two", "contents": "私有正文"}),
        ("three", {"command": "inspect --token 私有凭证", "path": "data/config"}),
        ("four", {"command": "inspect " + "record.number; " * 200}),
        ("encoded", {"command": "inspect " + "x" * 3000}),
        ("ambiguous", {"command": "不确定一"}),
        ("ambiguous", {"command": "不确定二"}),
    ]
    db.log("a", "assistant", "", "alice", metadata={**meta, "reasoning_content": "私有思考",
        "tool_calls": [{"id": cid, "function": {"name": "run", "arguments": json.dumps(args)}}
                       for cid, args in calls]})
    for cid in ("two", "one", "three", "four", "encoded", "ambiguous"):
        db.log("a", "tool", cid, "alice", "run", cid, meta)
    db.advance_memory_review_checkpoint("alice", "a", last_message_id=mid,
                                       reviewed_turn_count=2, review_type="dream0")
    llm = Mock()
    llm.chat.return_value = _lessons()
    _reflector(extractor, llm).run(Dream0Report(cutoff=time.time()))
    raw = llm.chat.call_args.kwargs["messages"][1]["content"]
    steps = {s["text"]: s["arguments"] for s in json.loads(raw)["材料"] if "tool" in s}
    assert steps["two"] == {"command": "inspect output/version-two"}
    assert steps["one"] == {"command": "inspect source/version-one"}
    assert steps["three"] == {"path": "data/config"}
    assert steps["four"]["command"].endswith("…") and len(steps["four"]["command"]) <= 600
    assert steps["encoded"] is None
    assert "ambiguous" not in steps and "私有" not in raw


def test_dream1_learns_from_own_rework_without_feeding_it_to_fact_review(case):
    db, extractor = case
    mid = db.log("a", "user", "整理设备标签", "alice", metadata={"turn_id": "one"})
    made = _work_step(db, "w", "write", '{"success":true,"password":"内部口令"}')
    before = _work_step(db, "c", "powershell",
                        "[None, '原地点仍为西区']\r\n[{'api_key':'隐藏值'}]\n[未结束的内容")
    after = _work_step(db, "v", "powershell", "修订后读回：已是东区")
    _work_step(db, "h", "memory_search", "旧记忆不是实际结果")
    _work_step(db, "x", "read", "其他人的结果", user_id="bob")
    _work_step(db, "y", "read", "别的工作", turn="other")
    _work_step(db, "z", "read", '{"partial":"残缺数据"')
    db.log("a", "tool", "未配对的结果", "alice", tool_name="read", tool_call_id="orphan",
           metadata={"turn_id": "one"})
    cutoff = time.time()
    _work_step(db, "late", "read", "之后的工作")
    lesson = _method("correction", f"tool:{after}", "已是东区")
    lesson["evidence"] = [f"msg:{mid}", f"tool:{before}", f"tool:{after}"]
    llm = Mock()
    llm.chat.side_effect = [reply(), _lessons(lesson)]
    report = Dream0(consciousness=None, ltm=None, extractor=extractor, llm=llm).run(cutoff=cutoff)
    assert "原地点" not in llm.chat.call_args.kwargs["messages"][1]["content"]
    result = _reflector(extractor, llm).run(report)
    assert result.experiences_extracted == 1
    data = llm.chat.call_args.kwargs["messages"][1]["content"]
    steps = [s for s in json.loads(data)["材料"] if "tool" in s]
    assert [s["ref"] for s in steps] == [f"tool:{i}" for i in (made, before, after)]
    assert all(s["message_id"] == mid for s in steps)
    assert steps[1]["truncated"] and "[REDACTED]" in steps[1]["text"]
    assert all(s not in data for s in ("内部口令", "私密执行参数", "隐藏推理", "残缺数据",
                                       "隐藏值", "未结束的内容"))
    exp, = ExperienceMemory(extractor.formation_service.long_term).get_by_project("", user_id="alice")
    evidence = read_evidence(db._get_conn(), "alice", "a", [f"m1:{exp.memory_id}"])
    assert "原地点仍为西区" in str(evidence) and "已是东区" in str(evidence)
    assert "隐藏值" not in str(evidence) and "未结束的内容" not in str(evidence)


def test_dream1_limits_new_work_steps_and_keeps_previous_turns_as_background(case):
    from xiaomei_brain.consciousness.dream.experience import DreamExperience

    db, extractor = case
    previous = db.log("a", "user", "先前", "alice", metadata={"turn_id": "prev"})
    _work_step(db, "old", "read", "先前的工具结果", turn="prev")
    ids = []
    for i in range(4):
        ids.append(db.log("a", "user", "检查", "alice", metadata={"turn_id": str(i)}))
        for j in range(15):
            _work_step(db, f"{i}-{j}", "check", str(j) + "x" * 500, turn=str(i))
        _work_step(db, f"{i}-large", "read", "y" * 200000, turn=str(i))
    formation = extractor.formation_service
    dream = DreamExperience(DreamReview(Mock(), formation), formation.long_term)
    sources, _ = dream._sources(MemoryScope.from_key("alice"), [previous, *ids], ids, time.time())
    work = [s for s in sources.values() if "tool" in s]
    assert len(work) == 36 and all(s["truncated"] and len(s["text"]) == 400 for s in work)
    for mid in ids:
        assert [s["text"].split("x")[0] for s in work if s["message_id"] == mid] == [
            str(i) for i in range(6, 15)]
