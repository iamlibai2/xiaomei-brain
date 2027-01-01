"""Regression tests for private business facts, shared knowledge and old indexes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from xiaomei_brain.base.sqlite_store import SQLiteStore
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.extractor import MemoryExtractor
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.longterm import LongTermMemory
from xiaomei_brain.memory.scope import AGENT, WORLD, MemoryScope
from xiaomei_brain.memory.short_term import ShortTermMemoryStore
from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
from xiaomei_brain.tools.execution_context import bind_tool_execution


@pytest.mark.parametrize("caller", ["alice", "conversation:room-1"])
def test_memory_window_propagates_the_caller(monkeypatch, caller):
    from xiaomei_brain.consciousness import memory_window

    si = MagicMock()
    si.mind._purpose.get_current.return_value.description = "另一项目"
    long = MagicMock()
    long.get_important.return_value = []
    long.get_relation_chain.return_value = []
    long.search_by_tags.return_value = []
    monkeypatch.setattr(memory_window, "select_attention", lambda **kw: ("", None))
    monkeypatch.setattr(memory_window, "_semantic_memory_channels",
                        lambda *a, **kw: {"user": [{"id": 31, "content": "结算"}],
                                         "query_vector": [1.0, 0.0]})
    memory_window.refresh_memory_window(si, longterm=long, user_input="结算", user_id=caller)
    long.get_relation_chain.assert_called_once_with(31, depth=2, user_id=caller)
    si._experience_memory.recall.assert_called_once_with(
        "结算", top_k=5, user_id=caller, query_vector=[1.0, 0.0], min_similarity=0.5)
    long.search_by_tags.assert_called_once_with(["pattern"], user_id=caller)


@pytest.fixture
def stores(tmp_path):
    path = tmp_path / "brain.db"
    db = ConversationDB(path)
    short = ShortTermMemoryStore(str(path))
    long = object.__new__(LongTermMemory)
    SQLiteStore.__init__(long, path)
    long._init_tables()
    long._add_to_lance = lambda *args: None
    long._embed_batch = lambda texts, **kwargs: [[1.0, 0.0] for _ in texts]
    service = MemoryFormationService(short_term=short, long_term=long, conversation_db=db)
    yield db, short, long, service
    db.close()
    short.close()
    long.close()


def _links(db, result, layer="short_term"):
    return {tuple(row) for row in db._get_conn().execute(
        "SELECT evidence_type, evidence_id FROM memory_evidence_links "
        "WHERE memory_layer=? AND memory_id=?", (layer, result),
    )}


def test_long_turn_keeps_the_person_separate_from_the_reply_and_outputs(stores):
    db, short, long, service = stores
    meta = {"turn_id": "turn"}
    original = db.log("s", "user", "折弯单独结算", "alice", metadata=meta)
    for n in range(22):
        db.log("s", "assistant", "检查中" if n else "", "alice",
               metadata={**meta, "tool_calls": [{"id": str(n)}]})
        tool = db.log("s", "tool", "结果", "alice", tool_call_id=str(n), metadata=meta)
    db.log("s", "user", "别人的原话", "bob", metadata=meta)
    db.log("other", "user", "另一会话", "alice", metadata=meta)
    db.log("s", "assistant", " ", "alice", metadata=meta)
    report = {"id": "report", "turn_id": "turn", "name": "report.xlsx"}
    db.save_artifact("s", report, user_id="alice")
    answer = db.log("s", "assistant", "已生成草稿", "alice", metadata=meta)
    fact, reply, output, file = service.form_actions([
        {"content": "这次折弯单独结算", "importance": 0.9, "evidence": ["person"]},
        {"content": "我说明了本次单据的进度", "self": True, "evidence": ["agent"]},
        {"content": "工具返回了核对结果", "evidence": ["tool_result:21"]},
        {"content": "结算草稿已生成", "evidence": ["artifact"]},
    ], source="immediate", session_id="s", turn_id="turn", user_id="alice")
    assert {m["nature"] for m in short.list_active()} == {"event"}
    assert _links(db, fact.memory_id) == {("message", str(original))}
    assert _links(db, reply.memory_id) == {("message", str(answer))}
    assert reply.scope_id == "alice"
    assert _links(db, output.memory_id) == {("tool_result", str(tool))}
    ((kind, ref),) = _links(db, file.memory_id)
    assert kind == "artifact"
    assert db.get_artifact_evidence_time(ref, "s") == report["updated_at"]
    db.save_artifact("s", {**report, "turn_id": "revision"}, user_id="alice")
    assert db.get_artifact_evidence_time(ref, "s") is None

    service.consolidate_for_dream()
    promoted = long._get_conn().execute("SELECT * FROM memories WHERE scope_id='alice'").fetchone()
    assert _links(db, promoted["id"], "long_term") == {("short_term_memory", str(fact.memory_id))}
    assert promoted["event_time"] is None and promoted["event_time_end"] is None
    assert promoted["evidence_time"] == promoted["evidence_time_end"] == db.get_message_created_at(original)


def test_missing_ambiguous_or_forged_evidence_never_guesses(stores):
    db, _, _, service = stores
    for name in ["first", "second"]:
        db.log("s", "tool", "完成", "alice", tool_call_id=name, metadata={"turn_id": "t"})
        db.save_artifact("s", {"id": name, "turn_id": "t", "name": name}, user_id="alice")
    original = db.log("s", "user", "刚才的表格", "alice", metadata={"turn_id": "t"})
    for n, selector in enumerate(["tool_result", "artifact", "artifact:other", "message:1",
                                   "agent", 1, None]):
        result, = service.form_actions(
            [{"content": f"没有可靠依据的记忆{n}", "evidence": [selector]}],
            source="dialogue", session_id="s", turn_id="t", user_id="alice",
        )
        assert not _links(db, result.memory_id)
    for turn in ("", "missing", "t"):
        result, = service.form_actions([{"content": f"旧协议仅关联当前对话{turn}"}],
                                      source="dialogue", session_id="s", turn_id=turn, user_id="alice")
        assert _links(db, result.memory_id) == ({("message", str(original))} if turn == "t" else set())


def test_project_experience_and_counts_are_owner_scoped(stores):
    from xiaomei_brain.memory.experience import Experience, ExperienceMemory

    _, _, long, _ = stores
    experiences = ExperienceMemory(long)
    for owner in ("alice", "bob", "global", WORLD.key):
        experiences.store_experience(Experience(context=owner, project_id="42"), user_id=owner)
    assert experiences.get_statistics("42", user_id="alice")["total"] == 2
    rows = experiences.get_by_project("42", user_id="alice")
    assert {row.context for row in rows} == {"alice", WORLD.key}


def test_upgrade_preserves_legacy_person_and_does_not_publish_global(tmp_path):
    path = tmp_path / "v5.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, user_id TEXT, status TEXT)")
        conn.executemany(
            "INSERT INTO memories(user_id,status) VALUES (?, 'active')",
            [("alice",), ("global",), ("conversation:g",)],
        )
        conn.commit()
    long = object.__new__(LongTermMemory)
    SQLiteStore.__init__(long, path)
    try:
        long._migrate_v6(long._get_conn())
        rows = long._get_conn().execute("SELECT scope_type, scope_id FROM memories ORDER BY id")
        assert [tuple(r) for r in rows] == [
            ("person", "alice"), ("agent", "global"), ("person", "conversation:g"),
        ]
    finally:
        long.close()


def _session(db, kind, owner):
    conn = db._get_conn()
    conn.execute("CREATE TABLE conversation_sessions (session_id TEXT, scope_type TEXT, scope_id TEXT)")
    conn.execute("INSERT INTO conversation_sessions VALUES ('s', ?, ?)", (kind, owner))
    conn.commit()


def test_immediate_person_evidence_does_not_change_group_ownership(stores):
    db, short, long, service = stores
    _session(db, "conversation", "room")
    meta = {"turn_id": "g"}
    first = db.log("s", "user", "按签收结算", "alice", metadata=meta)
    db.log("s", "assistant", "收到", "alice", metadata=meta)
    db.log("private", "user", "私聊内容", "alice", metadata=meta)
    extractor = MemoryExtractor(longterm_memory=long, conversation_db=db, formation_service=service)
    action = {"nature": "event", "content": "对方说按实际签收数量结算", "evidence": ["person"],
              "quote": "按签收结算", "self": True}
    mid, = extractor.execute_block(json.dumps({"actions": [action]}), user_id="alice",
                                   session_id="s", turn_id="g")
    assert short.get_active(mid)["scope_id"] == "conversation:room"
    assert _links(db, mid) == {("message", str(first))}
    assert not db.get_turn_evidence("s", "g", "alice")
    assert not db.get_turn_evidence("s", "g", "conversation:elsewhere")
    second = db.log("s", "user", "确认按签收结算", "bob", metadata={"turn_id": "g2"})
    action.update(type="REINFORCE", target_memory_id=mid)
    second_event = dict(nature="event", content="另一人确认按签收结算。",
                        quote="确认按签收结算", evidence=["person"])
    mid2, = extractor.execute_block(json.dumps({"actions": [action, second_event]}), user_id="bob",
                                    session_id="s", turn_id="g2")
    assert short.get_active(mid2)["scope_id"] == "conversation:room"
    assert _links(db, mid) == {("message", str(first))}
    assert _links(db, mid2) == {("message", str(second))}
    assert not short.recall("结算", person_id="alice")


@pytest.mark.parametrize("scope", ["agent", "world", "workspace", "person"])
@pytest.mark.parametrize("retention", ["short_term", "long_term"])
def test_model_cannot_expand_ownership(stores, scope, retention):
    db, short, long, service = stores
    _session(db, "person", "alice")
    action = {
        "content": "我替客户核对了这车墙板的结算差额", "self": True,
        "retention": retention, "scope_type": scope, "scope_id": "bob",
    }
    [result] = service.form_actions([action], source="merged", user_id="alice", session_id="s")
    assert (result.scope_type, result.scope_id) == ("person", "alice")
    assert not service.form_actions([action], source="merged", user_id="bob", session_id="s")
    assert not service.form_actions([action], source="merged", user_id="")
    for caller in ("alice", "bob", "global", "conversation:group"):
        assert bool(short.recall("墙板", person_id=caller)) == (
            caller == "alice" and retention == "short_term"
        )
        assert bool(long.get_recent(user_id=caller)) == (
            caller == "alice" and retention == "long_term"
        )


def test_fallback_extraction_cannot_change_public_knowledge(stores):
    db, _, long, _ = stores
    long.store("项目结算按实际发货量核算", scope=WORLD)
    long.recall = lambda query, user_id, top_k: long.get_recent(user_id=user_id)
    extractor = MemoryExtractor(longterm_memory=long, conversation_db=db)
    extractor.execute_block(json.dumps({"actions": [{
        "type": "UPDATE", "content": "我为这个项目扣除了私下垫付的费用", "self": True,
    }]}), user_id="alice")
    assert len(long.get_recent(user_id="alice")) == 2
    assert [row["content"] for row in long.get_recent(user_id="bob")] == ["项目结算按实际发货量核算"]


def test_dream_preserves_all_owners_and_does_not_mix_private_material(stores):
    _, short, long, service = stores
    owners = [
        MemoryScope("person", "alice"), MemoryScope("person", "bob"),
        MemoryScope("person", "conversation:group"), MemoryScope("workspace", "ws-a"),
        AGENT, WORLD,
    ]
    for owner in owners:
        service.form_actions([{"content": "本周我已完成交付", "importance": 0.9}],
                             user_id=owner.key, source="merged")
    assert len(short.list_active()) == len(owners)
    result = service.consolidate_for_dream()
    assert result["created"] == len(owners)
    assert len(result["material"]) == 2
    for owner in owners:
        rows = long.get_recent(user_id=owner.key)
        assert {(r["scope_type"], r["scope_id"]) for r in rows} == {owner, WORLD}
    assert len(long.list_person_memories("alice")) == 1
    assert service.consolidate_for_dream()["created"] == 0
    assert all(r["scope_type"] == "world" for r in long.get_recent(user_id="workspace:ws-b"))


@pytest.mark.parametrize("operation", ["UPDATE", "MERGE", "REINFORCE", "DELETE"])
def test_person_cannot_mutate_another_owner(stores, operation):
    _, short, _, service = stores
    action = {"content": "我已完成一车材料的对账"}
    [first] = service.form_actions([action], user_id="alice", source="merged")
    attempt = {**action, "type": operation, "target_memory_id": first.memory_id}
    assert service.form_actions([attempt], user_id="bob", source="merged") == []
    assert short.get_active(first.memory_id)["reinforcement_count"] == 1


def test_relation_chain_checks_seed_and_cannot_cross_hidden_bridge(stores):
    _, _, long, _ = stores
    seed = long.store("公共知识", scope=WORLD)
    private = long.store("甲的付款", user_id="alice")
    other = long.store("乙的合同", user_id="bob")
    end = long.store("绕路可达的共享知识", scope=WORLD)
    long.add_relation(seed, private, "causal")
    long.add_relation(seed, other, "causal", context="乙的私密细节")
    long.add_relation(other, end, "causal")
    long.record_co_occurrence([seed, private, other])
    for lookup in (long.get_related, long.get_related_with_weight, long.get_relation_chain):
        assert [r["memory_id"] for r in lookup(seed, user_id="alice")] == [private]
        assert lookup(other, user_id="alice") == []
        assert lookup(seed) == []
    assert [r["other_id"] for r in long.get_co_occurrence(seed, user_id="alice")] == [private]


def test_lance_hits_are_only_candidates_and_sql_owns_visibility(stores, tmp_path):
    _, _, long, _ = stores
    import lancedb

    vectors = lancedb.connect(str(tmp_path / "vectors"))
    records = []
    for user in ("alice", "bob", "global", WORLD.key, "workspace:one", "conversation:one"):
        mid = long.store("墙板结算", tags=["结算"], user_id=user, mem_type="common")
        # Simulate a stale vector index attributing every row to Alice.
        records.append({"id": mid, "vector": [1.0, 0.0], "user_id": "alice"})
    table = vectors.create_table("memories", data=records)
    long._get_lance_table = lambda: table
    for rows in (
        long._vector_recall("墙板", "alice", 10, query_vector=[1.0, 0.0]),
        long._keyword_recall("墙板", "alice", 10),
        long.get_important(user_id="alice"),
        long.search_by_tags(["结算"], user_id="alice"),
        long.search_by_tags(["结算"], user_id="alice", match_all=True),
    ):
        assert {r["user_id"] for r in rows} == {"alice", WORLD.key}


def test_experience_search_ranks_within_its_source(stores, tmp_path):
    """A relevant method can be below every result of the general-memory search."""
    import lancedb
    from xiaomei_brain.memory.experience import Experience, ExperienceMemory

    _, _, long, _ = stores
    records = []
    for i in range(50):
        mid = long.store(f"设备交接 {i}", user_id="alice", mem_type="common")
        records.append({"id": mid, "user_id": "alice", "vector": [1.0, 0.0]})
    methods = ExperienceMemory(long)
    for owner in ("bob", "conversation:room", "alice"):
        mid = methods.store_experience(
            Experience(origin="correction", conditions="交接设备", lesson="核对铭牌"), user_id=owner)
        # Stale metadata must not grant a caller access to another owner.
        records.append({"id": mid, "user_id": "alice", "vector": [0.8, 0.6]})
    table = lancedb.connect(str(tmp_path / "methods")).create_table("memories", data=records)
    long._get_lance_table = lambda: table
    long._embed = MagicMock(side_effect=AssertionError("must reuse query vector"))
    found = methods.recall("交接设备前要做什么", user_id="alice", top_k=5,
                           query_vector=[1.0, 0.0], min_similarity=0.5)
    assert [exp.memory_id for exp in found] == [mid]
    assert not methods.recall("不相关", user_id="alice", query_vector=[-1.0, 0.0], min_similarity=0.5)
    long._embed.assert_not_called()


def test_experience_reaches_daily_and_task_without_goal(stores, monkeypatch):
    from xiaomei_brain.consciousness import memory_window
    from xiaomei_brain.consciousness.self_image_proxy import SelfImage
    from xiaomei_brain.consciousness.workspace.inject_consciousness_v3 import inject_consciousness
    from xiaomei_brain.memory.experience import Experience, ExperienceMemory
    from xiaomei_brain.memory.observability import build_memory_references

    _, _, long, _ = stores
    si = SelfImage()
    si._experience_memory = ExperienceMemory(long)
    # Literal fallback uses the real memory store with no vector service.
    long._get_lance_table = MagicMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(memory_window, "select_attention", lambda **kw: ("", None))
    monkeypatch.setattr(memory_window, "_semantic_memory_channels",
                        lambda *a, **kw: {"query_vector": [1.0, 0.0]})
    mid = si._experience_memory.store_experience(Experience(
        origin="reflection", context="旧客户项目", conditions="同日分批交货",
        lesson="按凭证逐批核对", outcome="过往金额1234"), user_id="alice")
    memory_window.refresh_memory_window(si, longterm=long, user_input="分批交货", user_id="alice")
    for mode in ("daily", "task"):
        shown = []
        prompt = inject_consciousness(si, mode=mode, memory_rows=shown)
        assert "<经验记忆>" in prompt and "</经验记忆>" in prompt
        assert prompt.count("按凭证逐批核对") == 1
        assert f"[m1:{mid}]" in prompt and "同日分批交货" in prompt and "待验证" in prompt
        assert "过往金额1234" not in prompt and "旧客户项目" not in prompt
        ref, = build_memory_references(shown)
        assert ref["id"] == f"m1:{mid}" and ref["summary"] in prompt
    si._context_config = SimpleNamespace(prompt_sections={"experience": False})
    shown = []
    assert "按凭证逐批核对" not in inject_consciousness(si, memory_rows=shown)
    assert shown == []
    si._context_config = None
    memory_window.refresh_memory_window(si, longterm=long, user_input="天气", user_id="alice")
    assert "<经验记忆>" not in inject_consciousness(si)


def test_experience_budget_keeps_whole_conditions_and_visible_references():
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_experience
    from xiaomei_brain.memory.experience import Experience

    first = Experience(memory_id=1, origin="taught", conditions="不同版本", lesson="先比对版本")
    methods = [Experience(memory_id=5, conditions="过长" * 300, lesson="不应单独显示"),
               first, first, *[Experience(memory_id=i, origin="correction", conditions="多人接手",
                                          lesson=f"核对方式{i}") for i in (2, 3, 4)]]
    si = SimpleNamespace(memory=SimpleNamespace(experience=methods))
    shown = []
    text = "\n".join(_render_experience(si, shown=shown, budget=480))
    assert estimate_tokens(text) <= 480 and "不应单独显示" not in text
    assert text.count("先比对版本") == 1 and "尚未实践" in text and "不同版本" in text
    assert [m["id"] for m in shown] == [1, 2, 3]
    assert _render_experience(si, budget=10) == []


def test_experience_default_budget_fits_three_detailed_methods():
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_experience
    from xiaomei_brain.memory.experience import Experience

    methods = [Experience(memory_id=i, origin="reflection", conditions="适用条件" * 16,
                          lesson=f"方法{i}：" + "完整做法" * 30) for i in range(1, 6)]
    si = SimpleNamespace(memory=SimpleNamespace(experience=methods))
    shown = []
    text = "\n".join(_render_experience(si, shown=shown))
    assert 480 < estimate_tokens(text) <= 1200
    assert [row["id"] for row in shown] == [1, 2, 3]
    assert all(method.method_hint() in text for method in methods[:3])


def test_search_tool_uses_bound_group_not_speakers_private_history(stores):
    db, _, long, _ = stores
    _session(db, "conversation", "room-1")
    seed = long.store("共享规则", scope=WORLD)
    private = long.store("私人合同", user_id="alice")
    group = long.store("本群结算", user_id="conversation:room-1")
    long.add_relation(seed, private, "causal")
    long.add_relation(seed, group, "causal")
    calls = []

    def recall(query, *, user_id, top_k, include_calculated=False):
        assert include_calculated
        calls.append(user_id)
        return [{"id": seed, "content": "共享规则"}]

    long.recall = recall
    tool = create_memory_search_tools(SimpleNamespace(longterm_memory=long))[0]
    with bind_tool_execution(
        tool_call_id="1", tool_name="memory_search", arguments={"query": "结算"},
        artifact_callback=None, person_id="alice", session_id="s",
    ):
        output = tool.execute(query="结算")
    assert calls == ["conversation:room-1"]
    assert "本群结算" in output and "私人合同" not in output


def test_untrusted_old_world_cannot_leak_or_be_promoted(stores):
    _, short, long, service = stores
    [result] = service.form_actions(
        [{"content": "该客户预付了十万", "importance": 0.9}], user_id="alice", source="merged",
    )
    short._get_conn().execute(
        "UPDATE memories0 SET scope_verified=0, scope_type='world', scope_id='world' WHERE id=?",
        (result.memory_id,),
    )
    short._get_conn().commit()
    assert short.recall("客户", person_id="bob") == []
    assert service.consolidate_for_dream()["created"] == 0
    assert long.get_recent(user_id="bob") == []


def test_offline_evidence_repair_needs_explicit_source_and_only_changes_copy(stores, tmp_path):
    from scripts.repair_memory_evidence import repair

    db, _, _, service = stores
    _session(db, "person", "alice")
    first = db.log("s", "user", "以签收数量为准", "alice", metadata={"turn_id": "t"})
    bad = db.log("s", "assistant", "", "alice",
                 metadata={"turn_id": "t", "tool_calls": [{"id": "a"}]})
    fact, = service.form_actions([{"content": "本项目按签收数量结算", "importance": 0.9,
                                  "nature": "event", "evidence": ["person"]}],
                                 user_id="alice", source="immediate", session_id="s", turn_id="t")
    service.consolidate_for_dream()
    conn = db._get_conn()
    conn.execute("UPDATE memory_evidence_links SET evidence_id=? WHERE memory_layer='short_term'",
                 (str(bad),))
    conn.execute("UPDATE memories0 SET event_time=1, event_time_end=1")
    conn.execute("UPDATE memories SET event_time=1, event_time_end=1")
    conn.commit()
    original = tmp_path / "brain.db"
    target = tmp_path / "fixed.db"
    mid = fact.memory_id
    assert repair(original, {})[mid]["candidates"] == {"person": 1}
    with pytest.raises(ValueError):
        repair(original, {mid: "agent"}, target)
    with pytest.raises(FileExistsError):
        repair(original, {mid: "person"}, original)
    assert not target.exists()
    report = repair(original, {mid: "person"}, target)
    assert report[mid]["selected"] == ("message", str(first))
    assert repair(target, {}) == {}
    assert _links(db, mid) == {("message", str(bad))}
    assert conn.execute("SELECT event_time FROM memories").fetchone()[0] == 1
    with closing(sqlite3.connect(target)) as copy:
        stamp = db.get_message_created_at(first)
        for table in ("memories0", "memories"):
            row = copy.execute(f"SELECT event_time, event_time_end, scope_id FROM {table}").fetchone()
            assert row == (stamp, stamp, "alice")


def test_offline_repair_replays_promotion_and_preserves_source(stores, tmp_path):
    from scripts.migrate_memory_scopes import migrate

    db, short, long, service = stores
    _session(db, "person", "alice")
    db.log("s", "assistant", "结算", user_id="alice", metadata={"turn_id": "1"})
    service.form_actions(
        [{"content": "客户这次少付了七十三", "importance": 0.9}],
        user_id="alice", source="merged", session_id="s", turn_id="1",
    )
    assert service.consolidate_for_dream()["created"] == 1
    conn = db._get_conn()
    conn.execute("UPDATE memories0 SET scope_verified=0, scope_type='agent', scope_id='global', person_id=''")
    conn.execute("UPDATE memories SET user_id='global', scope_type='agent', scope_id='global'")
    conn.commit()
    original = tmp_path / "brain.db"
    expected = {"short_recovered": 1, "long_recovered": 1}
    assert migrate(original) == expected
    output = tmp_path / "new.db"
    assert migrate(original, output) == expected
    assert migrate(output) == {}
    with pytest.raises(FileExistsError):
        migrate(original, original)
    for table in ("memories", "memories0"):
        before = dict(conn.execute(f"SELECT * FROM {table}").fetchone())
        assert before["scope_type"] == "agent"
        with closing(sqlite3.connect(output)) as check:
            check.row_factory = sqlite3.Row
            after = dict(check.execute(f"SELECT * FROM {table}").fetchone())
        assert (after["scope_type"], after["scope_id"]) == ("person", "alice")
        for key in before.keys() - {"scope_id", "scope_type", "user_id", "person_id", "scope_verified"}:
            assert before[key] == after[key]
    # One unrelated source message must block both the record and its promotion.
    conn.execute("INSERT INTO conversation_sessions VALUES ('other', 'person', 'bob')")
    mid = db.log("other", "user", "其他", user_id="bob")
    conn.execute(
        """INSERT INTO memory_evidence_links
           (memory_layer, memory_id, evidence_type, evidence_id, created_at)
           VALUES ('short_term', 1, 'message', ?, 1)""", (str(mid),),
    )
    conn.commit()
    assert migrate(original) == {"short_unresolved": 1, "long_unresolved": 1}
