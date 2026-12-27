"""Exercise ordinary memory formation with real SQLite stores, without a live model."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.base.sqlite_store import SQLiteStore
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.evidence import read_evidence
from xiaomei_brain.memory.evolution import ensure_evolution_schema, link_support, supporting_events
from xiaomei_brain.memory.extractor import MemoryExtractor
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.longterm import LongTermMemory
from xiaomei_brain.memory.review import TurnBatchMemoryReviewer
from xiaomei_brain.memory.scope import MemoryScope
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


def test_separate_promotions_and_reopening_the_database_preserve_support(case):
    db, service, _ = case
    turn(db, "1", "这批差额抹零，主体货款结清。")
    args = dict(user_id="alice", session_id="a", source="immediate")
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


def test_immediate_links_survive_promotion_and_keep_separate_evidence(case):
    db, service, extractor = case
    conn = db._get_conn()
    statement = "差的73元抹零，这批货款结清了。"
    turn(db, "1", statement)
    db.log("a", "tool", "4000mm × 36 = 144米", "alice", metadata={"turn_id": "1"})
    block = json.dumps({"actions": [
        dict(BELIEF, supported_by=["e1"], importance=0.9),
        dict(EVENT, retention="long_term"),
        dict(BELIEF, aspect="折弯件长度", basis="calculated", content="项目A折弯件长144米。",
             evidence=["tool_result"], importance=0.9),
    ]})
    extractor.execute_block(block, user_id="alice", session_id="a", turn_id="1")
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
                         source="immediate", user_id="alice", session_id="a", turn_id="a")
    assert not link_support(conn, ALICE, "m0:1", "m0:4")
    assert not link_support(conn, ALICE, "m0:2", "m0:4")
    assert not link_support(conn, ALICE, "m0:4", "m0:3")
    assert link_support(conn, ALICE, "m0:3", "m0:4")
    assert supporting_events(conn, ALICE, "m0:4") == ["m0:3"]
    assert supporting_events(conn, MemoryScope.from_key("bob"), "m0:4") == []


def test_review_sees_the_original_belief_and_reinforces_only_new_evidence(case):
    db, service, _ = case
    turn(db, "1", "客户甲项目A本批主体货款已结清。")
    service.form_actions([BELIEF], source="immediate", session_id="a", user_id="alice", turn_id="1")
    turn(db, "2", "折弯件另结。")
    turn(db, "3", "我核对过，项目A本批主体货款确实结清了。")
    llm = Mock()
    action = dict(BELIEF, operation="REINFORCE", target_memory_id="m0:1")
    llm.chat.return_value = SimpleNamespace(content=json.dumps({
        "actions": [dict(action, evidence_turn_ids=[t]) for t in ("1", "3")],
    }))
    reviewer = TurnBatchMemoryReviewer(llm_client=llm, conversation_db=db,
                                       formation_service=service, longterm_memory=service.long_term)
    result = reviewer.review_next(person_id="alice", session_id="a")
    prompt = llm.chat.call_args.kwargs["messages"][0]["content"]
    assert "m0:1 nature=belief subject=客户甲项目A本批 aspect=主体货款 basis=stated" in prompt
    assert result.reinforced == 1
    assert service.short_term.get_active(1)["reinforcement_count"] == 2


def test_same_evidence_is_not_another_endorsement_and_episodes_remain_distinct(case):
    db, service, _ = case
    turn(db, "1", "我确认本次货款抹零后已结清。")
    args = dict(user_id="alice", session_id="a", turn_id="1", source="immediate")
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
    ], user_id="alice", session_id="a", turn_id="t", source="immediate")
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


def test_immediate_person_quote_cannot_reuse_an_earlier_statement_or_own_recap(case):
    db, service, extractor = case
    turn(db, "1", "项目附件另计，单价每米32元。")
    db.log("a", "user", "请汇总前面的约定。", "alice", metadata={"turn_id": "2"})
    db.log("a", "user", "刚确认，主体货款结清。", "alice",
           metadata={"turn_id": "3", "steered_into_turn_id": "2"})
    db.log("a", "assistant", "单价每米32元。主体结清。", "alice", metadata={"turn_id": "2"})
    block = json.dumps({"actions": [
        dict(EVENT, content="本轮告知附件单价每米32元。", quote="单价每米32元"),
        dict(BELIEF, quote="主体货款结清", supported_by=["e1"]),
        dict(BELIEF, quote="  ", retention="long_term"),
    ]})
    extractor.execute_block(block, user_id="alice", session_id="a", turn_id="2")
    assert len(service.short_term.list_active()) == 1
    assert service.short_term.get_active(1)["nature"] == "belief"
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


def test_review_groups_by_meaning_not_storage_and_scopes_batch_lookup(case):
    db, service, _ = case
    turn(db, "old", "此前我和工厂对过账。", "b", "bob")
    turn(db, "new", "已经核对过，结清。")
    args = dict(source="immediate", session_id="a", turn_id="new", user_id="alice")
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
    assert "m1:1 nature=belief" in history.split("【已有认知")[1]
    assert "不可见的私人记录" not in prompt
