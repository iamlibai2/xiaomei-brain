"""Dream review with real SQLite evidence, identity and version transitions."""

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.base.sqlite_store import SQLiteStore
from xiaomei_brain.consciousness.dream.dream0 import Dream0
from xiaomei_brain.consciousness.dream.dream1 import Dream1
from xiaomei_brain.consciousness.dream.review import DreamReview
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.evidence import read_evidence
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.longterm import LongTermMemory
from xiaomei_brain.memory.short_term import ShortTermMemoryStore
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
    db.log("g", "user", "群里的设备", "alice")
    db.log("a", "user", "未处理", "alice", metadata={"status": "queued"})
    db.log("a", "assistant", "我猜在北区", "alice")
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
