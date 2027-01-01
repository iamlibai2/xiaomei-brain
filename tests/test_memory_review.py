from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from xiaomei_brain.cognition import CognitiveSpace
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.review import (
    MemoryReviewProtocolError,
    TurnBatchMemoryReviewer,
)
from xiaomei_brain.memory.short_term import (
    ShortTermMemoryCandidate,
    ShortTermMemoryStore,
)
from xiaomei_brain.consciousness.internal_display import InternalDisplay
from xiaomei_brain.consciousness.internal_processing import InternalProcessingReport


class StubLLM:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict] = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=self.content)


def _log_turn(
    db: ConversationDB,
    *,
    person_id: str,
    session_id: str,
    turn_id: str,
    user: str,
    assistant: str,
) -> tuple[int, int]:
    user_id = db.log(
        session_id,
        "user",
        user,
        user_id=person_id,
        metadata={"turn_id": turn_id},
    )
    assistant_id = db.log(
        session_id,
        "assistant",
        assistant,
        user_id=person_id,
        metadata={"turn_id": turn_id},
    )
    return int(user_id), int(assistant_id)


def _reviewer(tmp_path, response: str):
    db_path = tmp_path / "brain.db"
    db = ConversationDB(db_path)
    short_term = ShortTermMemoryStore(str(db_path))
    long_term = MagicMock()
    long_term.recall.return_value = []
    long_term._embed_batch.side_effect = lambda texts: [
        [1.0, float(index + 1) / 100.0] for index, _ in enumerate(texts)
    ]
    formation = MemoryFormationService(
        short_term=short_term,
        long_term=long_term,
        conversation_db=db,
    )
    llm = StubLLM(response)
    reviewer = TurnBatchMemoryReviewer(
        llm_client=llm,
        conversation_db=db,
        formation_service=formation,
        longterm_memory=long_term,
    )
    return reviewer, db, short_term, llm


def test_one_call_reviews_only_its_batch_and_reactivates_previous_focus(tmp_path):
    reviewer, db, _, llm = _reviewer(tmp_path, """{"actions":[],"threads":[
        {"activity":"new","focus":"核实展览场馆","open":"场馆未定"},
        {"activity":"new","focus":"筹备用车","understanding":"时间未定"}]}""")
    space = CognitiveSpace()
    agent = SimpleNamespace(user_id="alice", memory_scope_id="alice", session_id="s")
    space.begin_chat(agent)
    for i in range(6):
        _log_turn(db, person_id="alice", session_id="s", turn_id=str(i),
                  user=f"讨论第{i}件事", assistant="收到")
    result = reviewer.review_next(person_id="alice", session_id="s", cognition=space)
    assert result.processed and not result.changed_count
    assert len(llm.calls) == 1
    assert "讨论第3件事" not in llm.calls[0]["messages"][0]["content"]
    prompt = space.begin_chat(agent).prompt([])
    assert "筹备用车" in prompt and "核实展览场馆" not in prompt and "时间未定" not in prompt
    llm.content = '{"actions":[],"threads":[{"activity":2,"done":true},{"activity":1}]}'
    reviewer.review_next(person_id="alice", session_id="s", cognition=space)
    assert len(llm.calls) == 2
    second = llm.calls[1]["messages"][0]["content"]
    assert "核实展览场馆" in second and "场馆未定" not in second and "时间未定" not in second
    prompt = space.begin_chat(agent).prompt([])
    assert "核实展览场馆" in prompt and "筹备用车" not in prompt
    assert db.get_memory_review_checkpoint("alice", "s")["reviewed_turn_count"] == 6


def test_thread_updates_wait_for_checkpoint_and_invalid_threads_do_not_block_memory(tmp_path, monkeypatch):
    reviewer, db, _, llm = _reviewer(tmp_path, """{"actions":[],"threads":[
        {"activity":"new","focus":"未提交"}]}""")
    space = CognitiveSpace()
    agent = SimpleNamespace(user_id="alice", memory_scope_id="alice", session_id="s")
    space.begin_chat(agent)
    space.begin_review("alice", "s", []).commit([{"activity":"new","focus":"原有思路"}])
    for i in range(3):
        _log_turn(db, person_id="alice", session_id="s", turn_id=str(i), user="场馆还没定", assistant="收到")
    with monkeypatch.context() as patch:
        patch.setattr(db, "advance_memory_review_checkpoint", MagicMock(side_effect=RuntimeError("failed")))
        with pytest.raises(RuntimeError, match="failed"):
            reviewer.review_next(person_id="alice", session_id="s", cognition=space)
    assert "未提交" not in space.begin_chat(agent).prompt([])
    llm.content = """{"actions":[{"content":"场馆还没定","evidence_turn_ids":["T1"],
                     "evidence":["person"]}],"threads":{"activity":"new"}}"""
    result = reviewer.review_next(person_id="alice", session_id="s", cognition=space)
    assert result.added == 1
    assert "原有思路" in space.begin_chat(agent).prompt([])


def test_review_links_only_selected_speakers_of_completed_turns(tmp_path):
    reviewer, db, _, llm = _reviewer(tmp_path, """{"actions":[
        {"content":"折弯必须单独结算","evidence_turn_ids":["t"],"evidence":["person"]},
        {"content":"我承诺重新核对结算","evidence_turn_ids":["t"],"evidence":["agent"]},
        {"content":"引用批次之外的轮次","evidence_turn_ids":["t","other"],"evidence":["person"]}
    ]}""")
    first = db.log("s", "user", "折弯单独结算", "alice", metadata={"turn_id":"t"})
    for _ in range(201):
        db.log("s", "assistant", "中间调用", "alice",
               metadata={"turn_id":"t", "tool_calls":[{"id":"call"}]})
    assert not db.get_next_memory_review_batch("alice", "s", batch_turns=1)
    steer = db.log("s", "user", "以签收为准", "alice",
                   metadata={"turn_id":"steer", "steered_into_turn_id":"t"})
    reply = db.log("s", "assistant", "我会复核", "alice", metadata={"turn_id":"t"})
    result = reviewer.review_next(person_id="alice", session_id="s", batch_turns=1)
    a, b = result.memory_ids
    rows = db._get_conn().execute(
        "SELECT memory_id, evidence_id FROM memory_evidence_links WHERE evidence_type='message'"
    )
    assert {tuple(row) for row in rows} == {(a, str(first)), (a, str(steer)), (b, str(reply))}
    prompt = llm.calls[0]["messages"][0]["content"]
    assert "person] 以签收为准" in prompt and "agent] 我会复核" in prompt
    assert "中间调用" not in prompt


def test_review_uses_bounded_reading_evidence_without_shell_logs(tmp_path):
    reviewer, db, _, llm = _reviewer(tmp_path, """{"actions":[
        {"nature":"belief","basis":"observed","subject":"目录","aspect":"页数",
         "content":"目录共三页","evidence_turn_ids":["T1"],"evidence":["tool_result:1"]},
        {"nature":"belief","basis":"stated","subject":"目录","aspect":"页数",
         "content":"人物说目录共三页","evidence_turn_ids":["T1"],"evidence":["tool_result:1"]}
    ]}""")
    meta = {"turn_id":"t"}
    db.log("s", "user", "帮我看看", "alice", metadata=meta)
    mid = db.log("s", "tool", '{"content":"目录共三页' + "x"*600 + '末尾"}',
                 "alice", "read_document", "a", meta)
    db.log("s", "tool", '{"content":"shell输出"}', "alice", "bash", "b", meta)
    db.log("s", "assistant", "看过了", "alice", metadata=meta)
    result = reviewer.review_next(person_id="alice", session_id="s", batch_turns=1)
    prompt = llm.calls[0]["messages"][0]["content"]
    assert "目录共三页" in prompt and "末尾" not in prompt and "shell输出" not in prompt
    assert len(result.memory_ids) == 1
    link, = db._get_conn().execute(
        "SELECT evidence_id FROM memory_evidence_links WHERE evidence_type='tool_result'")
    assert link[0] == str(mid)


def test_review_keeps_person_statements_separate_from_own_doubts(tmp_path):
    reviewer, db, short, llm = _reviewer(tmp_path, """{"actions":[
        {"nature":"belief","basis":"stated","subject":"春展","aspect":"新增名额",
         "content":"春展新增18个名额。","quote":"增加了18个名额",
         "evidence_turn_ids":["T1"],"evidence":["person"]},
        {"nature":"belief","basis":"stated","subject":"春展","aspect":"是否计入总数",
         "state":"pending","content":"新增名额是否计入总数待定。",
         "evidence_turn_ids":["T1"],"evidence":["agent"]},
        {"nature":"belief","basis":"stated","subject":"春展","aspect":"费用",
         "state":"pending","content":"春展的场地费未定。","quote":"场地费还没定",
         "evidence_turn_ids":["T2"],"evidence":["person"]},
        {"nature":"belief","basis":"stated","subject":"春展","aspect":"总数",
         "content":"春展的总名额有待核实。","quote":"我不确定要不要计入总数",
         "evidence_turn_ids":["T1"],"evidence":["person"]}
    ]}""")
    first, _ = _log_turn(db, person_id="alice", session_id="s", turn_id="a",
                         user="春展增加了18个名额，先不用算。", assistant="我不确定要不要计入总数。")
    second, _ = _log_turn(db, person_id="alice", session_id="s", turn_id="b",
                          user="场地费还没定。", assistant="收到。")
    result = reviewer.review_next(person_id="alice", session_id="s", batch_turns=2)
    assert (result.added, result.rejected) == (2, 2)
    added, fee = result.memory_ids
    assert short.get_active(added)["state"] == "current"
    assert short.get_active(fee)["state"] == "pending"
    assert short.has_evidence(added, (("message", str(first)),))
    assert short.has_evidence(fee, (("message", str(second)),))
    facts, replies = llm.calls[0]["messages"][0]["content"].split("【Agent 回复", 1)
    assert "增加了18个名额" in facts and "场地费还没定" in facts
    assert "我不确定" not in facts and "agent] 我不确定" in replies


def test_group_review_keeps_speaker_checkpoint_and_group_ownership(tmp_path):
    reviewer, db, short, llm = _reviewer(tmp_path, """{
        "actions": [{"operation": "ADD", "content": "这次发货按双方签字单结算",
                     "self": true, "scope_type": "world", "evidence_turn_ids": ["g-0"]}]
    }""")
    db._get_conn().execute(
        "CREATE TABLE conversation_sessions (session_id TEXT, scope_type TEXT, scope_id TEXT)"
    )
    db._get_conn().execute("INSERT INTO conversation_sessions VALUES ('g', 'conversation', 'room')")
    for n in range(3):
        _log_turn(db, person_id="alice", session_id="g", turn_id=f"g-{n}",
                  user="按签字单结算", assistant="收到")
    reviewer.review_next(person_id="alice", session_id="g")
    assert reviewer.longterm.recall.call_args.kwargs["user_id"] == "conversation:room"
    assert not short.recall("结算", person_id="alice")
    assert len(short.recall("结算", person_id="conversation:room")) == 1
    assert not short.recall("结算", person_id="conversation:other")
    reviewer.review_next(person_id="alice", session_id="g")
    assert len(llm.calls) == 1


def test_three_turn_review_is_scoped_and_links_exact_evidence(tmp_path):
    response = """{
      "actions": [{
        "operation": "ADD",
        "kind": "preference_signal",
        "content": "博士喜欢大连，并在2013年左右去过星海广场",
        "scope_type": "person",
        "confidence": 0.85,
        "importance": 0.6,
        "evidence_turn_ids": ["a-1", "a-3"]
      }]
    }"""
    reviewer, db, short_term, _llm = _reviewer(tmp_path, response)
    a1 = _log_turn(
        db, person_id="person-a", session_id="session-a", turn_id="a-1",
        user="我喜欢大连", assistant="大连很漂亮",
    )
    _log_turn(
        db, person_id="person-b", session_id="session-b", turn_id="b-1",
        user="我喜欢成都", assistant="成都也很好",
    )
    _log_turn(
        db, person_id="person-a", session_id="session-a", turn_id="a-2",
        user="大概2013年去的", assistant="记下这个时间",
    )
    a3 = _log_turn(
        db, person_id="person-a", session_id="session-a", turn_id="a-3",
        user="去过星海广场", assistant="这段经历接上了",
    )

    result = reviewer.review_next(
        person_id="person-a",
        session_id="session-a",
        user_name="博士",
    )

    assert result.processed is True
    assert result.turn_count == 3
    assert result.added == 1
    memory = short_term.list_active()[0]
    assert memory["scope_type"] == "person"
    assert memory["scope_id"] == "person-a"
    assert memory["person_id"] == "person-a"
    assert memory["session_id"] == "session-a"
    assert memory["formation_source"] == "turn_batch_review"
    links = short_term._get_conn().execute(
        "SELECT evidence_id FROM memory_evidence_links WHERE memory_id = ? ORDER BY evidence_id",
        (memory["id"],),
    ).fetchall()
    assert {row[0] for row in links} == {str(value) for value in (*a1, *a3)}
    checkpoint_a = db.get_memory_review_checkpoint("person-a", "session-a")
    checkpoint_b = db.get_memory_review_checkpoint("person-b", "session-b")
    assert checkpoint_a["last_message_id"] == a3[1]
    assert checkpoint_a["reviewed_turn_count"] == 3
    assert checkpoint_b["last_message_id"] == 0


def test_review_uses_source_message_time_as_evidence_range(tmp_path):
    response = """{
      "actions": [{
        "operation": "ADD",
        "kind": "event",
        "content": "博士明确要求空闲时自主完成工作并交付",
        "scope_type": "person",
        "confidence": 0.9,
        "importance": 0.8,
        "evidence_turn_ids": ["turn-1", "turn-3"]
      }]
    }"""
    reviewer, db, short_term, llm = _reviewer(tmp_path, response)
    first = _log_turn(
        db, person_id="person-a", session_id="session-a", turn_id="turn-1",
        user="闲了就自己做", assistant="明白",
    )
    _log_turn(
        db, person_id="person-a", session_id="session-a", turn_id="turn-2",
        user="不是等我催", assistant="知道了",
    )
    last = _log_turn(
        db, person_id="person-a", session_id="session-a", turn_id="turn-3",
        user="做完自己交付", assistant="记住了",
    )
    source_times = {
        first[0]: datetime(2026, 8, 17, 16, 12, 40).timestamp(),
        first[1]: datetime(2026, 8, 17, 16, 12, 45).timestamp(),
        last[0]: datetime(2026, 8, 17, 16, 14, 20).timestamp(),
        last[1]: datetime(2026, 8, 17, 16, 14, 25).timestamp(),
    }
    for message_id, created_at in source_times.items():
        db._get_conn().execute(
            "UPDATE messages SET created_at = ? WHERE id = ?",
            (created_at, message_id),
        )
    db._get_conn().commit()

    reviewer.review_next(person_id="person-a", session_id="session-a", user_name="博士")

    memory = short_term.list_active()[0]
    assert memory["event_time"] is None and memory["event_time_end"] is None
    assert memory["evidence_time"] == datetime(2026, 8, 17, 16, 12, 40).timestamp()
    assert memory["evidence_time_end"] == datetime(2026, 8, 17, 16, 14, 25).timestamp()
    prompt = llm.calls[0]["messages"][0]["content"]
    assert "2026-08-17 16:12:40" in prompt
    assert "2026-08-17 16:14:25" in prompt


def test_review_waits_for_three_complete_turns(tmp_path):
    reviewer, db, _short_term, llm = _reviewer(
        tmp_path,
        '{"actions":[{"operation":"NOOP"}]}',
    )
    for index in range(2):
        _log_turn(
            db,
            person_id="person-a",
            session_id="session-a",
            turn_id=f"turn-{index}",
            user=f"user {index}",
            assistant=f"assistant {index}",
        )

    result = reviewer.review_next(person_id="person-a", session_id="session-a")

    assert result.processed is False
    assert llm.calls == []
    assert db.get_memory_review_checkpoint("person-a", "session-a")["last_message_id"] == 0


def test_review_encodes_query_once_and_reuses_it_across_scopes(tmp_path):
    reviewer, db, short_term, _llm = _reviewer(
        tmp_path,
        '{"actions":[{"operation":"NOOP"}]}',
    )
    for scope_type, scope_id, content in (
        ("person", "person-a", "博士喜欢成都"),
        ("agent", "global", "小美喜欢下雨天"),
    ):
        short_term.remember(
            ShortTermMemoryCandidate(
                content=content,
                scope_type=scope_type,
                scope_id=scope_id,
                person_id="person-a" if scope_type == "person" else "",
            ),
            embedder=reviewer._embedding_batch,
        )
    reviewer.longterm._embed_batch.reset_mock()
    for index in range(3):
        _log_turn(
            db,
            person_id="person-a",
            session_id="session-a",
            turn_id=f"turn-{index}",
            user=f"成都补充 {index}",
            assistant=f"收到 {index}",
        )

    reviewer.review_next(person_id="person-a", session_id="session-a")

    review_calls = [
        call for call in reviewer.longterm._embed_batch.call_args_list
        if call.kwargs.get("source") == "memory.short_term.review"
    ]
    assert len(review_calls) == 1
    assert len(review_calls[0].args[0]) == 1


def test_merge_updates_existing_memory_instead_of_inserting_duplicate(tmp_path):
    db_path = tmp_path / "brain.db"
    db = ConversationDB(db_path)
    short_term = ShortTermMemoryStore(str(db_path))
    original = short_term.remember(
        ShortTermMemoryCandidate(
            content="博士最近想去成都",
            kind="preference_signal",
            scope_type="person",
            scope_id="person-a",
            person_id="person-a",
            session_id="session-a",
        )
    )
    formation = MemoryFormationService(
        short_term=short_term,
        long_term=MagicMock(),
        conversation_db=db,
    )

    results = formation.form_actions(
        [{
            "operation": "MERGE",
            "target_memory_id": original,
            "kind": "preference_signal",
            "content": "博士最近想去成都，因为喜欢这个城市的节奏和多雨天气",
            "scope_type": "person",
            "evidence_turn_ids": ["turn-3"],
        }],
        source="turn_batch_review",
        user_id="person-a",
        session_id="session-a",
        evidence_by_turn={"turn-3": (("message", "33"),)},
        allowed_target_ids={original},
        embedder=lambda _texts: [[1.0, 0.0], [1.0, 0.0]],
    )

    assert [result.memory_id for result in results] == [original]
    active = short_term.list_active()
    assert len(active) == 1
    assert active[0]["content"].endswith("喜欢这个城市的节奏和多雨天气")
    assert active[0]["reinforcement_count"] == 2
    evidence = short_term._get_conn().execute(
        "SELECT evidence_id FROM memory_evidence_links WHERE memory_id = ?",
        (original,),
    ).fetchall()
    assert [row[0] for row in evidence] == ["33"]


def test_high_similarity_does_not_merge_separate_projects(tmp_path):
    response = """{
      "actions": [{
        "operation": "ADD",
        "nature": "belief", "basis": "stated", "subject": "客户甲项目B",
        "aspect": "结算状态", "content": "客户甲项目B的货款已经结清",
        "evidence": ["person"],
        "scope_type": "person",
        "evidence_turn_ids": ["turn-1", "turn-2", "turn-3"]
      }]
    }"""
    reviewer, db, short_term, _llm = _reviewer(tmp_path, response)
    original = short_term.remember(
        ShortTermMemoryCandidate(
            content="客户甲项目A的货款已经结清",
            scope_type="person",
            scope_id="person-a",
            person_id="person-a",
            session_id="session-a",
        )
    )
    # Keep this test focused on the review policy rather than vector values.
    reviewer._short_term_candidates = lambda *_args, **_kwargs: [{
        **short_term.get_active(original),
        "similarity": 0.95,
    }]
    for index in range(1, 4):
        _log_turn(
            db,
            person_id="person-a",
            session_id="session-a",
            turn_id=f"turn-{index}",
            user=f"客户甲项目B结算单补充 {index}",
            assistant=f"收到 {index}",
        )

    result = reviewer.review_next(person_id="person-a", session_id="session-a")

    assert result.added == 1
    assert result.merged == 0
    assert len(short_term.list_active()) == 2
    assert short_term.get_active(original)["content"] == "客户甲项目A的货款已经结清"
    assert short_term.get_active(result.memory_ids[0])["subject"] == "客户甲项目B"


def test_invalid_json_does_not_advance_checkpoint(tmp_path):
    reviewer, db, _short_term, _llm = _reviewer(tmp_path, "not json")
    for index in range(3):
        _log_turn(
            db,
            person_id="person-a",
            session_id="session-a",
            turn_id=f"turn-{index}",
            user=f"user {index}",
            assistant=f"assistant {index}",
        )

    with pytest.raises(MemoryReviewProtocolError):
        reviewer.review_next(person_id="person-a", session_id="session-a")

    assert db.get_memory_review_checkpoint("person-a", "session-a")["last_message_id"] == 0


def test_memory_review_counts_are_visible_to_cli_and_activity():
    display = InternalDisplay()
    display.record_memory_review({
        "turn_count": 3,
        "added": 1,
        "updated": 1,
        "merged": 2,
        "reinforced": 1,
        "deleted": 0,
        "noop": 0,
        "rejected": 0,
        "count": 5,
    })

    payload = display.to_dict()
    lines = display.render_lines()
    report = InternalProcessingReport.from_display(payload)

    assert "三轮记忆复盘" in lines[0]
    assert payload["data"]["memory_review"]["merged"] == 2
    assert {item.key for item in report.items} == {
        "memory_review_added",
        "memory_review_updated",
        "memory_review_merged",
        "memory_review_reinforced",
    }
