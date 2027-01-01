"""Exercise ordinary memory formation with real SQLite stores, without a live model."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.base.sqlite_store import SQLiteStore
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory import subjects
from xiaomei_brain.memory.evidence import read_evidence
from xiaomei_brain.memory.evolution import ensure_evolution_schema, link_support, supporting_events
from xiaomei_brain.memory.extractor import MemoryExtractor
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.longterm import LongTermMemory
from xiaomei_brain.memory.review import TurnBatchMemoryReviewer
from xiaomei_brain.memory.scope import MemoryScope
from xiaomei_brain.memory.short_term import ShortTermMemoryStore
from xiaomei_brain.people.store import PeopleStore
from xiaomei_brain.prompts import MEMORY_DECISION_PROMPT, TURN_BATCH_MEMORY_REVIEW_PROMPT


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "brain.db"
    people = PeopleStore(path)
    db = ConversationDB(path)
    short = ShortTermMemoryStore(str(path))
    long = object.__new__(LongTermMemory)
    SQLiteStore.__init__(long, path)
    long._init_tables()
    long._add_to_lance = Mock()
    long._embed_batch = Mock(side_effect=lambda texts, **kw: [[1.0, 0.0] for _ in texts])
    long.recall = Mock(return_value=[])
    service = MemoryFormationService(short_term=short, long_term=long, conversation_db=db)
    extractor = MemoryExtractor(longterm_memory=long, conversation_db=db, formation_service=service)
    for sid, person in (("a", "alice"), ("b", "bob")):
        people.ensure_session(sid, "person", person)
    people.ensure_session("g", "conversation", "room")
    try:
        yield db, service, extractor
    finally:
        for store in (db, people, short, long):
            store.close()


ALICE = MemoryScope.from_key("alice")
EVENT = dict(nature="event", id="e1", content="负责人确认本批差额抹零。", evidence=["person"])
BELIEF = dict(nature="belief", subject="客户甲项目A本批", aspect="主体货款",
              basis="stated", content="客户甲项目A本批主体货款已结清。", evidence=["person"])


def turn(db, tid, text, sid="a", person="alice"):
    db.log(sid, "user", text, person, metadata={"turn_id": tid})
    db.log(sid, "assistant", "我记录了这次确认。", person, metadata={"turn_id": tid})


def run_review(case, turns=1, **response):
    db, service, _ = case
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content=json.dumps({"actions": [], **response}))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id="alice", session_id="a", batch_turns=turns)
    llm.chat.assert_called_once()
    return result, llm.chat.call_args.kwargs["messages"][0]["content"]


def reviewed_turn(case, tid, text, actions, **extra):
    """Run one manual review to test bindings and changes independently of scheduling."""
    db, _, _ = case
    turn(db, tid, text)
    result, _ = run_review(case, actions=[dict(a, evidence_turn_ids=["T1"]) for a in actions],
                           **extra)
    return list(result.memory_ids)


def test_reinterpret_existing_reading_after_promotion_without_a_new_statement(case):
    from datetime import datetime

    db, service, _ = case
    conn = db._get_conn()
    meta = {"turn_id": "1"}
    db.log("a", "user", "看看这两张通知。", "alice", metadata=meta)
    readings = [db.log("a", "tool", json.dumps({"content": text}), "alice", "read_document", key, meta)
                for key, text in (("one", "展期 2026-06-17"), ("two", "仅预展，正式日期另行通知"))]
    db.log("a", "assistant", "已阅读。", "alice", metadata=meta)
    original = dict(BELIEF, subject="艺术节", aspect="开幕", basis="observed", content="艺术节于六月十七日开幕。",
                    event_time="2026-06-17", importance=0.95, evidence_turn_ids=["T1"],
                    evidence=["tool_result:1", "tool_result:2"])
    result, _ = run_review(case, actions=[original])
    assert result.added == 1
    brief = service.short_term.get_active(1)
    assert brief["event_time"] == datetime(2026, 6, 17).timestamp()
    assert brief["evidence_time"] == db.get_message_created_at(readings[0], "a")
    assert service.consolidate_for_dream()["created"] == 1
    old = dict(conn.execute("SELECT * FROM memories WHERE id=1").fetchone())
    for key in ("created_at", "event_time", "evidence_time", "evidence_time_end"):
        assert old[key] == brief[key]
    conn.execute("UPDATE memories SET evidence_time=NULL,evidence_time_end=NULL WHERE id=1")
    service.short_term._backfill_evidence_times(conn, table="memories", layer="long_term")
    conn.commit()
    migrated = dict(conn.execute("SELECT * FROM memories WHERE id=1").fetchone())
    assert migrated == old
    service.long_term.recall.return_value = [old]
    turn(db, "2", "对艺术节还有什么看法？")
    correction = dict(BELIEF, subject="艺术节", aspect="正式开幕日期", content="正式开幕日期尚待通知。",
                      basis="inferred", state="pending", evidence=["m1:1"], corrects=["m1:1"],
                      reason="前次将预展误认为正式开幕")
    result, _ = run_review(case, actions=[
        dict(correction, evidence=["m1:99"]),
        dict(correction, basis="stated"),
        dict(correction, evidence=["m1:1", "T1/tool_result:3"], evidence_turn_ids=["T1"]),
        correction,
    ])
    assert (result.added, result.updated, result.rejected) == (1, 1, 3)
    new = service.short_term.get_active(2)
    assert new["basis"] == "inferred" and new["event_time"] is None
    assert new["evidence_time_end"] == old["evidence_time_end"]
    before, after = read_evidence(conn, "alice", "a", ["m1:1", "m0:2"])["memories"]
    assert before["state"] == "corrected" and before["sources"] == after["sources"]
    assert {s["ref"] for s in after["sources"]} == {f"tool:{i}" for i in readings}


@pytest.mark.parametrize("promote", [False, True])
def test_revision_on_originals_can_change_only_the_dates(case, promote):
    db, service, _ = case
    text = "展会试用期延长到六月底。"
    item = dict(BELIEF, subject="展会", aspect="试用期", basis="inferred", state="current",
                content="试用期有效。", valid_through="2099-06-29", importance=0.95)
    assert reviewed_turn(case, "first", text, [item]) == [1]
    ref = "m0:1"
    if promote:
        assert service.consolidate_for_dream()["created"] == 1
        ref = "m1:1"
        service.long_term.recall.return_value = [
            dict(db._get_conn().execute("SELECT * FROM memories WHERE id=1").fetchone())]
    turn(db, "later", "再想想展会试用期。")
    revised = dict(item, evidence=[ref], corrects=[ref], valid_through="2099-06-30")
    result, _ = run_review(case, actions=[revised, revised])
    assert (result.updated, result.rejected) == (1, 1)
    old, new = read_evidence(db._get_conn(), "alice", "a", [ref, "m0:2"])["memories"]
    assert old["state"] == "corrected" and old["sources"] == new["sources"]
    assert [m["id"] for m in service.short_term.list_active()] == [2]


def test_only_review_prompt_teaches_subjects_and_revisions():
    prompt = MEMORY_DECISION_PROMPT.format(user_name="测试员")
    for field in ("subject_links", "related_subject", '"nature":"belief"', "changes"):
        assert field not in prompt
        assert field in TURN_BATCH_MEMORY_REVIEW_PROMPT
    block, _ = MemoryExtractor.extract_memory_block(prompt)
    episode, = json.loads(block)["actions"]
    assert episode["nature"] == "event" and episode["evidence"] == ["person"]


def test_damaged_reply_does_not_save_a_fragment_and_work_keeps_its_add(case):
    db, service, extractor = case
    turn(db, "1", "完成了材料核对。")
    args = dict(user_id="alice", session_id="a", turn_id="1")
    broken = '{"actions":[{"type":"ADD","tag":"工作","content":"完成了材料核对。","evidence":'
    assert not extractor.execute_block(broken, **args)
    assert not extractor.execute_block("DELETE|工作|删除以前的记忆", **args)
    assert not service.short_term.list_active()
    assert extractor.execute_block('{"actions":[{"type":"ADD","tag":"工作","content":"我完成了材料核对。"}]}',
                                   user_id="alice", session_id="a", turn_id="autonomous") == [1]
    assert service.short_term.get_active(1)["content"] == "我完成了材料核对。"


def test_reply_records_only_episodes_then_review_builds_objects_from_original_turns(case):
    db, service, extractor = case
    conn = db._get_conn()
    name = "周景川也叫阿榆"
    order = "桂桥东库屋面板"
    customer = dict(BELIEF, id="o", subject=order, aspect="订货人", related_subject="周景川",
                    quote="他订了桂桥东库屋面板", content="桂桥东库屋面板由周景川订购。")
    alias = dict(operation="alias", subject="周景川", alias="阿榆", quote=name)
    turn(db, "1", name + "，他订了桂桥东库屋面板。")
    output = dict(actions=[
        dict(EVENT, content="周景川订了桂桥东库屋面板。", quote=customer["quote"], retention="long_term"),
        customer,
    ], subject_links=[alias], changes=[dict(old="m0:1", new="o", relation="corrects")])
    assert extractor.execute_block(json.dumps(output), "alice", session_id="a", turn_id="1") == [1]
    turn(db, "2", "东库签收138米。")
    event = dict(EVENT, content="对方最初告知东库签收138米。", quote="签收138米")
    assert extractor.execute_block(json.dumps({"actions": [event]}), "alice",
                                   session_id="a", turn_id="2") == [2]
    assert [m["nature"] for m in service.short_term.list_active()] == ["event", "event"]
    assert not conn.execute("SELECT 1 FROM subjects").fetchone()
    assert not conn.execute("SELECT 1 FROM memories").fetchone()
    assert not db.get_next_memory_review_batch("alice", "a")

    correction = "刚才说错了，不是138米，是136米。"
    turn(db, "3", correction)  # even without a MEMORY block
    result, prompt = run_review(case, 3, actions=[
        dict(customer, evidence_turn_ids=["T1"], supported_by=["m0:1"]),
        dict(EVENT, content="对方把东库签收量更正为136米。", evidence_turn_ids=["T3"]),
        dict(BELIEF, subject=order, subject_id="@o", aspect="签收量",
             content="桂桥东库实际签收136米。", evidence_turn_ids=["T3"], supported_by=["e1"]),
    ], subject_links=[alias])
    assert correction in prompt and "m0:1 nature=event" in prompt
    assert (result.added, result.updated, result.rejected) == (3, 1, 0)
    person, = subjects.subject_ids(conn, ALICE, "阿榆")
    panel, = subjects.subject_ids(conn, ALICE, order)
    assert panel != person
    assert subjects.endpoints(conn, service.short_term.get_active(3)["memory_uid"]) == (panel, person)
    assert subjects.endpoints(conn, service.short_term.get_active(5)["memory_uid"]) == (panel, None)
    assert supporting_events(conn, ALICE, "m0:5") == ["m0:4"]
    assert not any("138" in m["content"] for m in service.short_term.list_active()
                   if m["nature"] == "belief")
    old, new = read_evidence(conn, "alice", "a", ["m0:2", "m0:5"])["memories"]
    assert "138米" in old["sources"][0]["text"]
    assert [s["text"] for s in new["sources"]] == [correction]


def test_stale_reply_cannot_revise_a_belief_or_add_an_alias_until_review(case):
    db, service, extractor = case
    old = dict(BELIEF, subject="入库单", aspect="签收量", content="入库单签收138米。")
    assert reviewed_turn(case, "1", "入库单签收138米。", [old]) == [1]
    turn(db, "2", "新仓就是西仓。入库单不是138米，是136米。")
    new = dict(old, id="b1", quote="是136米", content="入库单签收136米。")
    change = dict(old="m0:1", new="b1", relation="corrects")
    args = dict(actions=[new], changes=[change], subject_links=[
        dict(operation="alias", subject="西仓", alias="新仓", quote="新仓就是西仓")])
    assert not service.form_actions(**args, source="immediate", user_id="alice",
                                    session_id="a", turn_id="2")
    assert not extractor.execute_block(json.dumps(args), "alice", session_id="a", turn_id="2")
    assert not subjects.subject_ids(db._get_conn(), ALICE, "新仓")
    assert [m["content"] for m in service.short_term.list_active()] == [old["content"]]
    result, _ = run_review(case, actions=[dict(new, evidence_turn_ids=["T1"])], changes=[change])
    assert (result.added, result.updated, result.rejected) == (1, 1, 0)
    assert [m["content"] for m in service.short_term.list_active()] == [new["content"]]


def test_separate_person_two_orders_and_one_correction(case):
    db, service, _ = case
    conn = db._get_conn()
    store = service.short_term
    seller = dict(operation="alias", subject="林远舟", alias="老帆", quote="林远舟就是老帆")
    order = dict(BELIEF, subject="南棚屋面板", aspect="订货人", related_subject="林远舟",
                 content="南棚屋面板订货人是林远舟。", quote="他订了南棚屋面板")
    assert reviewed_turn(case, "1", "林远舟就是老帆。他订了南棚屋面板。", [order],
                     subject_links=[seller]) == [1]
    person, = subjects.subject_ids(conn, ALICE, "林远舟")
    assert subjects.subject_ids(conn, ALICE, "老帆") == [person]
    assert conn.execute("SELECT evidence_id FROM subject_aliases").fetchone()[0] == 1
    south, = subjects.subject_ids(conn, ALICE, "南棚屋面板")
    assert south != person
    amount = dict(BELIEF, subject="南棚屋面板", aspect="签收量", content="南棚签收112米。",
                  quote="签收了112米")
    assert reviewed_turn(case, "2", "南棚这笔按签收量结算，签收了112米。", [
        dict(BELIEF, subject="南棚屋面板", aspect="结算口径", id="basis",
             content="南棚按签收量结算。", quote="按签收量结算"),
        dict(amount, subject_id="@basis")]) == [2, 3]
    assert reviewed_turn(case, "3", "老帆又订了北库的，另算。", [
        dict(order, subject="北库屋面板", related_subject="老帆", content="北库屋面板由老帆订购。",
             quote="老帆又订了北库的")]) == [4]
    north, = subjects.subject_ids(conn, ALICE, "北库屋面板")
    assert conn.execute("SELECT count(*) FROM subjects").fetchone()[0] == 3
    first, second = (store.get_active(i) for i in (1, 4))
    subjects.describe(conn, [first, second])
    for item, primary in ((first, south), (second, north)):
        assert subjects.primary_ref(item) == f"s:{primary}"
        assert subjects.endpoints(conn, item["memory_uid"]) == (primary, person)
        assert "老帆" in subjects.label(item)
    assert not subjects.same_object(conn, ALICE, first["memory_uid"], second["memory_uid"])
    change = dict(old="m0:3", new="new", relation="corrects")
    assert reviewed_turn(case, "4", "南棚签收量刚才报错了，应该是110米。", [
        dict(amount, content="南棚签收110米。", id="new", quote="应该是110米")],
        changes=[change]) == [5]
    assert {m["id"] for m in store.list_active()} == {1, 2, 4, 5}
    assert subjects.endpoints(conn, store.get_active(5)["memory_uid"]) == (south, None)
    old, new = read_evidence(conn, "alice", "a", ["m0:3", "m0:5"])["memories"]
    assert old["state"] == "corrected" and "112米" in old["sources"][0]["text"]
    assert new["changes"] == [{"relation": "corrects", "old": "m0:3"}]
    assert "110米" in new["sources"][0]["text"]
    assert not service.form_actions([amount], source="turn_batch_review", user_id="alice",
                                    session_id="a", turn_id="2")
    assert {m["id"] for m in store.list_active()} == {1, 2, 4, 5}


def test_shared_episode_supports_independent_updates_and_a_whole_group_fact(case):
    db, service, _ = case
    conn = db._get_conn()
    report = "北站和南站都已通电，都还没联网。"
    overall = "观测网的验收资料还没收齐。"
    turn(db, "1", report + overall)
    shared = dict(BELIEF, quote=report, supported_by=["e1"], evidence_turn_ids=["T1"])
    result, _ = run_review(case, actions=[
        dict(EVENT, content=report, quote=report, evidence_turn_ids=["T1"]),
        dict(shared, subject="北站", id="b1", aspect="供电", content="北站已通电。"),
        dict(shared, subject="北站", subject_id="@b1", aspect="联网", content="北站尚未联网。"),
        dict(shared, subject="南站", aspect="供电", content="南站已通电。"),
        dict(shared, subject="南站", aspect="联网", content="南站尚未联网。"),
        dict(BELIEF, subject="观测网", aspect="验收资料", content=overall,
             quote=overall, evidence_turn_ids=["T1"]),
    ])
    assert (result.added, result.rejected) == (6, 0)
    episode, power_n, net_n, power_s, net_s, group = result.memory_ids
    for mid in (power_n, net_n, power_s, net_s):
        assert supporting_events(conn, ALICE, f"m0:{mid}") == [f"m0:{episode}"]
    for name, mids in (("北站", (power_n, net_n)), ("南站", (power_s, net_s)), ("观测网", (group,))):
        sid, = subjects.subject_ids(conn, ALICE, name)
        for mid in mids:
            assert subjects.endpoints(conn, service.short_term.get_active(mid)["memory_uid"]) == (sid, None)

    new, = reviewed_turn(case, "2", "北站刚刚联网了。", [
        dict(BELIEF, subject="北站", aspect="联网", content="北站已联网。",
             quote="北站刚刚联网了", supersedes=[f"m0:{net_n}"]),
    ])
    assert {m["id"] for m in service.short_term.list_active()} == {
        episode, power_n, new, power_s, net_s, group,
    }
    prior, = read_evidence(conn, "alice", "a", [f"m0:{net_n}"])["memories"]
    assert prior["state"] == "superseded" and report in prior["sources"][0]["text"]


def test_review_alias_evidence_relation_and_mentions_survive_promotion(case):
    db, service, _ = case
    conn = db._get_conn()
    turn(db, "1", "吴维就是小吴。只在本条答复中用英文。")
    turn(db, "2", "小吴负责二号机巡检。")
    turn(db, "3", "本周的巡检表已经发出。")
    assignment = dict(BELIEF, id="r", subject="二号机巡检", aspect="负责人",
                      related_subject="小吴", content="二号机巡检由小吴负责。",
                      quote="小吴负责二号机巡检", evidence_turn_ids=["T2"], importance=0.9)
    result, _ = run_review(case, 3, actions=[
        assignment,
        dict(assignment, id="wrong", evidence_turn_ids=["T1"], subject="三号机巡检"),
        dict(BELIEF, lifetime="task", content="对方要求用英文答复。", evidence_turn_ids=["T1"]),
        dict(EVENT, content="小吴接手了二号机巡检。", evidence_turn_ids=["T2"]),
    ], subject_links=[
        dict(operation="alias", subject="吴维", alias="小吴", quote="吴维就是小吴"),
        dict(operation="bind", subject_id="r", memory="e1", quote="小吴负责二号机巡检"),
    ])
    assert (result.added, result.updated, result.rejected) == (2, 2, 2)
    assert not subjects.subject_ids(conn, ALICE, "三号机巡检")
    assert conn.execute("SELECT evidence_id FROM subject_aliases").fetchone()[0] == 1
    rows = conn.execute("SELECT role, evidence_id FROM memory_subjects ORDER BY rowid")
    assert list(map(tuple, rows)) == [("primary", 3), ("related", 3), ("mention", 3)]
    assert service.consolidate_for_dream()["created"] == 1
    item = dict(conn.execute("SELECT * FROM memories WHERE id=1").fetchone())
    subjects.describe(conn, [item])
    assert [obj["name"] for obj in item["subjects"]] == ["二号机巡检", "吴维"]
    assert item["subjects"][1]["role"] == "related"
    assert item["subjects"][1]["aliases"] == ["小吴"]


def test_reassign_one_relationship_without_overwriting_other_roles_or_orders(case):
    db, service, _ = case
    conn = db._get_conn()
    first = dict(BELIEF, subject="一号机", aspect="负责人", related_subject="王斌",
                 quote="一号机由王斌负责", content="一号机负责人为王斌。")
    assert reviewed_turn(case, "1", "一号机由王斌负责，他也是检验人，二号机也由王斌负责。", [
        first, dict(first, aspect="检验人", content="一号机检验人为王斌。", quote="他也是检验人"),
        dict(first, subject="二号机", content="二号机负责人为王斌。", quote="二号机也由王斌负责"),
    ]) == [1, 2, 3]
    replacement = dict(first, id="new", related_subject="王菲", quote="一号机负责人换成王菲",
                       content="一号机负责人为王菲。")
    change = dict(new="new", relation="supersedes")
    for old in ("m0:3", "m0:999"):
        assert reviewed_turn(case, "wrong" + old, replacement["quote"], [replacement],
                         changes=[dict(change, old=old)]) == []
        assert not subjects.subject_ids(conn, ALICE, "王菲")
        assert {m["id"] for m in service.short_term.list_active()} == {1, 2, 3}
    assert reviewed_turn(case, "4", replacement["quote"], [replacement],
                     changes=[dict(change, old="m0:1")]) == [4]
    active = {m["id"]: m for m in service.short_term.list_active()}
    assert set(active) == {2, 3, 4}
    subjects.describe(conn, list(active.values()))
    assert [active[i]["subjects"][1]["name"] for i in (2, 3, 4)] == ["王斌", "王斌", "王菲"]
    window, _ = service.short_term.complete_window([], [], "王斌负责过哪些设备？", person_id="alice")
    now = next(m for m in window if m["id"] == 4)
    assert [(m["id"], m["state"]) for m in now["previous"]] == [(1, "superseded")]
    assert not any(m["id"] == 1 for m in window)


def test_only_alias_and_relationships_do_not_cross_owners(case):
    db, service, _ = case
    conn = db._get_conn()
    alias = dict(operation="alias", subject="林远舟", alias="老帆", quote="林远舟就是老帆")
    turn(db, "1", alias["quote"])
    run_review(case, subject_links=[alias])
    person, = subjects.subject_ids(conn, ALICE, "老帆")
    assert not service.short_term.list_active()
    fact = dict(BELIEF, aspect="订货人", related_subject="林远舟", quote="林远舟订了材料",
                content="林远舟订了材料。")
    for sid, owner in (("b", "bob"), ("g", "conversation:room")):
        turn(db, "2", fact["quote"], sid=sid, person="bob")
        args = dict(source="turn_batch_review", user_id="bob", session_id=sid, turn_id="2")
        assert not service.form_actions([
            dict(fact, related_subject_id=f"s:{person}"), dict(fact, subject_id=f"s:{person}"),
            dict(fact, quote="我记录了这次确认"), dict(fact, evidence=["agent"]),
            dict(fact, related_subject=fact["subject"]), dict(fact, related_subject_id="@missing"),
            dict(fact, lifetime="task"),
        ], subject_links=[alias], **args)
        scope = MemoryScope.from_key(owner)
        assert not subjects.subject_ids(conn, scope, fact["subject"])
        assert not subjects.subject_ids(conn, scope, "老帆")
        assert service.form_actions([fact], **args)
        assert person not in subjects.subject_ids(conn, scope, "林远舟")


def test_revision_rollback_preserves_long_term_evidence_and_allows_retry(case):
    db, service, _ = case
    original = dict(BELIEF, subject="展会", aspect="地点", quote="地点北馆",
                    content="展会地点为北馆。", retention="long_term")
    turn(db, "1", "地点北馆")
    assert service.form_actions([original], source="manual", user_id="alice",
                                session_id="a", turn_id="1")[0].memory_id == 1
    change = dict(old="m1:1", new="b", relation="corrects")
    action = dict(original, id="b", content="展会地点为南馆。", quote="地点应为南馆")
    turn(db, "2", action["quote"])
    args = dict(user_id="alice", session_id="a", turn_id="2", source="turn_batch_review", changes=[change])
    conn = service.short_term._get_conn()
    conn.execute("""CREATE TEMP TRIGGER fail_retirement BEFORE UPDATE OF status ON memories
                    BEGIN SELECT RAISE(ABORT, 'simulate failed retirement'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="failed retirement"):
        service.form_actions([action], **args)
    conn.execute("DROP TRIGGER fail_retirement")
    assert not conn.in_transaction
    assert not conn.execute("SELECT id FROM memories0").fetchall()
    assert not conn.execute("SELECT * FROM memory_links").fetchall()
    assert conn.execute("SELECT status FROM memories").fetchone()[0] == "active"
    assert conn.execute("SELECT COUNT(*) FROM memory_subjects").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM memory_evidence_links").fetchone()[0] == 1
    assert service.form_actions([action], **args)[0].memory_id == 1
    service.form_actions([action], **args)
    assert not service.form_actions([original], source="turn_batch_review", user_id="alice",
                                    session_id="a", turn_id="1")
    assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
    assert conn.execute("SELECT reinforcement_count FROM memories0").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM memory_links").fetchone()[0] == 1


def test_review_recovers_only_missing_relation_from_old_original(case):
    db, service, _ = case
    conn = db._get_conn()
    original = "许宁策划春展，春展五月开幕。"
    turn(db, "intro", original)
    service.form_actions([dict(EVENT, quote=original, content="许宁策划春展。")],
                         source="immediate", user_id="alice", session_id="a", turn_id="intro")
    run_review(case, actions=[
        dict(BELIEF, subject="春展", aspect="日期", content="春展五月开幕。",
             evidence_turn_ids=["T1"], supported_by=["m0:1"]),
        dict(BELIEF, subject="许宁", aspect="工作", content="许宁从事策划工作。",
             evidence_turn_ids=["T1"], supported_by=["m0:1"]),
    ])
    service.short_term.find_similar = Mock(return_value=[])
    edge = dict(BELIEF, subject="春展", subject_id="s:1", aspect="策划人", prior_event="m0:1",
                related_subject="许宁", related_subject_id="s:2", quote="许宁策划春展",
                content="春展由许宁策划。")
    turn(db, "later", "许宁和春展的情况呢？")
    result, prompt = run_review(case, actions=[
        dict(edge, prior_event="m0:999"), dict(edge, quote="许宁负责春展"),
        dict(edge, quote="许宁策划春展。"), edge,
    ])
    assert "历史原话=" in prompt
    assert result.added == 1 and result.rejected_relations == 3
    mid, = result.memory_ids
    assert supporting_events(conn, ALICE, f"m0:{mid}") == ["m0:1"]
    assert service.short_term.get_active(mid)["evidence_time"] == db.get_message_created_at(1, "a")
    reviewed_turn(case, "change", "春展策划人换成陈澜。", [
        dict(BELIEF, subject="春展", aspect="策划人", related_subject="陈澜",
             content="春展由陈澜策划。", quote="春展策划人换成陈澜", supersedes=[f"m0:{mid}"]),
    ])
    turn(db, "again", "许宁和春展呢？")
    result, prompt = run_review(case, actions=[dict(edge, content="许宁是春展的策划人。")])
    assert "历史原话=" in prompt and result.added == 0 and result.rejected_relations == 1


def test_recovered_edge_can_supersede_an_existing_relationship(case):
    db, service, _ = case
    reviewed_turn(case, "first", "Ann curates Expo. Bob is a painter.", [
        dict(BELIEF, subject="Expo", aspect="curator", related_subject="Ann",
             quote="Ann curates Expo", content="Ann curates Expo."),
        dict(BELIEF, subject="Bob", aspect="job", content="Bob is a painter."),
    ])
    reviewed_turn(case, "later", "Bob curates Expo.", [dict(EVENT, content="Bob curates Expo.")])
    turn(db, "review", "Expo, Bob and Ann")
    result, prompt = run_review(case, actions=[
        dict(BELIEF, subject="Expo", subject_id="s:1", aspect="curator", related_subject="Bob",
             related_subject_id="s:3", quote="Bob curates Expo", content="Bob curates Expo.",
             prior_event="m0:3", supersedes=["m0:1"])
    ])
    assert '历史原话="Bob curates Expo."' in prompt
    assert result.rejected_relations == 0 and result.added == 1
    previous, = read_evidence(db._get_conn(), "alice", "a", ["m0:1"])["memories"]
    assert previous["state"] == "superseded" and "Ann curates" in previous["sources"][0]["text"]
    assert supporting_events(db._get_conn(), ALICE, "m0:4") == ["m0:3"]


def test_review_reuses_isolated_alias_and_reports_failed_edges(case, caplog):
    db, service, _ = case
    conn = db._get_conn()
    turn(db, "intro", "许宁也叫小柠。春展五月开幕。")
    first, _ = run_review(case, actions=[
        dict(BELIEF, subject="春展", aspect="日期", content="春展五月开幕。", evidence_turn_ids=["T1"])
    ], subject_links=[dict(operation="alias", subject="许宁", alias="小柠", quote="许宁也叫小柠")])
    person, = subjects.subject_ids(conn, ALICE, "小柠")
    show, = subjects.subject_ids(conn, ALICE, "春展")
    assert set(first.isolated_subjects) == {f"s:{person}", f"s:{show}"}
    assert first.rejected_relations == 0
    turn(db, "later", "春展由小柠策划。")
    edge = dict(BELIEF, subject="春展", subject_id=f"s:{show}", aspect="策划人",
                related_subject="许宁", related_subject_id=f"s:{person}",
                quote="春展由小柠策划", evidence_turn_ids=["T1"], content="春展由许宁策划。")
    second, prompt = run_review(case, actions=[
        dict(edge, related_subject_id="s:900"), dict(edge, quote="另一段未说过的话"),
        dict(edge, evidence=["agent"]), edge,
    ])
    assert f"s:{person} 许宁（又称小柠）" in prompt and "保持独立" in prompt
    assert second.rejected == second.to_dict()["rejected_relations"] == 3
    assert "unknown or mismatched subject" in caplog.text and "invalid turn or quote" in caplog.text
    assert second.added == 1 and not second.isolated_subjects
    saved = service.short_term.get_active(second.memory_ids[0])
    assert subjects.endpoints(conn, saved["memory_uid"]) == (show, person)


def test_replay_new_relation_wrong_name_and_rebinding_keep_direction(case):
    db, service, _ = case
    conn = db._get_conn()
    statement = "许宁策划春展，秋展尚未布置。"
    relation = dict(BELIEF, subject="春展", subject_id="new", aspect="策划人",
                    related_subject="许宁", related_subject_id="new",
                    content="春展的策划人是许宁。", quote="许宁策划春展")
    turn(db, "1", statement)
    args = dict(source="turn_batch_review", user_id="alice", session_id="a", turn_id="1")
    for _ in range(2):
        assert service.form_actions([relation], **args)[0].memory_id == 1
    assert conn.execute("SELECT count(*) FROM subjects").fetchone()[0] == 2
    assert not service.form_actions([
        dict(relation, related_subject="罗兰", related_subject_id="s:2"),
        dict(relation, related_subject="罗兰", quote="罗兰策划春展"),
        dict(relation, subject="秋展", subject_id="s:1"),
    ], **args)
    assert service.form_actions([dict(BELIEF, subject="秋展", aspect="进度", content="秋展尚未布置。")],
                                **args)[0].memory_id == 2
    turn(db, "2", "许宁策划的是秋展，刚才写错了。")
    result, _ = run_review(case, 2, subject_links=[
        dict(operation="bind", memory="m0:1", subject_id="s:3", quote="许宁策划的是秋展"),
        dict(operation="bind", memory="m0:1", subject_id="s:2", quote="许宁策划的是秋展")])
    assert (result.updated, result.rejected) == (1, 1)
    order = service.short_term.get_active(1)
    assert subjects.endpoints(conn, order["memory_uid"]) == (3, 2)
    subjects.describe(conn, [order])
    assert subjects.primary_ref(order) == "s:3"
    assert order["subjects"][1]["name"] == "许宁"
    assert order["subject"] == "春展"  # original wording remains auditable


def _dream2_note(db, name, text, messages, state="current"):
    from xiaomei_brain.consciousness.dream.dream2 import _stage

    with db._get_conn() as conn:
        sid = subjects.identify(conn, ALICE, name, create=True)
        assert _stage(conn, ALICE, dict(
            subject_id=f"s:{sid}", aspect="总体安排", content=text, state=state,
            supports=[("message", str(mid)) for mid in messages],
        ))


def test_dream2_context_separates_inferences_and_preserves_fact_budget(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import (
        _render_memory_view, _SYNTHESIS_TOKENS,
    )
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.memory.history_read import read_source

    db, service, _ = case
    reviewed_turn(case, "one", "冬展周五开放。", [
        dict(BELIEF, subject="冬展", aspect="时间", content="冬展周五开放。"),
    ])
    first = db._get_conn().execute("SELECT id FROM messages WHERE role='user'").fetchone()[0]
    other = db.log("a", "user", "需要志愿者引导入场。", "alice")
    _dream2_note(db, "冬展", "先前推测", [first, other])
    _dream2_note(db, "冬展", "入场安排可能影响开幕。", [first, other], "pending")
    now = db.log("a", "user", "冬展进展如何？", "alice")
    clues = []
    recent, long = service.short_term.complete_window(
        [], [], "冬展进展如何？", person_id="alice", session_id="a", before_id=now, clues=clues)
    assert not any(m["belief_level"] == "synthesis" for m in recent + long)
    mem = SimpleNamespace(short_term_memories=recent, recalled_memories=long, recall_clues=clues)
    si, shown = SimpleNamespace(memory=mem), []
    lines = _render_memory_view(si, shown=shown)
    end = lines.index("</综合认知>") + 1
    summary = "\n".join(lines[:end])
    assert "先前推测" not in summary and "推断，待核实" in summary
    assert f"msg:{first}、msg:{other}" in summary and "history_read" in summary
    assert "入场安排可能影响开幕" in summary and "m0:" not in summary
    assert estimate_tokens(summary) <= _SYNTHESIS_TOKENS
    assert shown[0]["kind"] == "synthesis" and len(shown) == 2
    agent = SimpleNamespace(conversation_db=db)
    ctx = SimpleNamespace(person_id="alice", session_id="a", turn_id="now")
    assert [read_source(agent, ctx, ref)["text"] for ref in shown[0]["original_refs"]] == [
        "冬展周五开放。", "需要志愿者引导入场。",
    ]
    assert "冬展周五开放" in "\n".join(lines[end:])
    assert "综合认知" not in "\n".join(_render_memory_view(si, short=False))
    assert _render_memory_view(si, budget=0) == lines[:end]
    mem.recall_clues = [m for m in clues if m.get("belief_level") != "synthesis"]
    assert _render_memory_view(si) == lines[end:]
    mem.recall_clues.append(dict(shown[0], content="极长" * _SYNTHESIS_TOKENS))
    limited = []
    assert _render_memory_view(si, shown=limited) == lines[end:]
    assert limited == shown[1:]


def test_dream2_auto_recall_checks_both_speakers_without_widening_search(case):
    from xiaomei_brain.memory import history
    db, service, _ = case
    reviewed_turn(case, "one", "冬展周五开放。", [
        dict(BELIEF, subject="冬展", aspect="时间", content="冬展周五开放。"),
    ])
    reply = db.log("a", "assistant", "冬展：我会再核实。", "alice")
    _dream2_note(db, "冬展", "我答应过核实，未确认结果。", [1, reply])
    now = db.log("a", "user", "冬展进展如何？", "alice")
    clues = []
    service.short_term.complete_window(
        [], [], "冬展进展如何？", person_id="alice", session_id="a", before_id=now, clues=clues)
    view, = [row for row in clues if row.get("kind") == "synthesis"]
    assert view["original_refs"] == ["msg:1", f"msg:{reply}"]
    assert view["basis"] == "inferred"
    page = history.search_history(db._get_conn(), person_id="alice", session_id="a", turn_id="", query="冬展")
    assert page["messages"] and all(m["source"] == "person" for m in page["messages"])


def test_dream2_context_follows_only_visible_object_and_evidence_links(case):
    db, service, _ = case
    conn = db._get_conn()
    conn.execute("INSERT INTO conversation_sessions(session_id,scope_type,scope_id,created_at,updated_at) "
                 "VALUES ('new','person','alice',1,1)")
    conn.commit()
    reviewed_turn(case, "start", "小宁策划春展，开放还要协调。", [
        dict(BELIEF, subject="春展", related_subject="小宁", aspect="策划人",
             quote="小宁策划春展", content="小宁策划春展。"),
    ])
    first = conn.execute("SELECT id FROM messages WHERE role='user'").fetchone()[0]
    second = db.log("a", "user", "场地有限。", "alice")
    third = db.log("a", "user", "需要协调志愿者。", "alice")
    foreign = db.log("b", "user", "别人的材料。", "bob")
    _dream2_note(db, "小宁", "小宁可能需要协助。", [second, third])
    _dream2_note(db, "开放计划", "开放需要协调人手。", [first, third])
    _dream2_note(db, "夏展", "无关项目。", [second, third])
    _dream2_note(db, "春展", "越权依据。", [first, second, foreign])
    now = db.log("new", "user", "春展怎么样？", "alice")

    def lookup(session="new", before=now):
        clues = []
        service.short_term.complete_window([], [], "春展怎么样？", person_id="alice",
                                           session_id=session, before_id=before, clues=clues)
        return {m["subject"]: m["discovered_via"] for m in clues if m.get("belief_level") == "synthesis"}

    assert lookup() == {"小宁": "关联对象", "开放计划": "共同证据"}
    assert not lookup("b") and not lookup("g") and not lookup(before=None)
    # A superseded overview must not resurface via its old, shared citation.
    _dream2_note(db, "开放计划", "新版安排。", [second, third])
    assert lookup() == {"小宁": "关联对象"}
    conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='a'")
    conn.commit()
    assert not lookup()


def test_reverse_discovery_is_scoped_transient_and_follows_promotions(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
    from xiaomei_brain.tools.execution_context import bind_tool_execution
    from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
    db, service, _ = case
    conn = db._get_conn()
    store = service.short_term
    conn.execute("INSERT INTO conversation_sessions(session_id,scope_type,scope_id,created_at,updated_at) "
                 "VALUES ('new','person','alice',1,1)")
    conn.commit()
    reviewed_turn(case, "one", "冬展也叫冰节，计划周五开放。北馆开幕式定在11点。", [
        dict(BELIEF, subject="冬展", aspect="开放", content="冬展周五开放。"),
        dict(BELIEF, subject="北馆开幕式", aspect="时间", content="北馆开幕式11点开始。"),
    ], subject_links=[dict(operation="alias", subject="冬展", alias="冰节", quote="冬展也叫冰节")])
    reviewed_turn(case, "two", "冰节首场放出72张票，票价没定。另一个夏展有93人。", [
        dict(BELIEF, subject="冬展首场", aspect="名额", content="冬展首场发放72张票。", importance=.95),
        dict(BELIEF, subject="冬展首场", aspect="票价", state="pending", content="冬展首场票价未知。"),
        dict(BELIEF, subject="夏展", aspect="人数", content="夏展有93人。"),
    ])
    assert service.consolidate_for_dream()["created"] == 1
    raw = db.log("a", "user", "冰节还有一个新安排。", "alice")
    db.log("g", "user", "冰节的群内信息", "alice")
    db.log("b", "user", "冰节的另一位发言人", "bob")
    now = db.log("new", "user", "冬展首场？", "alice", metadata={"turn_id": "now"})
    query = "冬展情况怎样？"
    clues = []
    recent, long = store.complete_window([], [], query, person_id="alice", session_id="new",
                                         before_id=now, clues=clues)
    assert [m["id"] for m in recent] == [1] and not long
    assert [c["origin_ref"] for c in clues if "id" not in c] == [f"msg:{raw}"]
    facts = {c["aspect"]: c for c in clues if "aspect" in c}
    assert facts["时间"]["discovered_via"] == "共同证据"
    assert facts["名额"]["discovered_via"] == "相关原话"
    assert facts["名额"]["memory_layer"] == "long_term"
    si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=recent, recall_clues=clues))
    shown = []
    prompt = "\n".join(_render_memory_view(si, shown=shown))
    assert "72张票" in prompt and "待核实" in prompt and "93人" not in prompt
    assert "夏展" in prompt and "未展开" in prompt
    assert "新安排" not in prompt and f"msg:{raw}" in prompt
    assert not any(m["subject"] == "夏展" for m in shown)
    assert "72张票" not in "\n".join(_render_memory_view(si, long=False))
    assert not _render_memory_view(si, short=False, long=False)
    agent = SimpleNamespace(short_term_memory=store, longterm_memory=service.long_term)
    search = create_memory_search_tools(agent)[0]
    with bind_tool_execution(tool_call_id="c", tool_name="memory_search", arguments={}, artifact_callback=None,
                             person_id="alice", session_id="new", turn_id="now"):
        result = search.execute(query=query)
        assert "72张票" in result and f"msg:{now}" not in result
        focused = search.execute(query=query, subject_ref="s:1")
        assert "72张票" not in focused and "夏展" not in focused
    assert not conn.execute("SELECT 1 FROM memory_subjects WHERE role='related'").fetchone()
    for sid in ("g", "b"):
        store.complete_window([], [], query, person_id="alice", session_id=sid, clues=clues)
        assert not clues


@pytest.mark.parametrize("promote", [False, True])
def test_uncovered_episode_is_visible_before_review_without_a_semantic_hit(case, promote):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
    from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
    from xiaomei_brain.tools.execution_context import bind_tool_execution

    db, service, _ = case
    store = service.short_term
    reviewed_turn(case, "plan", "冬展也叫冰节，开幕地点待定。", [
        dict(BELIEF, subject="冬展", aspect="地点", state="pending", content="开幕地点待定。"),
    ], subject_links=[dict(operation="alias", subject="冬展", alias="冰节", quote="冬展也叫冰节")])
    with closing(PeopleStore(db.db_path)) as people:
        people.ensure_session("later", "person", "alice")
    for tid, sid, person, text in [
        ("new", "later", "alice", "冰节的开幕式改到北馆。"),
        ("private", "b", "bob", "冰节的另一位联系人。"),
        ("chat", "g", "alice", "冰节的群内通知。"),
    ]:
        turn(db, tid, text, sid, person)
        service.form_actions([dict(EVENT, quote=text, content=text, importance=.95 if tid == "new" else .2)],
                             source="immediate", user_id=person, session_id=sid, turn_id=tid)
    if promote:
        assert service.consolidate_for_dream()["created"] == 1
    ref = "m1:1" if promote else "m0:2"
    query = "冬展怎么样？"
    clues = []
    short, long = store.complete_window([], [], query, person_id="alice", session_id="a", clues=clues)
    assert [x["origin_ref"] for x in clues] == ["msg:3"]
    si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=short, recalled_memories=long, recall_clues=clues))
    shown = []
    view = "\n".join(_render_memory_view(si, shown=shown))
    assert view.count("开幕式改到北馆") == 1 and f"[{ref}]" in view and "msg:3" in view
    assert "尚未归纳" in view and "待定" in view and len(shown) == 2
    assert "北馆" not in "\n".join(_render_memory_view(si, short=promote, long=not promote))
    assert not subjects.endpoints(db._get_conn(), clues[0]["memory_uid"])[0]
    agent = SimpleNamespace(short_term_memory=store, longterm_memory=service.long_term)
    with bind_tool_execution(tool_call_id="c", tool_name="memory_search", arguments={}, artifact_callback=None,
                             person_id="alice", session_id="a", turn_id="now"):
        result = create_memory_search_tools(agent)[0].execute(query=query)
        assert result.count("开幕式改到北馆") == 1 and f"[{ref}]" in result
    store.complete_window([], [], query, person_id="alice", session_id="a", before_id=3, clues=clues)
    assert not clues


def test_same_message_can_support_a_belief_and_an_uncovered_episode(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
    db, service, _ = case
    store = service.short_term
    text = "云桥展会在周五开幕，门票改到北门领取。"
    turn(db, "t", text)
    service.form_actions([
        dict(EVENT, content="主办方说周五开幕。", quote="周五开幕"),
        dict(EVENT, id="e2", content="领票在北门。", quote="门票改到北门领取"),
    ], source="immediate", user_id="alice", session_id="a", turn_id="t")
    run_review(case, actions=[dict(BELIEF, subject="云桥展会", aspect="开幕日", content="开幕日周五。",
                                   supported_by=["m0:1"], evidence_turn_ids=["T1"])])
    assert supporting_events(db._get_conn(), ALICE, "m0:3") == ["m0:1"]
    for seeds in ([], [dict(store.get_active(2), semantic_match=.99)]):
        clues = []
        items, _ = store.complete_window(seeds, [], "云桥展会", person_id="alice", session_id="a", clues=clues)
        assert {m["id"] for m in clues} == (set() if seeds else {2})
        si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=items, recall_clues=clues))
        shown = []
        view = "\n".join(_render_memory_view(si, shown=shown))
        assert "开幕日周五" in view and view.count("领票在北门") == 1
        assert [m["id"] for m in shown].count(2) == 1
    assert link_support(db._get_conn(), ALICE, "m0:2", "m0:3")
    store.complete_window([], [], "云桥展会", person_id="alice", session_id="a", clues=clues)
    assert not clues


def test_uncovered_episode_overflow_keeps_refs_out_of_shown_facts():
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view

    clues = [dict(nature="event", memory_layer="short_term", memory_uid=str(i), id=i,
                  created_at=i, origin_ref=f"msg:{i}", content="临时调整。" * 22) for i in range(1, 10)]
    si = SimpleNamespace(memory=SimpleNamespace(recall_clues=clues))
    shown = []
    view = "\n".join(_render_memory_view(si, shown=shown))
    assert 0 < len(shown) < len(clues) and shown[0]["id"] == 9
    assert "未展开经历（memory_evidence）" in view and estimate_tokens(view) <= 3000
    assert view.count("[m0:") == len(shown)
    assert all(f'[m0:{m["id"]}]' in view for m in shown)


def test_reverse_discovery_does_not_revive_old_or_unavailable_facts(case):
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
    db, service, _ = case
    store = service.short_term
    first = dict(BELIEF, subject="白塔首班", aspect="发车", content="白塔首班原定8点。")
    reviewed_turn(case, "one", "白塔发车，白塔首班原定8点。", [
        dict(BELIEF, subject="白塔", aspect="位置", content="白塔站在西边。"), first])
    reviewed_turn(case, "two", "白塔首班改为9点。", [
        dict(first, content="白塔首班改为9点。", corrects=["m0:2"])])
    clues = []
    query = "白塔"
    args = dict(person_id="alice", session_id="a", clues=clues)
    rows, _ = store.complete_window([], [], query, **args)
    assert [m["id"] for m in clues] == [3]
    si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=rows, recall_clues=clues))
    prompt = "\n".join(_render_memory_view(si))
    assert "9点" in prompt and "8点" not in prompt
    conn = db._get_conn()
    conn.execute("UPDATE memories0 SET valid_until=1 WHERE id=3")
    conn.commit()
    store.complete_window([], [], query, **args)
    assert not clues
    mid = db.log("a", "user", "白塔有额外安排。", "alice")
    store.complete_window([], [], query, **args)
    assert clues == [dict(origin_ref=f"msg:{mid}")]
    si.memory.short_term_memories = []
    prompt = "\n".join(_render_memory_view(si, budget=320))
    assert f"msg:{mid}" in prompt and "额外安排" not in prompt and estimate_tokens(prompt) <= 320
    conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='a'")
    conn.commit()
    store.complete_window([], [], query, **args)
    assert not clues


def test_alias_window_balances_two_orders_without_vectors_or_a_second_hop(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import (
        _render_short_term_memories, _render_longterm_memories,
    )
    db, service, _ = case
    store = service.short_term
    orders = []
    for name, price, length in (("南仓屋面板", 86, 152), ("北厂墙面板", 94, 85)):
        fact = dict(BELIEF, subject=name)
        orders.extend([
            dict(fact, aspect="订货人", related_subject="贺启安", quote=f"贺启安订了{name}",
                 content=f"{name}由贺启安订购。"),
            dict(fact, aspect="单价", importance=0.9, content=f"{name}每米{price}元。"),
            dict(fact, aspect="数量", content=f"{name}数量为{length}米。"),
        ])
    text = "贺启安就是阿槐。贺启安订了南仓屋面板和北厂墙面板，贺启安订了北厂墙面板。南仓屋面板交给运输队。"
    reviewed_turn(case, "order", text, orders + [
        dict(BELIEF, subject="南仓屋面板", aspect="承运方", related_subject="运输队",
             quote="南仓屋面板交给运输队", content="南仓屋面板由运输队承运。"),
        dict(BELIEF, subject="运输队", aspect="地址", content="运输队地址在西路。"),
    ], subject_links=[dict(operation="alias", subject="贺启安", alias="阿槐", quote="贺启安就是阿槐")])
    assert service.consolidate_for_dream()["created"] == 2
    reviewed_turn(case, "fix", "南仓回单改为149米。", [
        dict(orders[2], content="南仓实际签收149米。", corrects=["m0:3"]),
        *[dict(orders[2], aspect=f"备注{i}", content=f"南仓备注第{i}项。") for i in range(10)],
    ])
    service.long_term._embed_batch.reset_mock()
    query = "阿槐两单的数量和单价分别多少，152米怎么回事？"
    short, long = store.complete_window([], [], query, person_id="alice")
    assert len(short) == 15  # includes the carrier relationship, not the carrier's address
    assert {1, 4, 6, 9} <= {m["id"] for m in short}
    assert {m["id"] for m in long} == {1, 2}
    si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=short, recalled_memories=long))
    current, old = "\n".join(_render_short_term_memories(si)).split("【历史认知（已失效）】")
    assert "152米" not in current and "149米" in current and "85米" in current
    assert "m0:3" in old and "已纠正" in old and "152米" in old and "m0:9" in old
    assert current.count("南仓屋面板由运输队承运。") == 1
    assert "未展开关联：承运方" not in current and "运输队地址" not in current
    pivot = f's:{subjects.subject_ids(db._get_conn(), ALICE, "南仓屋面板")[0]}'
    assert pivot in current
    from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
    agent = SimpleNamespace(short_term_memory=store, longterm_memory=service.long_term, user_id="alice")
    lookup = create_memory_search_tools(agent)[0]
    result = lookup.execute(query="谁承运，地址在哪？", subject_ref=pivot)
    assert "运输队地址在西路" in result and "北厂墙面板" not in result
    agent.user_id = "bob"
    assert "没有找到" in lookup.execute(query="谁承运？", subject_ref=pivot)
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
    limited = "\n".join(_render_memory_view(si, budget=520))
    assert estimate_tokens(limited) <= 520 and "仅展示部分" in limited
    assert "南仓屋面板" in limited and "北厂墙面板" in limited
    prices = "\n".join(_render_longterm_memories(si))
    assert "86元" in prices and "94元" in prices and "阿槐" in current
    candidates = store.recall(query, person_id="alice", session_id="fresh", query_vector=[1., 0.])
    warm, _ = store.complete_window(candidates, [], query, person_id="alice", query_vector=[1., 0.])
    assert {1, 4, 6, 9} <= {m["id"] for m in warm}
    assert 7 in {m["id"] for m in warm} and 8 not in {m["id"] for m in warm}
    assert store.complete_window(short, long, query, person_id="bob") == ([], [])
    assert store.complete_window([], [], query, person_id="conversation:room") == ([], [])
    service.long_term._embed_batch.assert_not_called()


def test_document_relationship_is_visible_without_traversing_past_its_owner(case):
    db, service, _ = case
    store = service.short_term
    reviewed_turn(case, "show", "开幕展由林岚策划。展馆在东街。", [
        dict(BELIEF, subject="开幕展", aspect="策划人", related_subject="林岚",
             quote="开幕展由林岚策划", content="开幕展由林岚策划。"),
        dict(BELIEF, subject="展馆", aspect="地址", content="展馆在东街。"),
    ])
    text = "开幕展在展馆举行。"
    body = json.dumps({"content": text}, ensure_ascii=False)
    mid = str(db.log("a", "tool", body, "alice", tool_name="read_document"))
    selector = f"tool_result:{mid}"
    result = service.form_actions([
        dict(BELIEF, subject="开幕展", aspect="场地", related_subject="展馆", basis="observed",
             importance=0.9, quote=text, content=text, evidence=[selector], evidence_turn_ids=["doc"]),
    ], source="dream_review", user_id="alice", session_id="a",
        review_messages=[dict(id=mid, role="tool", content=body)],
        evidence_by_turn={"doc": ((selector, mid),)})
    assert len(result) == 1

    def window(query):
        short, long = store.complete_window([], [], query, person_id="alice")
        return {m["content"] for m in short + long}

    for promoted in (False, True):
        if promoted:
            assert service.consolidate_for_dream()["created"] == 1
        assert window("林岚") == {"开幕展由林岚策划。", text}
        assert "展馆在东街。" in window("开幕展")
        assert "开幕展由林岚策划。" in window("展馆")

    conn = db._get_conn()
    conn.execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='a'")
    conn.commit()
    assert text not in window("林岚")
    assert "展馆在东街。" not in window("开幕展")


def test_branch_hints_ignore_pending_expired_conflicted_and_retracted_edges(case):
    db, service, _ = case
    facts = [
        ("展览", "策划人", "许宁"), ("展览", "场地", "东馆"),
        ("展览", "场地", "西馆"), ("展览", "主持人", "杨林"),
        ("展览", "承办方", "明月社"), ("展览", "顾问", "孙岚"),
    ]
    for i, (subject, aspect, target) in enumerate(facts):
        text = f"{subject}的{aspect}是{target}。"
        fact = dict(BELIEF, subject=subject, aspect=aspect, related_subject=target,
                    quote=text, content=text, state="pending" if i == 3 else "current")
        if i == 2:
            fact["conflicts"] = ["m0:2"]
        assert reviewed_turn(case, str(i), text, [fact]) == [i+1]
    conn = db._get_conn()
    conn.execute("UPDATE memories0 SET valid_until=1 WHERE id=5")
    conn.execute("UPDATE memory_subjects SET retired_at=1 WHERE role='related' AND "
                 "memory_uid=(SELECT memory_uid FROM memories0 WHERE id=6)")
    conn.commit()
    seeds = [dict(r) for r in conn.execute("SELECT * FROM memories0")]
    for hits in ([], seeds):
        rows, _ = service.short_term.complete_window(hits, [], "许宁", person_id="alice")
        assert [r["id"] for r in rows] == [1]
        assert "未展开" not in subjects.label(rows[0])


def test_two_orders_complete_across_tiers_without_stale_or_unrelated_filler(case):
    from xiaomei_brain.consciousness.workspace.inject_consciousness_v3 import _join_sections
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
    from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
    db, service, _ = case
    store = service.short_term
    text = "罗棠舟又叫小桨。罗棠舟订了画册，罗棠舟订了帆布袋。"
    actions = [dict(EVENT, content="备货时帆布袋数量尚未给出。")]
    for name, facts in (
        ("画册", ("按验收合格册数", "每册38元", "142册", "已收1600元", "快递费未定")),
        ("帆布袋", ("按实际发货个数", "24元含运费", "63个", "已收500元")),
    ):
        actions.append(dict(BELIEF, subject=name, aspect="订购人", related_subject="罗棠舟",
                            quote=f"罗棠舟订了{name}", content=f"罗棠舟订了{name}。"))
        for aspect, content in zip(("依据", "单价", "数量", "付款", "快递费"), facts):
            actions.append(dict(BELIEF, subject=name, aspect=aspect, content=content,
                                importance=0.9 if aspect == "单价" else 0.5,
                                supported_by=["e1"] if name == "帆布袋" and aspect in {"单价","付款"} else []))
    reviewed_turn(case, "order", text, actions, subject_links=[
        dict(operation="alias", subject="罗棠舟", alias="小桨", quote="罗棠舟又叫小桨")])
    store._get_conn().execute("UPDATE memories0 SET expires_at=1")
    store._get_conn().commit()
    assert service.consolidate_for_dream()["created"] == 2
    reviewed_turn(case, "other", "另一家客户。", [dict(EVENT, content="另一家客户同样订了帆布袋。")])
    query = "小桨两笔分别怎么算？"
    recent, permanent = store.complete_window(store.recall(query, person_id="alice"), [],
                                              query, person_id="alice")
    si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=recent, recalled_memories=permanent,
                                               important_memories=permanent))
    shown = []
    section = ("memory_view", _render_memory_view)
    prompt = _join_sections(si, section, memory_rows=shown)
    assert len(shown) == 11 and len({m["memory_uid"] for m in shown}) == 11
    assert "另一家客户" not in prompt and "尚未给出" not in prompt
    for name in ("142册", "63个", "每册38元", "24元含运费", "已收1600元", "已收500元", "快递费未定"):
        assert prompt.count(name) == 1
    assert "[m0:" in prompt and "[m1:" in prompt
    si._context_config = SimpleNamespace(prompt_sections={"long_term_memories": False})
    assert "每册38元" not in _join_sections(si, section)
    si._context_config.prompt_sections = {"short_term_memories": False}
    assert "142册" not in _join_sections(si, section)

    agent = SimpleNamespace(short_term_memory=store, longterm_memory=service.long_term, memory_scope_id="alice")
    search = create_memory_search_tools(agent)[0]
    ref = "s:" + str(subjects.subject_ids(db._get_conn(), ALICE, "帆布袋")[0])
    result = search.execute(query="核对", subject_ref=ref)
    assert "63个" in result and "24元含运费" in result and "142册" not in result
    recent, permanent = store.complete_window(store.recall("画册", person_id="alice"), [],
                                              "画册", person_id="alice")
    assert all("帆布袋" not in m["content"] for m in recent + permanent)
    agent.memory_scope_id = "bob"
    assert "没有找到" in search.execute(query="核对", subject_ref=ref)


def test_directed_search_pages_beyond_automatic_facet_limit(case):
    from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
    db, service, _ = case
    turn(db, "check", "冷却机组的36个部件已检修。")
    service.form_actions([dict(BELIEF, subject="冷却机组", aspect=f"部件{i}", content=f"第{i}号部件已检修。")
                          for i in range(36)], source="turn_batch_review", user_id="alice",
                         session_id="a", turn_id="check")
    ref = "s:" + str(subjects.subject_ids(db._get_conn(), ALICE, "冷却机组")[0])
    tool = create_memory_search_tools(SimpleNamespace(
        short_term_memory=service.short_term, memory_scope_id="alice"))[0]
    first = tool.execute(query="检修", subject_ref=ref)
    second = tool.execute(query="检修", subject_ref=ref, offset=20)
    assert "offset=20" in first and "下一页" not in second
    for i in range(1, 37):
        assert (first + second).count(f"[m0:{i}]") == 1


def test_legacy_bindings_get_no_guessed_role_or_rewritten_evidence():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("""CREATE TABLE memory_subjects (
            memory_uid TEXT, subject_id INTEGER, evidence_id INTEGER, created_at REAL,
            retired_at REAL, retired_by INTEGER)""")
        conn.execute("INSERT INTO memory_subjects VALUES ('legacy', 7, 15, 100, NULL, NULL)")
        subjects.ensure_roles(conn)
        subjects.ensure_roles(conn)
        assert conn.execute("SELECT memory_uid,subject_id,evidence_id,created_at,retired_at,retired_by,role FROM memory_subjects").fetchone() == (
            "legacy", 7, 15, 100, None, None, None)
        assert subjects.endpoints(conn, "legacy") == (7, None)
        conn.execute("INSERT INTO memory_subjects(memory_uid,subject_id,evidence_id,created_at,retired_at,retired_by,role) VALUES ('legacy', 8, 16, 101, NULL, NULL, NULL)")
        assert subjects.endpoints(conn, "legacy") == (None, None)


def test_review_separates_report_from_confirmation_and_does_not_use_alias_in_content(case):
    db, service, _ = case
    turn(db, "1", "林远舟就是老帆。他订了南棚屋面板。")
    turn(db, "2", "厂家暂报116米，还没有签字。")
    turn(db, "3", "南棚现场实际签收112米。只在此次答复中列三项。")
    item = dict(BELIEF, subject="南棚屋面板", aspect="现场签收量")
    result, _ = run_review(case, 3, actions=[
        dict(item, id="o", aspect="订货人", related_subject="林远舟", evidence_turn_ids=["T1"],
             quote="他订了南棚屋面板", content="林远舟订购了南棚屋面板。"),
        dict(EVENT, content="厂家暂报南棚屋面板116米。", quote="厂家暂报116米",
             evidence_turn_ids=["T2"]),
        dict(item, id="p", subject_id="@o", state="pending", evidence_turn_ids=["T2"],
             quote="还没有签字", content="南棚实际签收量尚未确定。", supported_by=["e1"]),
        dict(item, id="b", subject_id="@o", evidence_turn_ids=["T3"],
             quote="现场实际签收112米", content="南棚现场实际签收112米。"),
        dict(item, subject_id="@o", evidence_turn_ids=["T3"], lifetime="task",
             content="以后回复列三项。", quote="只在此次答复中列三项"),
    ], subject_links=[dict(operation="alias", subject="林远舟", alias="老帆", quote="林远舟就是老帆")],
       changes=[dict(old="p", new="b", relation="supersedes")])
    assert (result.added, result.updated, result.rejected) == (4, 2, 1)
    active = service.short_term.list_active()
    assert {m["id"] for m in active} == {1, 2, 4}
    assert all("老帆" not in m["content"] for m in active)
    assert all("116" not in m["content"] for m in active if m["nature"] == "belief")
    report, old, actual = read_evidence(db._get_conn(), "alice", "a",
                                        ["m0:2", "m0:3", "m0:4"])["memories"]
    assert "116米" in report["sources"][0]["text"] and old["state"] == "superseded"
    assert len(actual["sources"]) == 1 and "112米" in actual["sources"][0]["text"]


@pytest.mark.parametrize("name", ["南桥仓", "南桥仓屋面板"])
def test_review_combines_each_turn_with_semantic_objects_without_extra_encoding(case, name):
    db, service, _ = case
    sku = dict(BELIEF, subject="南桥仓屋面板", aspect="签收量", content="南桥仓屋面板签收152米。")
    reviewed_turn(case, "before", "陆云也叫小陆。南桥仓屋面板签收152米。", [
        sku, dict(sku, aspect="余额", content="南桥仓屋面板尚欠7872元。"),
        dict(BELIEF, subject="北湾厂", aspect="工期", content="北湾厂工期未定。"),
        dict(BELIEF, subject="北湾厂", aspect="签约日", content="北湾厂已于周二签约。"),
        dict(BELIEF, subject="小河展厅", aspect="工期", content="展厅工期未定。"),
        dict(BELIEF, subject="小河展厅", aspect="开幕", content="小河展厅下月开幕。"),
    ], subject_links=[dict(operation="alias", subject="陆云", alias="小陆", quote="陆云也叫小陆")])
    turn(db, "1", "小陆又来电话了。")
    turn(db, "2", f"{name}那张回单我看错了，是149米。")
    turn(db, "3", "小陆另一单呢？")
    service.short_term.find_similar = Mock(return_value=[service.short_term.get_active(i) for i in (3, 5)])
    service.long_term._embed_batch.reset_mock()
    _, prompt = run_review(case, 3)
    assert all(f"m0:{i} nature=belief" in prompt for i in range(1, 5))
    assert "m0:5 nature=belief" in prompt and "m0:6 nature=belief" not in prompt
    assert service.long_term._embed_batch.call_count == 1


def test_review_uses_same_message_episode_for_normalized_relation_and_alias_recall(case):
    db, service, extractor = case
    text = "客户闻雪岑，平常我们都叫她柚姐。闻雪岑找我订了栖鹭书市展架。"
    turn(db, "1", text)
    episode = dict(EVENT, content="闻雪岑订购栖鹭书市展架。", quote="闻雪岑找我订了栖鹭书市展架。")
    assert extractor.execute_block(json.dumps({"actions": [episode]}), "alice",
                                   session_id="a", turn_id="1") == [1]
    turn(db, "2", "按验收合格数量结算。")
    turn(db, "3", "复核后签收合格134套。")
    relation = dict(BELIEF, subject="栖鹭书市展架订单", aspect="订购人", related_subject="闻雪岑",
                    content="栖鹭书市展架订单由闻雪岑订购。", supported_by=["m0:1"],
                    evidence_turn_ids=["T1"])
    result, _ = run_review(case, 3, actions=[
        relation,
        dict(BELIEF, subject=relation["subject"], aspect="验收数量", content="签收合格134套。",
             evidence_turn_ids=["T3"]),
    ], subject_links=[dict(operation="alias", subject="闻雪岑", alias="柚姐",
                           quote="客户闻雪岑，平常我们都叫她柚姐。")])
    assert (result.added, result.updated, result.rejected) == (2, 1, 0)
    conn = db._get_conn()
    assert supporting_events(conn, ALICE, "m0:2") == ["m0:1"]
    assert read_evidence(conn, "alice", "a", ["m0:2"])["memories"][0]["sources"][0]["text"] == text
    # No semantic hits or conversation history: the alias must reach the other object.
    recalled, _ = service.short_term.complete_window([], [], "柚姐那单", person_id="alice")
    assert {2, 3} <= {m["id"] for m in recalled}
    assert service.short_term.complete_window([], [], "柚姐那单", person_id="bob") == ([], [])


def test_review_binds_multiple_participants_to_one_object_from_same_statement(case):
    db, service, _ = case
    conn = db._get_conn()
    with closing(PeopleStore(db.db_path)) as people:
        people.create_person("林岚", person_id="alice")
        people.create_person("刘澄", person_id="bob")
    private_id = subjects.identify(conn, MemoryScope.from_key("bob"), "刘澄", create=True)
    statement = "春季展览由许宁和我共同策划，许宁也叫小许。"
    turn(db, "1", statement)
    relation = dict(BELIEF, subject="春季展览", aspect="策划人", evidence_turn_ids=["T1"],
                    quote="春季展览由许宁和我共同策划")
    result, prompt = run_review(case, actions=[
        dict(relation, related_subject="许宁", content="许宁参与策划春季展览。"),
        dict(relation, related_subject="林岚", content="林岚参与策划春季展览。"),
        dict(relation, related_subject="刘澄", related_subject_id=f"s:{private_id}",
             content="刘澄参与策划春季展览。"),
    ],
        subject_links=[dict(operation="alias", subject="许宁", alias="小许", quote="许宁也叫小许")])
    assert "林岚" in prompt and "刘澄" not in prompt
    assert (result.added, result.rejected) == (2, 1)
    exhibit, = subjects.subject_ids(conn, ALICE, "春季展览")
    for mid, name in enumerate(("许宁", "林岚"), 1):
        person, = subjects.subject_ids(conn, ALICE, name)
        assert subjects.endpoints(conn, service.short_term.get_active(mid)["memory_uid"]) == (exhibit, person)
        assert service.short_term.has_evidence(mid, (("message", "1"),))
    assert not subjects.subject_ids(conn, ALICE, "刘澄")
    assert not subjects.subject_ids(conn, ALICE, "我")


def test_review_cannot_use_private_speaker_name_or_someone_elses_antecedent_in_group(case):
    db, service, _ = case
    with closing(PeopleStore(db.db_path)) as people:
        people.create_person("林岚", person_id="alice")
    private_id = subjects.identify(db._get_conn(), ALICE, "林岚", create=True)
    turn(db, "1", "负责人叫许宁。", "g", "bob")
    turn(db, "2", "她和我共同策划春展。", "g", "alice")
    item = dict(BELIEF, subject="春展", aspect="策划人", quote="她和我共同策划春展",
                evidence_turn_ids=["T1"])
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content=json.dumps({"actions": [
        dict(item, related_subject="林岚", related_subject_id=f"s:{private_id}",
             content="林岚参与策划春展。"),
        dict(item, related_subject="许宁", content="许宁参与策划春展。", context_quote="负责人叫许宁"),
    ]}))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id="alice", session_id="g", batch_turns=1, user_name="林岚")
    assert (result.added, result.rejected) == (0, 2)
    assert "林岚" not in llm.chat.call_args.kwargs["messages"][0]["content"]
    assert not service.short_term.list_active()


def test_review_keeps_context_evidence_for_beliefs_and_relation_lookup(case):
    db, service, _ = case
    turn(db, "1", "许宁也叫小许。")
    turn(db, "2", "她负责春季展览。")
    turn(db, "3", "开幕日期是五月三日。")
    relation = dict(BELIEF, subject="春季展览", aspect="负责人", related_subject="许宁",
                    content="春季展览由许宁负责。", quote="她负责春季展览",
                    context_quote="许宁也叫小许", evidence_turn_ids=["T1", "T2"])
    date = dict(BELIEF, subject="春季展览", aspect="日期", content="春季展览五月三日开幕。",
                quote="开幕日期是五月三日", context_quote="她负责春季展览", evidence_turn_ids=["T3"])
    result, _ = run_review(case, 3, actions=[
        relation, date,
        dict(relation, related_subject="李明", content="春季展览由李明负责。", context_quote="李明也叫小许"),
        dict(relation, context_quote="开幕日期是五月三日"),
        dict(date, context_quote="并无此人"),
    ], subject_links=[dict(operation="alias", subject="许宁", alias="小许", quote="许宁也叫小许")])
    assert (result.added, result.rejected) == (2, 3)
    for mid, direct, context in [(1, 3, 1), (2, 5, 3)]:
        assert service.short_term.has_evidence(mid, (("message", str(direct)),
                                                     ("context_message", str(context))))
        item = service.short_term.get_active(mid)
        assert item["event_time"] is None
        assert item["evidence_time"] == item["evidence_time_end"] == db.get_message_created_at(direct, "a")
    evidence = read_evidence(db._get_conn(), "alice", "a", ["m0:1"])["memories"][0]["sources"]
    assert len(evidence) == 2 and any(s.get("purpose") and "许宁" in s["text"] for s in evidence)
    recalled, _ = service.short_term.complete_window([], [], "小许的活动", person_id="alice")
    assert {m["id"] for m in recalled} == {1, 2}


@pytest.mark.parametrize("target_ref", ["", "new"])
def test_review_accepts_normalized_relation_names_without_literal_mentions(case, target_ref):
    db, service, _ = case
    text = "栖沄泵房第一车厂里暂报120块墙板。随车的折弯件40米，每米25元，另结。"
    turn(db, "1", text)
    relation = dict(BELIEF, subject="栖沄泵房第一车折弯件", aspect="随车所属车次",
                    related_subject="栖沄泵房第一车墙板", content="折弯件随泵房第一车墙板同行。",
                    quote="第一车厂里暂报120块墙板。随车的折弯件40米", evidence_turn_ids=["T1"])
    if target_ref:
        relation["related_subject_id"] = target_ref
    result, _ = run_review(case, actions=[relation])
    assert (result.added, result.rejected_relations) == (1, 0)
    mid, = result.memory_ids
    conn = db._get_conn()
    parts, = subjects.subject_ids(conn, ALICE, relation["subject"])
    panels, = subjects.subject_ids(conn, ALICE, relation["related_subject"])
    assert subjects.endpoints(conn, service.short_term.get_active(mid)["memory_uid"]) == (parts, panels)
    sources = read_evidence(conn, "alice", "a", [f"m0:{mid}"])["memories"][0]["sources"]
    assert [s["text"] for s in sources] == [text]


def test_relationship_can_use_an_exposed_episode_from_another_turn(case):
    db, service, _ = case
    turn(db, "1", "她负责策划春展。")
    turn(db, "2", "刚才说的是许宁。")
    service.form_actions([dict(EVENT, content="对方补充了策划人的姓名。")],
                         source="immediate", user_id="alice", session_id="a", turn_id="2")
    relation = dict(BELIEF, subject="春季展览", aspect="策划人", related_subject="许宁",
                    content="春季展览由许宁策划。", evidence_turn_ids=["T1"])
    result, prompt = run_review(case, 2, actions=[
        dict(relation, supported_by=["m0:1"]),
        dict(relation, evidence_turn_ids=["T99"], supported_by=["m0:99"]),
        dict(relation, evidence_turn_ids=["T2"], supported_by=["m0:1"], quote="不存在的原话"),
    ])
    assert "m0:1 nature=event" in prompt
    assert (result.added, result.rejected) == (1, 2)
    assert supporting_events(db._get_conn(), ALICE, "m0:2") == ["m0:1"]


def test_relationship_needs_verifiable_evidence_not_matching_grammar(case):
    db, service, _ = case
    turn(db, "1", "陆云也叫小陆。他订了南桥仓的屋面板。")
    turn(db, "2", "小陆又订了北湾厂的墙板。")
    turn(db, "3", "小陆和北馆展会的资料在这里，有两人到场。")
    first = dict(BELIEF, subject="南桥仓屋面板", aspect="订购人", related_subject="陆云",
                 content="南桥仓屋面板由陆云订购。", evidence_turn_ids=["T1"])
    second = dict(first, subject="北湾厂墙板", content="小陆订购了北湾厂墙板。", evidence_turn_ids=["T2"])
    result, _ = run_review(case, 3, actions=[
        dict(first, quote="他订了南桥仓的屋面板"),
        second,
        dict(second, evidence_turn_ids=["T1", "T99"]),
        dict(second, quote="并不存在的原话"),
        dict(second, evidence=["agent"]),
        dict(second, evidence=["T1/person"]),  # handle outside selected turns
        dict(second, related_subject_id="s:999"),
        dict(second, evidence=["tool_result:99"]),
    ], subject_links=[dict(operation="alias", subject="陆云", alias="小陆", quote="陆云也叫小陆")])
    assert (result.added, result.rejected) == (2, 6)
    conn = db._get_conn()
    customer, = subjects.subject_ids(conn, ALICE, "小陆")
    assert [tuple(r) for r in conn.execute(
        "SELECT subject_id,evidence_id FROM memory_subjects WHERE role='related' ORDER BY evidence_id"
    )] == [(customer, 1), (customer, 3)]
    assert conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 3
    assert len(service.short_term.list_active()) == 2


def test_inference_keeps_both_sources_and_direct_confirmation_after_promotion(case, tmp_path):
    from xiaomei_brain.gateway.methods.memory_analysis import MemoryInspector
    from xiaomei_brain.memory.history import search_history
    from xiaomei_brain.memory.recall import active_relations, material_edges
    from xiaomei_brain.memory.sources import preserve
    import time

    db, service, _ = case
    conn = db._get_conn()
    text = "排在最前面的是东馆。"
    file = dict(id="schedule", name="展期.txt", size=3, _original_digest=preserve(tmp_path, b"one"))
    statement = db.log("a", "user", text, "alice", metadata={"turn_id": "1", "attachments": [file]})
    reading = db.log("a", "tool", json.dumps({"content": "第一项：晨展", "attachment_id": "schedule"}), "alice",
                     "read_document", "call", {"turn_id": "1"})
    db.log("a", "assistant", "收到", "alice", metadata={"turn_id": "1"})
    item = dict(BELIEF, subject="晨展", aspect="场馆", related_subject="东馆",
                basis="inferred", state="current", content="晨展在东馆。", quote=text,
                evidence_turn_ids=["T1"], evidence=["person", "tool_result:1"], importance=0.9)
    result, prompt = run_review(case, actions=[
        item, dict(item, evidence=["agent"]),
        dict(item, evidence=["person", "tool_result:2"]), dict(item, quote="从没说过这句话"),
    ])
    assert result.added == 1 and result.rejected_relations == 3
    assert "basis=inferred" in prompt and "state=current" in prompt
    sid, = subjects.subject_ids(conn, ALICE, "晨展")

    def files():
        return search_history(conn, person_id="alice", session_id="a", turn_id="next",
                              subject_ref=f"s:{sid}")["messages"]

    for ref in ("m0:1", "m1:1"):
        if ref == "m1:1":
            assert service.consolidate_for_dream()["created"] == 1
        rel, = material_edges(conn, ALICE, [sid], time.time())
        assert rel["ref"] == ref and rel["basis"] == "inferred"
        original, = files()
        assert (original["ref"], original["match"], original["memory_ref"]) == ("source:1", "evidence", ref)
        assert not active_relations(conn, ALICE, [sid], time.time(), require_statement=True)
        rec, = MemoryInspector(conn, "alice").records([ref])
        assert rec["section"] == "current" and rec["basis"] == "inferred"
        evidence, = read_evidence(conn, "alice", "a", [ref])["memories"]
        assert evidence["basis"] == "inferred"
        assert {s["ref"] for s in evidence["sources"]} == {f"msg:{statement}", f"tool:{reading}"}
    # A visible statement alone no longer supports traversal if its companion
    # reading becomes unavailable. Restore it before testing confirmation.
    conn.execute("SAVEPOINT missing_reading")
    conn.execute("UPDATE messages SET content=? WHERE id=?", ('{"error":"missing"}', reading))
    assert not list(material_edges(conn, ALICE, [sid], time.time()))
    assert not files()
    conn.execute("ROLLBACK TO missing_reading")
    conn.execute("RELEASE missing_reading")
    direct = dict(item, basis="stated", evidence=["person"], supersedes=["m1:1"], quote=item["content"])
    assert reviewed_turn(case, "2", item["content"], [direct]) == [2]
    assert not files()  # Only the superseded claim cites this reading.
    rel, = material_edges(conn, ALICE, [sid], time.time())
    assert rel["basis"] == "stated" and rel["ref"] == "m0:2"
    assert read_evidence(conn, "alice", "a", ["m1:1"])["memories"][0]["state"] == "superseded"
    assert reviewed_turn(case, "3", text, [
        dict(item, evidence=["person"], related_subject="北馆", reason="重新理解场馆顺序",
             content="我推断晨展在北馆。", corrects=["m0:2"])]) == [3]
    rel, = material_edges(conn, ALICE, [sid], time.time())
    assert (rel["basis"], rel["ref"]) == ("inferred", "m0:3")
    old, = read_evidence(conn, "alice", "a", ["m0:2"])["memories"]
    assert old["state"] == "corrected" and old["sources"][0]["text"] == item["content"]
    assert any(c.get("reason") == "重新理解场馆顺序" for c in old["changes"])


@pytest.mark.parametrize("name", ["北库 C 折弯件", "客户丙·北库 C 折弯件"])
def test_review_and_recall_collect_other_facets_even_outside_both_top_k(case, name):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _meaning_label

    db, service, _ = case
    store = service.short_term
    args = dict(source="turn_batch_review", session_id="a", user_id="alice")
    part = dict(BELIEF, subject="客户丙·北库C 折弯件")
    turn(db, "1", "折弯件单独结，合同价23元。现场报80米，工厂报76米。")
    service.form_actions([
        dict(EVENT, content="现场报80米，厂家报76米，未提供回单。"),
        dict(part, aspect="数量", content="现场暂报80米。", supported_by=["e1"]),
        dict(part, subject="客户丙·北库Ｃ折弯件", aspect="结算数量",
             content="双方无签字单，数量未定。", supported_by=["e1"]),
        dict(part, aspect="结算方式", content="独立结算。"),
        dict(part, aspect="合同单价", content="23元/米。", importance=0.9),
        dict(part, aspect="订购数量", content="订购100米。"),
    ], turn_id="1", **args)
    assert service.consolidate_for_dream()["created"] == 1
    run_review(case)
    turn(db, "noise", "其他事项。")
    service.form_actions([dict(EVENT, content=f"北库的无关通知{i}") for i in range(81)],
                         turn_id="noise", **args)
    turn(db, "2", "北库 C 的回单到了，实际签收78米。")
    records = service.form_actions([
        dict(EVENT, content="收到双方核定的回单。"),
        dict(part, aspect="签收数量", content="实际签收78米。", supported_by=["e1"]),
    ], turn_id="2", **args)
    turn(db, "3", "现在怎么算？")
    store.find_similar = Mock(return_value=[])
    new = f"m0:{records[1].memory_id}"
    result, prompt = run_review(case, 3, changes=[
        dict(old=ref, new=new, relation="supersedes",
             same_aspect_reason="两条都是这笔折弯件待核的实际签收量，已由双方回单确认。")
        for ref in ("m0:2", "m0:3")
    ])
    assert "m0:3 nature=belief" in prompt and "m1:1 nature=belief" in prompt
    assert "数量未定" in prompt and "对象=s:1" in prompt
    assert result.updated == 2 and not result.rejected
    query = f"{name}现在怎么结算？以前有争议吗？"
    recent = store.recall(query, person_id="alice", session_id="fresh")
    recent, permanent = store.complete_window(recent, [], query)
    assert len(recent) <= 8
    assert {m["id"] for m in recent if m["nature"] == "belief"} == {4, 6, records[1].memory_id}
    assert [m["content"] for m in permanent] == ["23元/米。"]
    assert "对象 s:1" in _meaning_label(permanent[0])
    assert any(m["id"] == 1 and "76米" in m["content"] for m in recent)
    change = read_evidence(db._get_conn(), "alice", "a", [new])["memories"][0]
    assert {r["old"] for r in change["changes"]} == {"m0:2", "m0:3"}


def test_schema_upgrade_does_not_classify_or_rewrite_old_rows(tmp_path):
    with closing(sqlite3.connect(tmp_path / "old.db")) as conn:
        for table in ("memories0", "memories"):
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, content TEXT, "
                         "scope_id TEXT, created_at REAL, valid_until REAL)")
            conn.execute(f"INSERT INTO {table} VALUES (12, '旧记录', 'alice', 11, 32)")
            ensure_evolution_schema(conn, table)
            ensure_evolution_schema(conn, table)
            assert conn.execute(
                f"SELECT id, content, scope_id, created_at, valid_until, memory_uid, nature, state FROM {table}"
            ).fetchall() == [(12, "旧记录", "alice", 11, 32, None, None, None)]
        assert conn.execute("SELECT COUNT(*) FROM memory_links").fetchone()[0] == 0


def test_alias_needs_the_named_persons_words_and_survives_dream(case):
    db, service, _ = case
    statement = "张建国就是我们平时叫的老张。"
    turn(db, "1", statement)
    args = dict(user_id="alice", session_id="a", source="turn_batch_review")
    service.form_actions([dict(BELIEF, subject="张建国", importance=0.9)], turn_id="1", **args)
    link = dict(operation="alias", subject_id="s:1", alias="老张", quote=statement)
    result, _ = run_review(case, subject_links=[
        link, dict(link, quote="老张"), dict(link, alias="小王", quote="小王"), dict(link, subject_id="s:7"),
    ])
    assert (result.updated, result.rejected) == (1, 3)
    assert service.consolidate_for_dream()["created"] == 1
    conn = db._get_conn()
    assert subjects.subject_ids(conn, ALICE, "老张") == [1]
    assert not subjects.named(conn, MemoryScope.from_key("bob"), "老张")
    assert not subjects.named(conn, MemoryScope.from_key("conversation:room"), "老张")
    long = service.long_term
    long._vector_recall = Mock(return_value=[])
    rows = LongTermMemory.recall(long, "老张又来订货了", user_id="alice")
    assert rows[0]["subjects"] == [dict(id="s:1", name="张建国", aliases=["老张"])]
    assert not LongTermMemory.recall(long, "老张", user_id="bob")
    assert not LongTermMemory.recall(long, "老张", user_id="alice", sources=["internal"])
    turn(db, "2", "张建国不再叫老张了。")
    result, _ = run_review(case, subject_links=[
        dict(link, operation="remove_alias", quote="张建国不再叫老张了")])
    assert result.updated == 1 and not subjects.subject_ids(conn, ALICE, "老张")
    record = conn.execute("SELECT evidence_id,retired_by FROM subject_aliases").fetchone()
    assert tuple(record) == (1, 3)
    service.form_actions([], turn_id="1", subject_links=[
        dict(operation="alias", subject="张建国", alias="老张", quote=statement)], **args)
    assert not subjects.subject_ids(conn, ALICE, "老张")


def test_ambiguous_alias_and_rebinding_keep_original_evidence(case):
    db, service, _ = case
    statement = "张建国和张志平都叫老张。"
    turn(db, "1", statement)
    args = dict(source="turn_batch_review", session_id="a", user_id="alice")
    service.form_actions([dict(BELIEF, subject=who) for who in ("张建国", "张志平")],
                         turn_id="1", **args)
    result, _ = run_review(case, subject_links=[
        dict(operation="alias", subject_id=sid, alias="老张", quote=statement)
        for sid in ("s:1", "s:2")])
    assert result.updated == 2
    conn = db._get_conn()
    assert set(subjects.named(conn, ALICE, "老张来了")) == {1, 2}
    clues = []
    candidates, _ = service.short_term.complete_window([], [], "老张来了", person_id="alice",
                                                       session_id="a", clues=clues)
    assert not clues
    assert candidates[0]["window_notice"] == "ambiguous"
    assert {m["subject"] for m in candidates} == {"张建国", "张志平"}
    turn(db, "2", "老张要了两箱。")
    item = dict(BELIEF, subject="老张", aspect="订货", content="老张要了两箱。")
    service.form_actions([item], turn_id="2", **args)
    store = service.short_term
    unresolved = store.get_active(3)
    subjects.describe(conn, [unresolved])
    assert not unresolved["subjects"]
    turn(db, "3", "两箱那单是张志平的。")
    result, _ = run_review(case, 2, subject_links=[
        dict(operation="bind", memory="m0:3", subject_id="s:2", quote="两箱那单是张志平的")])
    assert result.updated == 1
    turn(db, "4", "更正，两箱是张建国要的。")
    result, _ = run_review(case, subject_links=[
        dict(operation="bind", memory="m0:3", subject_id="s:1", quote="两箱是张建国要的")])
    assert result.updated == 1
    assert store.get_active(3)["subject"] == "老张"
    assert store.has_evidence(3, (("message", "3"),))
    rows = conn.execute("""SELECT subject_id, evidence_id, retired_by FROM memory_subjects
                           WHERE memory_uid=? ORDER BY created_at""", (unresolved["memory_uid"],))
    assert list(map(tuple, rows)) == [(2, 5, 7), (1, 7, None)]


def test_many_distinct_names_are_partial_not_ambiguous(case):
    _, service, _ = case
    names = ["Orion", "Lyra", "Delta", "Beta", "Gamma"]
    query = " ".join(names)
    reviewed_turn(case, "intro", query, [
        dict(BELIEF, subject=name, aspect="site", content=f"{name} operates in Paris.")
        for name in names])
    store = service.short_term
    rows, _ = store.complete_window(store.recall(query, person_id="alice"), [], query, person_id="alice")
    assert len({r["subject"] for r in rows}) == subjects.ROOT_LIMIT
    assert {r["window_notice"] for r in rows} == {"partial"}


def test_same_name_and_related_objects_cannot_overwrite_one_another(case):
    db, service, _ = case
    args = dict(source="turn_batch_review", session_id="a", user_id="alice")
    turn(db, "1", "前一个同名项目还差一箱。")
    service.form_actions([dict(BELIEF, content="还差一箱。")], turn_id="1", **args)
    turn(db, "2", "另一个同名项目已经交齐。")
    service.form_actions([dict(BELIEF, subject_id="new", content="已交齐。")], turn_id="2", **args)
    result, _ = run_review(case, 2, changes=[
        dict(old="m0:1", new="m0:2", relation="supersedes")])
    assert (result.updated, result.rejected) == (0, 1)
    assert len(subjects.subject_ids(db._get_conn(), ALICE, BELIEF["subject"])) == 2


def test_semantic_hit_alone_brings_other_facets_without_another_embedding(case):
    db, service, _ = case
    turn(db, "1", "北馆的报告早已交给负责人了，记得下次用新版。")
    service.form_actions([
        dict(BELIEF, subject="北馆", aspect="版本", content="只使用新版。", importance=0.9),
        dict(BELIEF, subject="北馆", aspect="状态", content="展览报告已经交付。"),
    ], source="turn_batch_review", session_id="a", user_id="alice", turn_id="1")
    assert service.consolidate_for_dream()["created"] == 1
    store = service.short_term
    count = service.long_term._embed_batch.call_count
    query = "那份材料送到了吗？"
    short = store.recall(query, person_id="alice", query_vector=[1., 0.])
    _, permanent = store.complete_window(short, [], query)
    assert permanent[0]["aspect"] == "版本"
    assert permanent[0]["subjects"] == short[0]["subjects"]
    assert service.long_term.get_important("alice")[0]["subjects"] == short[0]["subjects"]
    unrelated = store.recall("无关", person_id="alice", query_vector=[0., 1.])
    assert not store.complete_window(unrelated, [], "无关")[1]
    assert service.long_term._embed_batch.call_count == count


def test_backfill_is_idempotent_and_one_event_can_support_multiple_objects(case):
    db, service, _ = case
    turn(db, "1", "西区、东区同一天交付。")
    service.form_actions([
        EVENT,
        dict(BELIEF, subject="西区 A", supported_by=["e1"]),
        dict(BELIEF, subject="东区 A", supported_by=["e1"]),
        dict(BELIEF, subject="西区Ａ", retention="long_term"),
    ], source="dialogue", session_id="a", user_id="alice", turn_id="1")
    conn = db._get_conn()
    # Recreate the pre-upgrade state in this test database only.
    conn.execute("DROP TABLE memory_subjects")
    conn.execute("DROP TABLE subject_aliases")
    conn.execute("DROP TABLE subjects")
    conn.execute("UPDATE schema_versions SET version=7 WHERE component='longterm'")
    conn.execute("DELETE FROM schema_versions WHERE component='short_subjects'")
    conn.commit()
    for _ in range(2):
        service.long_term._init_tables()
        service.short_term._init_tables()
    assert conn.execute("SELECT count(*) FROM subjects").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM memory_subjects").fetchone()[0] == 3
    episode = service.short_term.get_active(1)
    subjects.describe(conn, [episode])
    assert {subjects.name_key(o["name"]) for o in episode["subjects"]} == {"西区a", "东区a"}
    assert service.short_term.get_active(2)["subject"] == "西区 A"


def test_review_rejects_calculation_but_keeps_explicit_value_and_evidence(case):
    db, service, _ = case
    turn(db, "1", "展厅长10米、宽5米，合同确认计费面积48平方米。")
    claim = dict(BELIEF, subject="展厅", aspect="面积", basis="calculated",
                 content="展厅面积为50平方米。", evidence_turn_ids=["T1"])
    stated = dict(claim, basis="stated", aspect="合同计费面积", content="展厅合同计费面积48平方米。")
    result, prompt = run_review(case, actions=[claim, stated])
    assert (result.added, result.rejected) == (1, 1)
    assert "calculated" not in prompt
    only, = service.short_term.list_active()
    assert only["basis"] == "stated" and only["content"] == stated["content"]


def test_old_calculations_are_only_for_explicit_lookup_in_both_tiers(case):
    from xiaomei_brain.memory.recall import ordered_memories
    from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools

    db, service, _ = case
    statement = "展厅是长10米、宽5米的长方形。"
    turn(db, "1", statement)
    claim = dict(BELIEF, subject="展厅", aspect="面积", basis="calculated", content="展厅面积为50平方米。")
    service.form_actions([claim, dict(claim, aspect="周长", content="展厅周长为30米。", retention="long_term")],
                         source="dialogue", user_id="alice", session_id="a", turn_id="1")
    short, long = service.short_term, service.long_term
    long.recall = LongTermMemory.recall.__get__(long)
    long._get_lance_table = Mock(side_effect=RuntimeError("exercise keyword fallback"))
    assert not short.recall("展厅", person_id="alice")
    assert not long.recall("展厅", user_id="alice")
    assert not long.get_important(user_id="alice")
    assert short.complete_window([], [], "展厅", person_id="alice") == ([], [])
    assert not ordered_memories([short.get_active(1)], [])
    _, prompt = run_review(case)
    assert "50平方米" not in prompt and "周长为30米" not in prompt

    agent = SimpleNamespace(short_term_memory=short, longterm_memory=long, memory_scope_id="alice")
    lookup = create_memory_search_tools(agent)[0]
    for ref in ("", "s:1"):
        output = lookup.execute(query="展厅", subject_ref=ref)
        assert "[m0:1] [历史计算" in output and "[m1:1] [历史计算" in output
        assert "当前认知" not in output and "50平方米" in output and "周长为30米" in output
    items = read_evidence(db._get_conn(), "alice", "a", ["m0:1", "m1:1"])["memories"]
    assert len(items) == 2 and all(m["sources"][0]["text"] == statement for m in items)
    assert all(m["state"] == "historical" and "历史计算" in m["note"] for m in items)
    assert short.get_active(1)["state"] == "current"  # no historical rewrite
    # A pre-upgrade revision can have a calculation as its previous version.
    turn(db, "2", "展厅面积确认是48平方米。")
    service.form_actions([dict(claim, id="new", basis="stated", content="展厅面积为48平方米。")],
                         source="dialogue", user_id="alice", session_id="a", turn_id="2",
                         changes=[dict(old="m0:1", new="new", relation="corrects")])
    current, _ = short.complete_window([], [], "展厅", person_id="alice")
    assert [m["content"] for m in current] == ["展厅面积为48平方米。"]
    assert not current[0].get("previous")
    output = lookup.execute(query="展厅", subject_ref="s:1")
    assert "[m0:1] 历史计算（已失效" in output and "48平方米" in output
    agent.memory_scope_id = "bob"
    assert "50平方米" not in lookup.execute(query="展厅", subject_ref="s:1")


def test_review_artifact_proves_a_revision_not_delivery(case):
    db, service, _ = case
    turn(db, "1", "帮我生成一张草稿。")
    artifact = dict(id="test", turn_id="1", name="草稿.xlsx", source_relative_path="private/file")
    db.save_artifact("a", artifact, user_id="alice")
    db.save_artifact("b", dict(artifact, name="其他人.xlsx"), user_id="bob")
    draft = dict(EVENT, evidence_turn_ids=["T1"], evidence=["artifact:1"], content="已经发给对方并签收。")
    result, prompt = run_review(case, actions=[draft, dict(draft, evidence=["artifact:2"]),
        dict(BELIEF, evidence_turn_ids=["T1"], evidence=["artifact:1"], basis="observed")])
    assert (result.added, result.rejected) == (1, 2)
    assert "草稿.xlsx" in prompt and "private/file" not in prompt and "其他人.xlsx" not in prompt
    content = service.short_term.get_active(1)["content"]
    assert "不代表已经送达" in content and "签收" not in content
    def sources():
        return read_evidence(db._get_conn(), "alice", "a", ["m0:1"])["memories"][0]["sources"]
    assert sources()[0]["name"] == "草稿.xlsx"
    db.save_artifact("a", dict(artifact, name="修订版.xlsx"), user_id="alice")
    assert not sources()


def test_fallback_search_is_literal_and_scoped_in_any_script(case):
    _, service, _ = case
    long = service.long_term
    match = long.store("编号 X_01", user_id="alice")
    long.store("编号 XA01", user_id="alice")
    long.store("编号 X_01", user_id="bob")
    assert [r["id"] for r in long._keyword_recall("x_01", "alice", 8)] == [match]
    assert not long._keyword_recall("%", "alice", 8)


def test_prior_relation_can_be_reviewed_without_two_literal_names(case):
    db, service, _ = case
    turn(db, "intro", "许宁策划春展。")
    run_review(case, actions=[
        dict(BELIEF, subject="春展", aspect="进度", content="筹备中", evidence_turn_ids=["T1"]),
        dict(BELIEF, subject="许宁", aspect="职业", content="策划", evidence_turn_ids=["T1"]),
    ])
    turn(db, "episode", "她负责这次的策划。")
    run_review(case, actions=[dict(EVENT, evidence_turn_ids=["T1"], content="许宁策划春展。")])
    turn(db, "review", "后来安排如何？")
    result, prompt = run_review(case, actions=[
        dict(BELIEF, subject="春展", subject_id="s:1", aspect="策划人", related_subject="许宁",
             related_subject_id="s:2", prior_event="m0:3", quote="她负责这次的策划", content="许宁策划春展。"),
    ])
    assert '历史原话="她负责这次的策划。"' in prompt
    assert result.added == 1
    assert service.short_term.has_evidence(result.memory_ids[0], (("message", "3"),))


def test_single_character_names_aliases_and_short_events(case):
    db, service, _ = case
    turn(db, "name", "岚也叫K。")
    run_review(case, subject_links=[dict(operation="alias", subject="岚", alias="K", quote="岚也叫K")])
    assert subjects.named(db._get_conn(), ALICE, "岚") == subjects.named(db._get_conn(), ALICE, "K") == [1]
    assert not subjects.named(db._get_conn(), ALICE, "BK-123")
    assert not subjects.named(db._get_conn(), MemoryScope.from_key("bob"), "K")
    assert reviewed_turn(case, "short", "已到", [dict(EVENT, quote="已到", content="已到")])
    assert service.short_term.list_active()[0]["content"] == "已到"


def test_alias_needs_evidence_for_a_new_identity(case):
    db, _, _ = case
    turn(db, "name", "K")
    result, _ = run_review(case, subject_links=[
        dict(operation="alias", subject="Unknown", alias="K", quote="K"),
        dict(operation="alias", subject="Other", alias="L", quote="L")])
    assert (result.updated, result.rejected) == (1, 1)
    assert subjects.subject_ids(db._get_conn(), ALICE, "Unknown") == [1]
    assert subjects.subject_ids(db._get_conn(), ALICE, "K") == [1]
    assert not subjects.subject_ids(db._get_conn(), ALICE, "Other")


def test_scoped_ids_do_not_rewrite_conflicting_names(case):
    db, service, _ = case
    reviewed_turn(case, "intro", "Anna and Eva work in Paris.", [
        dict(BELIEF, subject=name, aspect="office", content=f"{name} works in Paris.")
        for name in ("Anna", "Eva")])
    turn(db, "visit", "Anna is in Rome. Eva is away.")
    item = dict(BELIEF, subject="Anna", subject_id="s:2", aspect="location",
                content="Anna is in Rome.", quote="Anna is in Rome.", evidence_turn_ids=["T1"])
    result, prompt = run_review(case, actions=[item, dict(item, subject_id="s:1")])
    assert "s:2 Eva" in prompt and "s:1 Anna" in prompt
    assert result.rejected == result.added == 1
    assert service.short_term.get_active(result.memory_ids[0])["subject"] == "Anna"


def test_valid_through_not_retention_window(case, monkeypatch):
    from datetime import datetime
    import time
    from xiaomei_brain.memory.recall import ordered_memories

    db, service, _ = case

    def view():
        return ordered_memories(*service.short_term.complete_window([], [], "北馆设备", person_id="alice"))

    claim = dict(BELIEF, subject="北馆设备", aspect="试用条件", content="北馆设备免租至2099年5月8日。",
                 valid_through="2099-05-08", importance=0.9)
    reviewed_turn(case, "1", "北馆设备免租至 May 8, 2099。归还方式待定。", [
        claim, dict(claim, valid_through="2099-06-01"),
        dict(BELIEF, subject="北馆设备", aspect="归还", content="归还方式待定。", state="pending"),
    ])
    end = datetime(2099, 5, 9).timestamp()
    assert service.short_term.get_active(1)["valid_until"] == end
    assert service.consolidate_for_dream()["created"] == 1
    before = view()
    assert len(before) == 2
    monkeypatch.setattr(time, "time", lambda: end)
    assert [r["aspect"] for r in view()] == ["归还"]
    assert not service.long_term.get_recent(user_id="alice")
    assert not service.long_term.list_person_memories("alice")
    assert not service.long_term.search_by_tags(["event"], "alice")
    assert db._get_conn().execute("SELECT content FROM memories WHERE id=1").fetchone()[0] == claim["content"]


def test_interrupted_promotion_rolls_back_and_retries_once(case):
    db, service, _ = case
    short, long = service.short_term, service.long_term
    source, = reviewed_turn(case, "1", BELIEF["content"], [dict(BELIEF, importance=0.9)])
    conn = db._get_conn()
    conn.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON memory_evidence_links
                    WHEN NEW.evidence_type='short_term_memory'
                    BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        service.consolidate_for_dream()
    assert short.get_active(source) and long.count() == 0
    long._add_to_lance.assert_not_called()
    conn.execute("DROP TRIGGER interrupt")
    conn.commit()
    short.close()
    long.close()
    assert service.consolidate_for_dream()["created"] == 1
    assert not short.get_active(source) and long.count() == 1
    assert not service.consolidate_for_dream()["consolidated"]
    long._add_to_lance.assert_called_once()
    assert read_evidence(conn, "alice", "a", ["m1:1"])["memories"][0]["sources"][0]["text"] == BELIEF["content"]


def test_separate_promotions_and_reopening_the_database_preserve_support(case):
    db, service, _ = case
    turn(db, "1", "这批差额抹零，主体货款结清。")
    args = dict(user_id="alice", session_id="a", source="turn_batch_review")
    service.form_actions([dict(EVENT, importance=0.9),
                          dict(BELIEF, supported_by=["e1"], importance=0.4)], turn_id="1", **args)
    assert service.consolidate_for_dream()["created"] == 1
    for store in (db, service.short_term, service.long_term):
        store.close()
    service.short_term._init_tables()
    service.long_term._init_tables()
    assert supporting_events(db._get_conn(), ALICE, "m0:2") == ["m1:1"]
    turn(db, "2", "核对过了，主体部分确实结清。")
    service.form_actions([dict(BELIEF, importance=0.9)], turn_id="2", **args)
    assert service.consolidate_for_dream()["created"] == 1
    assert supporting_events(db._get_conn(), ALICE, "m1:2") == ["m1:1"]
    assert not supporting_events(db._get_conn(), ALICE, "m0:2")


def test_historical_links_survive_promotion_and_keep_separate_evidence(case):
    db, service, _ = case
    conn = db._get_conn()
    statement = "差的73元抹零，这批货款结清了。"
    turn(db, "1", statement)
    db.log("a", "tool", "4000mm × 36 = 144米", "alice", metadata={"turn_id": "1"})
    service.form_actions([
        dict(BELIEF, supported_by=["e1"], importance=0.9),
        dict(EVENT, retention="long_term"),
        dict(BELIEF, aspect="折弯件长度", basis="calculated", content="项目A折弯件长144米。",
             evidence=["tool_result"], importance=0.9),
    ], source="dialogue", user_id="alice", session_id="a", turn_id="1")
    assert supporting_events(conn, ALICE, "m0:1") == ["m1:1"]
    assert supporting_events(conn, ALICE, "m0:2") == []
    uid = service.short_term.get_active(1)["memory_uid"]
    assert service.consolidate_for_dream()["created"] == 2
    row = conn.execute("SELECT * FROM memories WHERE memory_uid=?", (uid,)).fetchone()
    assert (row["nature"], row["basis"], row["subject"], row["state"]) == (
        "belief", "stated", BELIEF["subject"], "current")
    assert supporting_events(conn, ALICE, "m1:2") == ["m1:1"]
    memories = read_evidence(conn, "alice", "a", ["m1:2", "m1:3"])["memories"]
    assert [s["text"] for s in memories[0]["sources"]] == [statement]
    assert [s["source"] for s in memories[1]["sources"]] == ["tool_result"]


def test_review_can_infer_from_several_events_without_claiming_direct_confirmation(case):
    db, service, _ = case
    turn(db, "1", "这回又晚了两天付款。")
    turn(db, "2", "今天还没付。")
    turn(db, "3", "对方问能不能先发货。")
    inference = dict(BELIEF, aspect="回款风险", basis="inferred",
                     content="该客户近期可能有资金压力，尚未证实。")
    assert not service.form_actions([inference], source="immediate", user_id="alice",
                                    session_id="a", turn_id="1")
    service.form_actions([dict(EVENT, content="该客户这笔款晚付两天。")],
                         source="immediate", user_id="alice", session_id="a", turn_id="1")
    actions = [
        dict(inference, evidence_turn_ids=["1", "3"], retention="long_term",
             supported_by=["m0:1", "e1", "bad"]),
        dict(EVENT, evidence_turn_ids=["3"], content="对方提出先发货的要求。"),
    ]
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content=json.dumps({"actions": actions}))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id="alice", session_id="a")
    assert result.added == 2
    llm.chat.assert_called_once()
    assert "m0:1 nature=event" in llm.chat.call_args.kwargs["messages"][0]["content"]
    assert service.short_term.get_active(2)["basis"] == "inferred"
    assert set(supporting_events(db._get_conn(), ALICE, "m0:2")) == {"m0:1", "m0:3"}


def test_another_person_or_group_cannot_supply_an_event(case):
    db, service, _ = case
    conn = db._get_conn()
    for sid, person in (("b", "bob"), ("g", "alice"), ("a", "alice")):
        turn(db, sid, "确认抹零，主体已结清。", sid, person)
        service.form_actions([EVENT], source="immediate", user_id=person, session_id=sid, turn_id=sid)
    service.form_actions([dict(BELIEF, supported_by=["m0:1", "m0:2", "m0:3"])],
                         source="turn_batch_review", user_id="alice", session_id="a", turn_id="a")
    assert not link_support(conn, ALICE, "m0:1", "m0:4")
    assert not link_support(conn, ALICE, "m0:2", "m0:4")
    assert not link_support(conn, ALICE, "m0:4", "m0:3")
    assert link_support(conn, ALICE, "m0:3", "m0:4")
    assert supporting_events(conn, ALICE, "m0:4") == ["m0:3"]
    assert supporting_events(conn, MemoryScope.from_key("bob"), "m0:4") == []


def test_review_sees_the_original_belief_and_reinforces_only_new_evidence(case):
    db, service, _ = case
    turn(db, "1", "客户甲项目A本批主体货款已结清。")
    service.form_actions([BELIEF], source="turn_batch_review", session_id="a", user_id="alice", turn_id="1")
    turn(db, "2", "折弯件另结。")
    turn(db, "3", "我核对过，项目A本批主体货款确实结清了。")
    llm = Mock()
    action = dict(BELIEF, operation="REINFORCE", target_memory_id="m0:1",
                  content="本批主体款已付完。", confidence=0.55)
    llm.chat.return_value = SimpleNamespace(content=json.dumps({
        "actions": [dict(action, evidence_turn_ids=[t]) for t in ("1", "3")],
    }))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id="alice", session_id="a")
    prompt = llm.chat.call_args.kwargs["messages"][0]["content"]
    assert "m0:1 nature=belief subject=客户甲项目A本批 aspect=主体货款 basis=stated" in prompt
    assert result.reinforced == 1
    saved = service.short_term.get_active(1)
    assert saved["reinforcement_count"] == 2
    assert saved["confidence"] == 0.55 and saved["importance"] == 0.5
    assert saved["content"] == BELIEF["content"]


def test_same_evidence_is_not_another_endorsement_and_episodes_remain_distinct(case):
    db, service, _ = case
    turn(db, "1", "我确认本次货款抹零后已结清。")
    args = dict(user_id="alice", session_id="a", turn_id="1", source="turn_batch_review")
    for _ in range(2):
        service.form_actions([EVENT, BELIEF], **args)
    assert len(service.short_term.list_active()) == 2
    reinforce = dict(BELIEF, operation="REINFORCE", target_memory_id="m0:2")
    assert not service.form_actions([reinforce], **args)
    assert service.short_term.get_active(2)["reinforcement_count"] == 1
    turn(db, "2", "我再次确认本批抹零结清。")
    args["turn_id"] = "2"
    service.form_actions([EVENT, reinforce], **args)
    assert len(service.short_term.list_active()) == 3
    assert service.short_term.get_active(2)["reinforcement_count"] == 2
    assert service.short_term.get_active(1)["memory_uid"] != service.short_term.get_active(3)["memory_uid"]
    replay = service.form_actions([EVENT], **dict(args, turn_id="1"))
    assert replay[0].memory_id == 1
    assert len(service.short_term.list_active()) == 3
    assert not service.form_actions([dict(BELIEF, operation="MERGE", target_memory_id=1)], **args)
    assert not service.form_actions([dict(BELIEF, operation="UPDATE", target_memory_id=2)], **args)
    assert service.short_term.get_active(1)["content"] == EVENT["content"]


def test_unknown_basis_ambiguous_ids_and_wrong_sources_do_not_invent_links(case):
    db, service, _ = case
    turn(db, "t", "这批折弯件另外结算。")
    result = service.form_actions([
        EVENT, dict(EVENT, content="另外一次同名的事件。"),
        dict(BELIEF, supported_by=["e1"]),
        dict(BELIEF, basis="other"), dict(BELIEF, subject=[]),
        dict(BELIEF, evidence=["tool_result:missing"]),
        {key: value for key, value in BELIEF.items() if key != "evidence"},
    ], user_id="alice", session_id="a", turn_id="t", source="turn_batch_review")
    assert len(result) == 3
    assert not supporting_events(db._get_conn(), ALICE, "m0:3")


def test_review_gets_the_current_episode_even_on_a_vector_miss(case):
    db, service, _ = case
    turn(db, "1", "甲项目差额抹零，主体货款已结清，附件另外结。")
    service.form_actions([EVENT], source="immediate", user_id="alice", session_id="a", turn_id="1")
    service.short_term.find_similar = Mock(return_value=[])
    decision = dict(BELIEF, aspect="附件结算方式", content="客户甲项目A附件单独结算。")
    actions = [dict(item, evidence_turn_ids=["1"], supported_by=["m0:1"]) for item in (BELIEF, decision)]
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content=json.dumps({"actions": actions}))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id="alice", session_id="a", batch_turns=1)
    prompt = llm.chat.call_args.kwargs["messages"][0]["content"]
    assert "m0:1 nature=event" in prompt.split("【本批已记录的经历】")[1].split("【相关历史经历】")[0]
    assert result.added == 2
    assert [service.short_term.get_active(i)["aspect"] for i in result.memory_ids] == [
        "主体货款", "附件结算方式",
    ]
    for mid in result.memory_ids:
        assert supporting_events(db._get_conn(), ALICE, f"m0:{mid}") == ["m0:1"]
        assert service.short_term.has_evidence(mid, (("message", "1"),))
    assert service.short_term.get_active(1)["reinforcement_count"] == 1
    llm.chat.assert_called_once()


@pytest.mark.parametrize("promote", [False, True])
def test_review_corrects_distortion_against_the_same_message_and_keeps_evidence(case, promote):
    db, service, extractor = case
    original = "砚叔那单今天又到账1000元，回单号QT729。先不用算钱。"
    turn(db, "1", original)
    block = json.dumps({"actions": [
        dict(EVENT, content=original + "暂不并入货款核算。", quote=original, importance=0.9),
        dict(EVENT, evidence=["person", "tool_result:99"], content="双方决定暂不入账。"),
    ]})
    assert extractor.execute_block(block, user_id="alice", session_id="a", turn_id="1") == [1]
    episode, = service.short_term.list_active()
    assert "暂不并入" in episode["content"]
    if promote:
        assert service.consolidate_for_dream()["created"] == 1
    ref = "m1:1" if promote else "m0:1"
    turn(db, "2", "那笔的回单我已经发过了。")
    turn(db, "3", "请核实一下。")
    summary = "结算测试员告知砚叔的订单新增到账1000元，回单号QT729。"
    fixed = dict(EVENT, content=summary, corrects=[ref], quote="又到账1000元，回单号QT729",
                 evidence_turn_ids=["T1"])
    fact = dict(BELIEF, subject="砚叔的订单", aspect="QT729", content="QT729到账1000元。",
                supported_by=[ref], evidence_turn_ids=["T1"])
    result, prompt = run_review(case, 3, actions=[fixed, fact])
    assert "直接来源=T1/person" in prompt and original in prompt
    assert (result.added, result.updated, result.rejected) == (1, 1, 0)
    assert service.short_term.get_active(2)["content"] == summary
    assert service.short_term.get_active(2)["event_time"] == episode["event_time"]
    assert supporting_events(db._get_conn(), ALICE, "m0:3") == ["m0:2"]
    old, new = read_evidence(db._get_conn(), "alice", "a", [ref, "m0:2"])["memories"]
    assert old["state"] == "corrected" and "历史经历" in old["note"]
    assert old["changes"] == [{"relation": "corrects", "new": "m0:2"}]
    assert new["changes"] == [{"relation": "corrects", "old": ref}]
    assert new["sources"] == old["sources"] and new["sources"][0]["text"] == original
    window = service.short_term.complete_window([], [], "砚叔的订单", person_id="alice")
    assert summary in str(window) and "暂不并入" not in str(window)
    assert not read_evidence(db._get_conn(), "bob", "b", [ref])["memories"][0]["sources"]


def test_long_message_only_visible_evidence_can_correct_an_episode(case):
    db, service, _ = case
    original = "Anna in London." + " " + "x" * 2050 + "hidden suffix"
    turn(db, "long", original)
    service.form_actions([dict(EVENT, quote="Anna in London.", content="Anna in Rome.")],
                         source="immediate", session_id="a", turn_id="long", user_id="alice")
    correction = dict(EVENT, evidence_turn_ids=["T1"], corrects=["m0:1"], content="Anna in London.")
    result, prompt = run_review(case, actions=[
        dict(correction, quote="hidden suffix"), dict(correction, quote="Anna in London.")])
    assert "hidden suffix" not in prompt and "Anna in London." in prompt
    assert (result.updated, result.rejected) == (1, 1)
    assert service.short_term.get_active(2)["content"] == correction["content"]
    assert db.get_user_message(1, "a")["content"] == original


def test_later_change_cannot_rewrite_what_was_reported_before(case):
    db, service, _ = case
    turn(db, "1", "我确认东库签收138米。")
    turn(db, "2", "刚才说错了，应该是136米。")
    first = dict(EVENT, content="对方最初报告东库签收138米。", quote="签收138米", corrects=[])
    service.form_actions([first], user_id="alice", session_id="a", turn_id="1", source="immediate")
    second = dict(EVENT, content="对方后来更正为136米。", quote="应该是136米", evidence_turn_ids=["T2"], corrects=[])
    result, _ = run_review(case, 2, actions=[
        dict(second, corrects=["m0:1"]), dict(second, supersedes=["m0:1"]),
        dict(second, corrects=["m0:1"], evidence_turn_ids=["T1"]), second,
    ])
    assert (result.added, result.updated, result.rejected) == (1, 0, 3)
    assert {m["content"] for m in service.short_term.list_active()} == {first["content"], second["content"]}


def test_episode_correction_checks_message_within_turn_and_rolls_back(case):
    db, service, _ = case
    db.log("a", "user", "周五去东馆。", "alice", metadata={"turn_id": "1"})
    db.log("a", "user", "周六去西馆。", "alice", metadata={"turn_id": "2", "steered_into_turn_id": "1"})
    db.log("a", "assistant", "知道了。", "alice", metadata={"turn_id": "1"})
    wrong = dict(EVENT, content="周五要去东馆参展。", quote="周五去东馆")
    service.form_actions([wrong], source="immediate", user_id="alice", session_id="a", turn_id="1")
    fixed = dict(wrong, content="对方打算周五去东馆。", corrects=["m0:1"], evidence_turn_ids=["T1"])
    other = dict(fixed, content="对方打算周六去西馆。", quote="周六去西馆")
    conn = db._get_conn()
    conn.execute("""CREATE TRIGGER fail_episode BEFORE UPDATE OF status ON memories0
                    WHEN NEW.status='historical' BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        run_review(case, actions=[fixed])
    assert [m["content"] for m in service.short_term.list_active()] == [wrong["content"]]
    assert conn.execute("SELECT count(*) FROM memory_evidence_links").fetchone()[0] == 1
    assert not conn.execute("SELECT 1 FROM memory_links").fetchone()
    conn.execute("DROP TRIGGER fail_episode")
    conn.commit()
    result, _ = run_review(case, actions=[other, fixed])
    assert (result.rejected, result.updated) == (1, 1)
    assert [m["content"] for m in service.short_term.list_active()] == [fixed["content"]]


def test_immediate_summary_keeps_a_separate_antecedent_without_moving_event_time(case):
    db, service, extractor = case
    turn(db, "1", "北库这笔业务是张建国签的。")
    turn(db, "x", "另一位是王先生。", "b", "bob")
    turn(db, "2", "他昨天又给我打了两万。")
    item = dict(EVENT, content="对方告知张建国再次付了两万元。", quote="他昨天又给我打了两万",
                context_quote="北库这笔业务是张建国签的")
    block = json.dumps(dict(actions=[item, dict(item, context_quote="另一位是王先生")]))
    assert extractor.execute_block(block, "alice", session_id="a", turn_id="2") == [1]
    episode = service.short_term.get_active(1)
    assert episode["content"] == item["content"]
    assert episode["event_time"] is None
    assert episode["evidence_time"] == episode["evidence_time_end"] == db.get_message_created_at(5, "a")
    sources = read_evidence(db._get_conn(), "alice", "a", ["m0:1"])["memories"][0]["sources"]
    assert len(sources) == 2
    context, = [s for s in sources if s.get("purpose")]
    assert "指代" in context["purpose"] and "张建国" in context["text"]
    _, prompt = run_review(case, 2)
    assert "直接来源=T2/person" in prompt and "指代依据=" in prompt


def test_immediate_person_quote_cannot_reuse_an_earlier_statement_or_own_recap(case):
    db, service, extractor = case
    turn(db, "1", "项目附件另计，单价每米32元。")
    db.log("a", "user", "请汇总前面的约定。", "alice", metadata={"turn_id": "2"})
    db.log("a", "user", "刚确认，主体货款结清。", "alice",
           metadata={"turn_id": "3", "steered_into_turn_id": "2"})
    db.log("a", "assistant", "单价每米32元。主体结清。", "alice", metadata={"turn_id": "2"})
    block = json.dumps({"actions": [
        dict(EVENT, content="本轮告知附件单价每米32元。", quote="单价每米32元"),
        dict(EVENT, content="对方刚确认主体货款结清。", quote="主体货款结清"),
        dict(EVENT, quote="  ", retention="long_term"),
    ]})
    extractor.execute_block(block, user_id="alice", session_id="a", turn_id="2")
    assert len(service.short_term.list_active()) == 1
    assert service.short_term.get_active(1)["nature"] == "event"
    assert not supporting_events(db._get_conn(), ALICE, "m0:1")
    assert db._get_conn().execute("SELECT count(*) FROM memories").fetchone()[0] == 0
    item = read_evidence(db._get_conn(), "alice", "a", ["m0:1"])["memories"][0]
    assert [s["text"] for s in item["sources"]] == ["刚确认，主体货款结清。"]


def test_review_turn_handles_resolve_only_inside_the_current_batch(case):
    db, service, _ = case
    turn(db, "a-long-unique-turn-id", "主体款当时还没收到。")
    turn(db, "receipt-verified", "主体款今天到账，核过结清了。")
    turn(db, "T1", "请总结一下。")
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content=json.dumps({"actions": [
        dict(BELIEF, evidence_turn_ids=["T2"]),
        dict(EVENT, evidence_turn_ids=["T4"]),
        dict(EVENT, evidence_turn_ids=["_T1"], content="对方提到原先还未收款。"),
    ]}))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id="alice", session_id="a")
    prompt = llm.chat.call_args.kwargs["messages"][0]["content"]
    assert '<turn id="T2">' in prompt and "receipt-verified" not in prompt
    assert '<turn id="_T1">' in prompt and "a-long-unique-turn-id" not in prompt
    assert (result.added, result.rejected) == (2, 1)
    assert service.short_term.has_evidence(1, (("message", "3"),))
    assert service.short_term.has_evidence(2, (("message", "1"),))


@pytest.mark.parametrize("promote", [False, True])
def test_review_inherits_checked_record_even_outside_top_k_and_preserves_sources(case, promote):
    db, service, _ = case
    fact = dict(BELIEF, subject="春展", aspect="场地", content="春展在西馆。", importance=.95)
    assert reviewed_turn(case, "before", fact["content"], [fact]) == [1]
    lookup = read_evidence(db._get_conn(), "alice", "a", ["m0:1"])
    lookup["memories"][0]["sources"][0]["text"] = "不应引用查阅缓存"
    if promote:
        assert service.consolidate_for_dream()["created"] == 1
    old = "m1:1" if promote else "m0:1"
    service.short_term.find_similar = Mock(return_value=[])
    meta = {"turn_id": "now"}
    msg = db.log("a", "user", "这次改到北馆。", "alice", metadata=meta)
    db.log("a", "tool", json.dumps(lookup), "alice", "memory_evidence", "check", meta)
    db.log("a", "assistant", "好。", "alice", metadata=meta)
    result, prompt = run_review(case, actions=[dict(fact, content="春展改到北馆。",
        supersedes=[old], evidence_turn_ids=["T1"], quote="这次改到北馆")])
    assert prompt.count(f"{old} nature=belief") == 1 and "查阅=T1 回查证据" in prompt
    assert "不应引用查阅缓存" not in prompt and "[tool_result:1 " not in prompt
    assert (result.updated, result.rejected) == (1, 0)
    previous, current = read_evidence(db._get_conn(), "alice", "a", [old, "m0:2"])["memories"]
    assert previous["state"] == "superseded" and previous["sources"][0]["text"] == fact["content"]
    assert [s["ref"] for s in current["sources"]] == [f"msg:{msg}"]


def test_review_prioritizes_checked_record_and_groups_same_object_facets(case, monkeypatch):
    from xiaomei_brain.base.message_utils import estimate_tokens

    db, service, _ = case
    facts = [dict(BELIEF, subject="旧宅", aspect=f"房间{i}", content=f"第{i}间在北面。")
             for i in range(16)]
    ids = reviewed_turn(case, "before", "按照原先的记录。", facts)
    assert len(ids) == 16
    service.short_term.find_similar = Mock(return_value=[])
    def consult(tid):
        meta = {"turn_id":tid}
        db.log("a", "user", "再核对一下。", "alice", metadata=meta)
        resp = read_evidence(db._get_conn(), "alice", "a", ["m0:1"])
        db.log("a", "tool", json.dumps(resp), "alice", "memory_evidence", tid, meta)
        db.log("a", "tool", "- [m0:2] [当前认知] [时间] 一条候选", "alice", "memory_search", tid, meta)
        db.log("a", "assistant", "好。", "alice", metadata=meta)
        _, prompt = run_review(case)
        return prompt.split("【已有认知（含本批）】")[1].split("【未分类旧记忆")[0]
    full = consult("all")
    assert full.count("【对象 s:1】") == 1 and full.count("nature=belief") == 16
    first = next(line for line in full.splitlines() if line.startswith("- [m0:1 "))
    monkeypatch.setattr("xiaomei_brain.memory.review.REVIEW_EXTRA_TOKENS", estimate_tokens(first))
    small = consult("few")
    assert "m0:1 nature=belief" in small and small.count("nature=belief") == 1


def test_review_inherits_only_visible_live_lookups_in_this_batch(case):
    db, service, _ = case
    turn(db, "other", "私有资料", "b", "bob")
    secret, = service.form_actions([dict(EVENT, content="仅限另一人。")], source="immediate",
                                   user_id="bob", session_id="b", turn_id="other")
    items = [dict(EVENT, id=f"e{i}", content=f"查阅测试经历{i}") for i in range(6)]
    visible, expired, earlier, future, failed, empty = reviewed_turn(case, "past", "我去了展会。", items)
    conn = db._get_conn()
    conn.execute("UPDATE memories0 SET valid_until=1 WHERE id=?", (expired,))
    conn.commit()
    service.short_term.find_similar = Mock(return_value=[])
    def search(tid, mid, **meta):
        db.log("a", "tool", f"- [m0:{mid}] [经历] [时间] 工具文本", "alice",
               "memory_search", tid, dict(turn_id=tid, **meta))
    search("past", earlier)
    turn(db, "t", "接着说。")
    search("t", visible)
    search("t", expired)
    search("t", secret.memory_id)
    search("t", failed, observation={"status":"failed"})
    db.log("a", "tool", json.dumps({"memories":[{"ref":f"m0:{empty}","sources":[]}]}),
           "alice", "memory_evidence", "empty", {"turn_id":"t"})
    search("future", future)
    result, prompt = run_review(case)
    assert result.changed_count == 0
    assert f"m0:{visible} nature=event" in prompt and "查阅=T1 检索候选" in prompt
    assert "工具文本" not in prompt and "仅限另一人" not in prompt
    assert prompt.count("查阅测试经历") == 1


def test_review_groups_by_meaning_not_storage_and_scopes_batch_lookup(case):
    db, service, _ = case
    turn(db, "old", "此前我和工厂对过账。", "b", "bob")
    turn(db, "new", "已经核对过，结清。")
    args = dict(source="dialogue", session_id="a", turn_id="new", user_id="alice")
    db.log("a", "tool", "实际核算结果", "alice", metadata={"turn_id": "new"})
    service.form_actions([dict(EVENT, importance=0.9), dict(BELIEF, evidence=["tool_result"],
                          basis="calculated", retention="long_term")], **args)
    assert service.consolidate_for_dream()["created"] == 1
    service.form_actions([dict(EVENT, content="不可见的私人记录")], source="immediate",
                         session_id="b", turn_id="old", user_id="bob")
    # Even an incorrect old evidence pointer cannot authorize access.
    conn = db._get_conn()
    conn.execute("UPDATE memory_evidence_links SET evidence_id='3' "
                 "WHERE memory_id=2 AND memory_layer='short_term'")
    conn.commit()
    service.short_term.find_similar = Mock(return_value=[])
    service.long_term.recall.return_value = [
        dict(conn.execute("SELECT * FROM memories WHERE id=2").fetchone()),
        {"id": 6, "nature": "event", "content": "早先核对的另一笔业务。"},
        dict(BELIEF, id=7),
    ]
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content='{"actions":[]}')
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    reviewer.review_next(person_id="alice", session_id="a", batch_turns=1)
    prompt = llm.chat.call_args.kwargs["messages"][0]["content"]
    current, history = prompt.split("【本批已记录的经历】")[1].split("【相关历史经历】")
    assert "m1:2 nature=event" in current and prompt.count("m1:2 nature=event") == 1
    assert "m1:6 nature=event" in history.split("【已有认知")[0]
    assert "m1:7 nature=belief" in history.split("【已有认知")[1]
    assert "m1:1 nature=belief" not in prompt
    assert "不可见的私人记录" not in prompt


def test_group_revision_respects_owner_even_with_foreign_candidates_and_joint_evidence(case):
    db, service, _ = case
    turn(db, "private", "私人单据暂未结清。")
    service.form_actions([BELIEF], source="turn_batch_review", user_id="alice", session_id="a", turn_id="private")
    args = dict(source="turn_batch_review", user_id="alice", session_id="g")
    turn(db, "1", "我们这批款还差两千。", "g")
    service.form_actions([dict(BELIEF, content="这批单据暂未结清。")], turn_id="1", **args)
    turn(db, "2", "我们这批款已经结清了。", "g")
    service.form_actions([dict(BELIEF, content="群内确认这批单据已结清。", evidence=["person", "agent"])],
                         turn_id="2", **args)
    service.short_term.find_similar = Mock(return_value=[service.short_term.get_active(1)])
    result = review_changes(case, [
        dict(old=old, new="m0:3", relation="supersedes") for old in ("m0:1", "m0:2")
    ], session="g")
    assert (result.updated, result.rejected) == (1, 1)
    assert service.short_term.get_active(1)["state"] == "current"
    assert [r["id"] for r in service.short_term.list_for_person("conversation:room")] == [3]
    history = read_evidence(db._get_conn(), "alice", "g", ["m0:2"])["memories"][0]
    assert history["state"] == "superseded"
    assert not read_evidence(db._get_conn(), "alice", "a", ["m0:2"])["memories"][0]["sources"]


def test_review_reorders_a_chain_by_evidence_not_json_order(case):
    db, service, _ = case
    for day in range(1, 4):
        item = dict(BELIEF, aspect="发货日期", content=f"本批发货改至5月{day}日。")
        turn(db, str(day), item["content"])
        service.form_actions([item], source="turn_batch_review", user_id="alice", session_id="a",
                             turn_id=str(day))
    result = review_changes(case, [
        dict(old="m0:2", new="m0:3", relation="supersedes"),
        dict(old="m0:1", new="m0:2", relation="supersedes"),
    ], turns=3)
    assert result.updated == 2
    assert [m["id"] for m in service.short_term.list_active()] == [3]
    middle = read_evidence(db._get_conn(), "alice", "a", ["m0:2"])["memories"][0]
    assert {"relation": "supersedes", "old": "m0:1"} in middle["changes"]
    assert {"relation": "supersedes", "new": "m0:3"} in middle["changes"]


def test_unresolved_conflict_is_not_a_replacement_and_invalid_changes_do_not_mutate(case):
    db, service, _ = case
    args = dict(source="turn_batch_review", user_id="alice", session_id="a")
    turn(db, "1", "现场说已签收。")
    service.form_actions([dict(BELIEF, content="现场说货物已签收。"), EVENT], turn_id="1", **args)
    turn(db, "2", "发货方说尚未到达。")
    service.form_actions([dict(BELIEF, content="发货方说尚未送达。"),
                          dict(BELIEF, content="只是我自己的猜测。", evidence=["agent"])],
                         turn_id="2", **args)
    r = review_changes(case, [
        dict(old="m0:1", new="m0:4", relation="supersedes"),
        dict(old="m0:2", new="m0:3", relation="corrects"),
        dict(old="m0:3", new="m0:1", relation="invalid"),
        dict(old="m0:1", new="m0:1", relation="corrects"),
        dict(old="m0:1", new="m0:3", relation="conflicts"),
    ])
    assert (r.updated, r.rejected) == (1, 4)
    # The assistant's unsupported guess is rejected at formation, not merely
    # prevented from overriding an existing belief during the next review.
    assert {m["id"] for m in service.short_term.list_active()} == {1, 2, 3}
    results = service.short_term.recall("是否已经签收？", person_id="alice")
    assert {m["id"] for m in results if m.get("disputed")} == {1, 3}
    out = read_evidence(db._get_conn(), "alice", "a", ["m0:1"])["memories"][0]
    assert out["changes"] == [{"relation": "conflicts", "new": "m0:3"}]


def test_inline_revisions_do_not_need_a_local_id_and_roll_back_together(case):
    db, service, _ = case
    amount = dict(BELIEF, subject="南桥仓", aspect="签收量", content="南桥仓签收152米。")
    reviewed_turn(case, "1", "南桥仓签收152米，余额7872元。", [
        dict(amount, importance=0.9),
        dict(amount, aspect="余额", content="南桥仓余额7872元。"),
    ])
    assert service.consolidate_for_dream()["created"] == 1
    turn(db, "2", "南桥仓回单看错了，签收149米，余款改为7614元。")
    fixed = dict(amount, evidence_turn_ids=["T1"], content="南桥仓签收149米。")
    result, prompt = run_review(case, actions=[
        dict(fixed, corrects=["m1:1", "m0:999"]),  # one invalid reference invalidates the whole group
        dict(fixed, corrects="m1:1"), dict(fixed, corrects=["m0:9999"]),
        dict(fixed, corrects=["m1:1"], conflicts=["m1:1"]),
        dict(fixed, corrects=["m1:1"]),
        dict(fixed, aspect="余额", content="南桥仓余额7614元。", corrects=["m0:2"]),
    ])
    assert (result.added, result.updated, result.rejected) == (2, 2, 4)
    assert '"corrects":[' in prompt
    assert {m["content"] for m in service.short_term.list_active()} == {"南桥仓签收149米。", "南桥仓余额7614元。"}
    old = read_evidence(db._get_conn(), "alice", "a", ["m1:1", "m0:2"])["memories"]
    assert all(m["state"] == "corrected" and "152米" in m["sources"][0]["text"] for m in old)
    assert {m["changes"][0]["new"] for m in old} == {"m0:3", "m0:4"}


def test_inline_conflicts_and_resolution_keep_independent_facts(case):
    db, service, _ = case
    initial = dict(BELIEF, subject="展览甲", aspect="场馆", content="展览甲场馆为北馆。")
    reviewed_turn(case, "1", "展览甲场馆为北馆。", [initial])
    reviewed_turn(case, "2", "有人说展览甲在南馆，等核实。", [
        dict(initial, content="展览甲另有南馆的说法。", conflicts=["m0:1"], state="pending")])
    assert {m["id"] for m in service.short_term.recall("展览甲", person_id="alice")
            if m.get("disputed")} == {1, 2}
    reviewed_turn(case, "3", "展览甲最终安排在东馆。", [
        dict(initial, content="展览甲最终安排在东馆。", supersedes=["m0:1", "m0:2"])])
    assert [m["id"] for m in service.short_term.list_active()] == [3]


@pytest.mark.parametrize("promote", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_only_explicit_review_decisions_mark_single_values_as_conflicting(case, promote, explicit):
    db, service, _ = case
    value = dict(single=True, value=80, unit="人", scope="本届")
    initial = dict(BELIEF, subject="春展", aspect="名额", content="春展名额80人。",
                   structured_value=value, importance=0.9)
    reviewed_turn(case, "1", "春展名额80人。", [initial])
    if promote:
        assert service.consolidate_for_dream()["created"] == 1
    turn(db, "2", "春展名额90人。")
    old_ref = "m1:1" if promote else "m0:1"
    claim = dict(initial, evidence_turn_ids=["T1"], structured_value=dict(value, value=90),
                 content="春展名额90人。")
    if explicit:
        claim["conflicts"] = [old_ref]
    result, _ = run_review(case, actions=[claim])
    assert (result.added, result.updated, result.rejected) == (1, int(explicit), 0)
    first, second = read_evidence(db._get_conn(), "alice", "a", [old_ref, "m0:2"])["memories"]
    assert first["state"] == second["state"] == "current"
    if not explicit:
        assert not first.get("changes") and not second.get("changes")
        assert not db._get_conn().execute("SELECT 1 FROM memory_links").fetchone()
        return
    assert first["changes"] == [{"relation": "conflicts", "new": "m0:2"}]
    assert second["changes"] == [{"relation": "conflicts", "old": old_ref}]
    current, long = service.short_term.complete_window([service.short_term.get_active(2)], [], "春展名额")
    assert len(current + long) == 2 and all(m.get("disputed") for m in current + long)


def test_independent_values_and_other_units_do_not_create_false_conflicts(case):
    db, service, _ = case
    item = dict(BELIEF, subject="春展", aspect="额度", content="春展额度80元。",
                structured_value=dict(single=True, value=80, unit="元", scope="本届"))
    reviewed_turn(case, "1", item["content"], [item])
    reviewed_turn(case, "2", "春展另有独立额度。", [
        dict(item, content=f"另一条额度记录{i}。", structured_value=dict(item["structured_value"], value=90, **kw))
        for i, kw in enumerate([{"single": False}, {"scope": "下一届"}, {"unit": "美元"}])])
    assert len(service.short_term.list_active()) == 4
    assert not db._get_conn().execute("SELECT 1 FROM memory_links").fetchone()


def test_review_corrects_long_term_using_new_local_id_and_keeps_history_on_promotion(case):
    db, service, _ = case
    turn(db, "1", "单价每米32元。")
    price = dict(BELIEF, aspect="单价", content="项目A单价每米32元。", importance=0.9)
    service.form_actions([price], source="turn_batch_review", turn_id="1", session_id="a", user_id="alice")
    service.consolidate_for_dream()
    turn(db, "2", "刚才单价说错了，应为每米23元。")
    new = dict(price, id="b1", content="项目A单价每米23元。", evidence_turn_ids=["T2"])
    r = review_changes(case, [dict(old="m1:1", new="b1", relation="corrects")], actions=[new])
    assert (r.added, r.updated, r.rejected) == (1, 1, 0)
    assert service.short_term.get_active(2)["content"] == new["content"]
    assert service.consolidate_for_dream()["created"] == 1
    conn = db._get_conn()
    old, latest = read_evidence(conn, "alice", "a", ["m1:1", "m1:2"])["memories"]
    assert old["state"] == "corrected" and old["sources"][0]["text"] == "单价每米32元。"
    assert latest["changes"] == [{"relation": "corrects", "old": "m1:1"}]
    assert latest["state"] == "current" and "23元" in latest["sources"][0]["text"]
    store = service.long_term
    # Even when the external vector index still ranks the older version first.
    table = Mock()
    table.search().metric().where().limit().to_list.return_value = [
        {"id": 1, "_distance": 0.01}, {"id": 2, "_distance": 0.2},
    ]
    store._get_lance_table = Mock(return_value=table)
    assert store.add_relation(2, 1, "temporal")
    assert store.get_relation_chain(2, user_id="alice") == []
    assert store.get_related(2, user_id="alice") == []
    assert store.get_relation_chain(1, user_id="alice") == []
    for rows in (store.get_recent(user_id="alice"), store.get_important(user_id="alice"),
                 store._vector_recall("单价", "alice", 5, query_vector=[1, 0]),
                 store._keyword_recall("单价", "alice", 5), store.list_person_memories("alice"),
                 store.search_by_tags(["event"], user_id="alice")):
        assert [r["id"] for r in rows] == [2]


def review_changes(case, changes, *, actions=(), turns=2, person="alice", session="a"):
    db, service, _ = case
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content=json.dumps({"actions": actions, "changes": changes}))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id=person, session_id=session, batch_turns=turns)
    llm.chat.assert_called_once()
    return result


def test_review_closes_earlier_claims_without_rewriting_experiences(case):
    db, service, _ = case
    args = dict(source="turn_batch_review", user_id="alice", session_id="a")
    turn(db, "1", "第一车签收820平方，每平方100元，已收8万，尚差2000元，余款约好23日打。")
    gap = dict(BELIEF, aspect="账面差额", content="第一车尚差2000元。")
    pending = dict(BELIEF, aspect="到账状态", content="第一车尾款未确认到账。")
    service.form_actions([dict(EVENT, content="对方提供第一车的签收记录和初次收款。"),
                          dict(gap, supported_by=["e1"]), pending], turn_id="1", **args)
    turn(db, "2", "第一车尾款25日收到，结清。")
    service.form_actions([dict(BELIEF, content="第一车货款已结清。")], turn_id="2", **args)
    turn(db, "3", "第二车预付款未付，等到账再发货。")
    service.form_actions([dict(BELIEF, subject="第二车", content="第二车等待预付款。")],
                         turn_id="3", **args)
    service.short_term.find_similar = Mock(return_value=[])
    result = review_changes(case, [
        dict(old=ref, new="m0:4", relation="supersedes",
             same_aspect_reason="两项都是第一车主体货款尾款是否仍未结清，不含附件。")
        for ref in ("m0:2", "m0:3")
    ], turns=3)
    assert (result.updated, result.added, result.rejected) == (2, 0, 0)
    assert {m["id"] for m in service.short_term.recall("货款", person_id="alice")} == {1, 4, 5}
    assert {m["id"] for m in service.short_term.list_for_person("alice")} == {1, 4, 5}
    conn = db._get_conn()
    old = conn.execute("SELECT * FROM memories0 WHERE id=2").fetchone()
    assert old["state"] == "superseded" and old["content"] == gap["content"]
    assert old["valid_until"] == service.short_term.get_active(4)["valid_from"]
    current, prior = read_evidence(conn, "alice", "a", ["m0:4", "m0:2"])["memories"]
    assert {c["old"] for c in current["changes"]} == {"m0:2", "m0:3"}
    assert prior["state"] == "superseded" and "历史" in prior["note"]
    assert prior["changes"] == [{"relation": "supersedes", "new": "m0:4",
                                 "reason": "两项都是第一车主体货款尾款是否仍未结清，不含附件。"}]
    assert "签收820" in prior["sources"][0]["text"]
    assert "25日收到" in current["sources"][0]["text"]
    other = read_evidence(conn, "bob", "b", ["m0:2"])["memories"][0]
    assert not other["sources"] and "changes" not in other


def test_event_follows_revisions_even_if_current_words_are_unrelated(case):
    db, service, _ = case
    args = dict(source="turn_batch_review", user_id="alice", session_id="a")
    turn(db, "1", "船票改签，出发前还欠2000元，附加费另计。")
    service.form_actions([
        dict(EVENT, content="船票改签，出发前还欠2000元。", quote="船票改签，出发前还欠2000元"),
        dict(BELIEF, content="出发前还欠2000元。", quote="还欠2000元", supported_by=["e1"]),
        dict(BELIEF, content="船票附加费单独计算。", quote="附加费另计"),
    ], turn_id="1", **args)
    assert supporting_events(db._get_conn(), ALICE, "m0:2") == ["m0:1"]
    assert not supporting_events(db._get_conn(), ALICE, "m0:3")
    turn(db, "2", "刚刚收到一半。")
    service.form_actions([dict(BELIEF, content="已经收到一半款项。")], turn_id="2", **args)
    turn(db, "3", "现已全部付清。")
    service.form_actions([dict(BELIEF, content="现已全部付清。", importance=0.9)], turn_id="3", **args)
    result = review_changes(case, [
        dict(old="m0:2", new="m0:4", relation="supersedes"),
        dict(old="m0:4", new="m0:5", relation="supersedes"),
    ], turns=3)
    assert result.updated == 2
    store = service.short_term
    assert store.recall("船票改签", person_id="alice", limit=1)[0]["id"] == 5
    assert service.consolidate_for_dream()["created"] == 1
    recent, long = store.complete_window([store.get_active(1)], [], "船票改签")
    assert recent[0]["nature"] == "event"
    assert [(m["id"], m["content"]) for m in long] == [(1, "现已全部付清。")]


def test_pending_belief_survives_promotion_until_confirmation(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import (
        _render_short_term_memories, _render_longterm_memories,
    )
    db, service, _ = case
    args = dict(source="turn_batch_review", user_id="alice", session_id="a")
    turn(db, "1", "两边分别说76米和80米，数量未定。")
    service.form_actions([
        EVENT, dict(BELIEF, aspect="数量", content="双方报数不一致，尚未确认。", state="pending",
                    importance=0.9, supported_by=["e1"]),
    ], turn_id="1", **args)
    assert service.consolidate_for_dream()["created"] == 1
    store = service.short_term
    recent, long = store.complete_window([store.get_active(1)], [], "数量")
    si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=recent, recalled_memories=long))
    rendered = "\n".join(_render_longterm_memories(si))
    assert "尚待核实" in rendered and "m1:1" in rendered and "对方告知" in rendered
    assert "联想到的经历" in "\n".join(_render_short_term_memories(si))
    turn(db, "2", "签字单确认78米。")
    service.form_actions([dict(BELIEF, aspect="数量", content="签字单确认78米。")], turn_id="2", **args)
    r = review_changes(case, [dict(old="m1:1", new="m0:3", relation="supersedes")])
    assert r.updated == 1
    recent, long = store.complete_window([store.get_active(1)], [], "数量")
    assert [m["id"] for m in recent] == [3, 1] and not long
    si.memory.short_term_memories = recent
    text = "\n".join(_render_short_term_memories(si))
    assert text.index("当前认知") < text.index("联想到的经历")
    assert "尚待核实" not in text and "78米" in text and "客户甲项目A本批" in text


@pytest.mark.parametrize("sid,person", [("b", "bob"), ("g", "alice")])
def test_corrupt_links_do_not_pull_other_owners_into_the_window(case, sid, person):
    db, service, _ = case
    turn(db, "1", "没有报价的历史经历")
    turn(db, "2", "不公开的其他项目价格", sid, person)
    service.form_actions([EVENT], source="immediate", user_id="alice", session_id="a", turn_id="1")
    service.form_actions([BELIEF], source="turn_batch_review", user_id=person, session_id=sid, turn_id="2")
    store = service.short_term
    conn = db._get_conn()
    conn.execute("INSERT INTO memory_links(source_uid,target_uid,relation,created_at) VALUES (?,?,'supports',1)",
                 (store.get_active(1)["memory_uid"], store.get_active(2)["memory_uid"]))
    conn.commit()
    assert [m["id"] for m in store.recall("项目", person_id="alice")] == [1]


def test_object_and_aspect_rank_a_concise_conclusion_and_reject_self_citations(case):
    db, service, _ = case
    args = dict(source="turn_batch_review", user_id="alice", session_id="a")
    turn(db, "1", "北库第一车墙板起初还欠2000元。")
    service.form_actions([dict(EVENT, content="客户丙北库第一车墙板还欠2000元，另有不同规格的附件和运输费用。")],
                         turn_id="1", **args)
    turn(db, "2", "第一车的货款结清了。")
    service.form_actions([
        dict(BELIEF, subject="客户丙北库第一车墙板", aspect="未收金额", content="已结清，差额为零。"),
        dict(BELIEF, basis="observed", content="另一项目的价格恐怕也有错。", evidence=["agent"]),
        dict(EVENT, content="我提出了一个疑问。", evidence=["agent"]),
    ], turn_id="2", **args)
    store = service.short_term
    assert len(store.list_active()) == 3
    assert store.recall("客户丙北库第一车墙板还欠多少钱？", person_id="alice")[0]["id"] == 2
    before = service.long_term._embed_batch.call_count
    store.recall("换一个问法", person_id="alice", query_vector=[0.8, 0.2])
    assert service.long_term._embed_batch.call_count == before


def test_unbound_episodes_survive_focused_recall_without_binding_or_crossing_scopes(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_short_term_memories
    from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools

    db, service, _ = case
    store = service.short_term
    reviewed_turn(case, "plan", "春季影展的具体安排还未确定。", [
        dict(BELIEF, subject="春季影展", aspect=aspect, state="pending", content=f"春季影展的{aspect}待定。")
        for aspect in ("地点", "时间", "主持人", "嘉宾")
    ] + [dict(BELIEF, subject="秋季影展", aspect="时间", content="秋季影展十月开始。")])
    with closing(PeopleStore(db.db_path)) as people:
        people.ensure_session("later", "person", "alice")
    for tid, text, sid, who in [
        ("hall", "场馆订在东方剧院。", "later", "alice"),
        ("date", "开幕定在五月初。", "later", "alice"),
        ("private", "另一个人的秘密安排。", "b", "bob"),
        ("group", "另一个群的活动。", "g", "alice"),
    ]:
        turn(db, tid, text, sid, who)
        service.form_actions([dict(EVENT, quote=text, content=text)], source="immediate",
                             user_id=who, session_id=sid, turn_id=tid)
    query = "春季影展的时间地点有消息吗？"
    seeds = store.recall(query, person_id="alice", limit=3, query_vector=[1., 0.])
    assert len(seeds) == 3 and seeds[0]["nature"] == "belief"
    assert {m["id"] for m in seeds[1:]} == {6, 7}
    assert all(not m["subjects"] for m in seeds[1:])
    short, _ = store.complete_window(seeds, [], query, person_id="alice")
    assert sorted(m["id"] for m in short) == [1, 2, 3, 4, 6, 7]
    si = SimpleNamespace(memory=SimpleNamespace(short_term_memories=short))
    view = "\n".join(_render_short_term_memories(si))
    assert "联想到的经历" in view and view.count("未关联对象") == 2
    assert "春季影展" in view and "东方剧院" in view
    tool = create_memory_search_tools(SimpleNamespace(
        short_term_memory=store, longterm_memory=service.long_term, user_id="alice"))[0]
    result = tool.execute(query=query, top_k=3)
    assert "东方剧院" in result and "五月初" in result
    assert "候选记忆" in result and "经历，非现状 · 未关联对象" in result
    direct = tool.execute(query=query, subject_ref="s:1")
    assert "尚待核实" in direct and "东方剧院" not in direct and "五月初" not in direct
    empty = subjects.identify(store._get_conn(), ALICE, "冬季影展", create=True)
    assert store.complete_window(seeds, [], query, person_id="alice", subject_ref=f"s:{empty}") == ([], [])
    # With no semantic match, unrelated independent episodes must not pad a known object.
    cold = store.recall(query, person_id="alice", query_vector=[0., 1.])
    assert all(m["nature"] == "belief" for m in cold)


def test_recall_ranks_instead_of_dropping_partial_names(case):
    db, service, _ = case
    turn(db, "1", "甲乙各自的邀请函内容不同。")
    service.form_actions([
        dict(BELIEF, subject=who + "展馆邀请函", aspect="日期", content="开幕日为五月八日。")
        for who in ("东园甲", "西园乙")
    ], source="turn_batch_review", user_id="alice", session_id="a", turn_id="1")
    store = service.short_term
    def hits(query):
        return {m["id"] for m in store.recall(query, person_id="alice")}
    assert hits("西园乙的邀请函日期？") == {1, 2}
    assert store.recall("西园乙的邀请函日期？", person_id="alice", limit=1)[0]["id"] == 2
    assert hits("比较东园甲和西园乙的展馆邀请函") == {1, 2}
    assert hits("展馆邀请函") == {1, 2}
    assert hits("五月八日") == {1, 2}


def test_scoped_exception_is_recalled_from_semantic_evidence_not_punctuation(case):
    db, service, _ = case
    store = service.short_term
    text = ("青棠班和砾川班通常周六上课。青棠班第六次课改在周日下午两点，"
            "在弦月教室由周锦川代课。青棠班第八次课改到周五。")
    sub = dict(BELIEF, subject="青棠班第六次课", quote=text)
    reviewed_turn(case, "schedule", text, [
        dict(BELIEF, subject=name, aspect="时间", content="通常周六上课。")
        for name in ("青棠班", "砾川班")
    ] + [
        dict(sub, aspect="时间", content="周日下午两点。", importance=0.9),
        dict(sub, aspect="教室", related_subject="弦月教室", content="在弦月教室上课。"),
        dict(sub, aspect="代课人", related_subject="周锦川", content="由周锦川代课。"),
        dict(BELIEF, subject="青棠班第八次课", aspect="时间", content="周五上课。"),
    ])
    query = "青棠班第六、七次课和砾川班第六次课，分别在哪、谁上课？"
    hit = dict(store.get_active(3), semantic_match=0.96)
    def window(q, **kw):
        short, long = store.complete_window([hit], [], q, person_id="alice", **kw)
        return {m["content"] for m in short + long}

    expected = {"通常周六上课。", "周日下午两点。", "在弦月教室上课。", "由周锦川代课。"}
    assert window(query) == expected
    assert window(query.replace("第六、七次课", "第七、六次课")) == expected
    assert window("青棠班以及砾川班，临时调整是什么？") == expected
    assert set(subjects.named(db._get_conn(), ALICE, query)) == {1, 2}
    sid, = subjects.subject_ids(db._get_conn(), ALICE, "青棠班")
    assert window(query, subject_ref=f"s:{sid}") == {"通常周六上课。"}
    assert service.consolidate_for_dream()["created"] == 1
    promoted = dict(store._get_conn().execute("SELECT * FROM memories").fetchone(), semantic_match=.96)
    short, long = store.complete_window([], [promoted], query, person_id="alice")
    assert {m["content"] for m in short + long} == expected
    assert store.complete_window([hit], [promoted], query, person_id="bob") == ([], [])


def test_weak_name_overlap_does_not_displace_a_strong_vector_hit(case):
    db, service, _ = case
    store = service.short_term
    reviewed_turn(case, "intro", "北区冷凝机和南方仓库都已验收。", [
        dict(BELIEF, subject=name, aspect="日期", content=f"{name}周五验收。")
        for name in ("北区冷凝机", "南方仓库")])
    query = "北区的储存场所"
    assert subjects.named(db._get_conn(), ALICE, query) == [1]
    store._cached_vectors = Mock(return_value={1: [0., 1.], 2: [1., 0.]})
    hit, = store.recall(query, person_id="alice", query_vector=[1., 0.], limit=1)
    assert hit["subject"] == "南方仓库"
    rows, _ = store.complete_window([hit], [], query, person_id="alice")
    assert {row["subject"] for row in rows} == {"北区冷凝机", "南方仓库"}
    assert not subjects.subject_ids(db._get_conn(), ALICE, query)


def test_secondary_object_uses_vectors_without_text_gate_and_obeys_scope(case):
    _, service, _ = case
    store = service.short_term
    reviewed_turn(case, "machines", "安装了蓝亭泵站、北区冷凝机和南区冷凝机。", [
        dict(BELIEF, subject=name, aspect="位置", content=name + "在" + room, importance=0.9)
        for name, room in (("蓝亭泵站", "A座"), ("北区冷凝机", "B座"), ("南区冷凝机", "C座"))
    ] + [dict(BELIEF, subject="蓝亭泵站", aspect="负责人", content="蓝亭泵站由罗航负责。", importance=0.9)])
    query = "蓝亭泵站和2号设备在哪？"
    store._cached_vectors = Mock(return_value={1: [1., 0.], 2: [1., 0.], 3: [0., 1.], 4: [0., 1.]})
    target = {"蓝亭泵站", "北区冷凝机"}
    short = store.recall(query, person_id="alice", query_vector=[1., 0.], limit=2)
    assert {m["subject"] for m in short} == target
    seeds = [dict(store.get_active(i), semantic_match=score)
             for i, score in [(1, .94), (2, .92), (3, .20)]]
    def shown(text, **kwargs):
        rows, _ = store.complete_window(seeds, [], text, person_id="alice", **kwargs)
        return {m["subject"] for m in rows}
    assert shown(query) == target
    seeds[1]["semantic_match"] = .10
    assert shown("蓝亭泵站的位置？") == {"蓝亭泵站"}
    seeds[1]["semantic_match"] = .92
    assert shown(query, subject_ref="s:1") == {"蓝亭泵站"}
    assert store.complete_window(seeds, [], query, person_id="bob") == ([], [])
    assert service.consolidate_for_dream()["created"] == 4
    long = service.long_term
    long.recall = LongTermMemory.recall.__get__(long)
    raw = [dict(row, semantic_match=.95 if row["subject"] in target else .10)
           for row in store._get_conn().execute("SELECT * FROM memories")]
    long._vector_recall = Mock(return_value=raw)
    hits = long.recall(query, user_id="alice", top_k=2)
    assert {m["subject"] for m in hits} == target
    _, window = store.complete_window([], hits, query, person_id="alice")
    assert {m["subject"] for m in window} == target


def test_old_agent_only_observation_is_auditable_but_not_recalled_reviewed_or_promoted(case):
    db, service, _ = case
    turn(db, "1", "帮我看看是不是已经完成了。")
    service.form_actions([dict(BELIEF, basis="observed", importance=0.9)],
                         source="turn_batch_review", user_id="alice", session_id="a", turn_id="1")
    conn = db._get_conn()
    conn.execute("UPDATE memory_evidence_links SET evidence_id='2' WHERE memory_id=1")
    conn.commit()
    assert read_evidence(conn, "alice", "a", ["m0:1"])["memories"][0]["sources"][0]["source"] == "agent"
    assert service.short_term.recall("主体货款", person_id="alice") == []
    llm = Mock()
    llm.chat.return_value = SimpleNamespace(content='{"actions":[]}')
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    reviewer.review_next(person_id="alice", session_id="a", batch_turns=1)
    assert "m0:1 nature=belief" not in llm.chat.call_args.kwargs["messages"][0]["content"]
    assert service.consolidate_for_dream()["created"] == 0
    assert service.short_term.get_active(1)["content"] == BELIEF["content"]
