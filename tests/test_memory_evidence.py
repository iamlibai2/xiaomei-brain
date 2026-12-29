"""Exercise evidence through normal registration, selection and execution."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.base.sqlite_store import SQLiteStore
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.longterm import LongTermMemory
from xiaomei_brain.memory.short_term import ShortTermMemoryStore
from xiaomei_brain.people.store import PeopleStore
from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
from xiaomei_brain.tools.execution_context import bind_tool_execution
from xiaomei_brain.tools.registry import ToolRegistry


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "brain.db"
    people = PeopleStore(path)
    db = ConversationDB(path)
    short = ShortTermMemoryStore(str(path))
    long = object.__new__(LongTermMemory)
    SQLiteStore.__init__(long, path)
    long._init_tables()
    long._add_to_lance = lambda *_: None
    service = MemoryFormationService(short_term=short, long_term=long, conversation_db=db)
    registry = ToolRegistry()
    for tool in create_memory_search_tools(SimpleNamespace(longterm_memory=long)):
        registry.register(tool)
    for sid, owner in (("old", "alice"), ("new", "alice"), ("private", "bob")):
        people.ensure_session(sid, "person", owner)
    for sid in ("group", "other"):
        people.ensure_session(sid, "conversation", sid)
    try:
        yield db, people, service, registry
    finally:
        for store in (db, people, short, long):
            store.close()


def lookup(registry, *refs, person="alice", session="new"):
    with bind_tool_execution(tool_call_id="c", tool_name="memory_evidence", arguments={},
                             artifact_callback=None, person_id=person, session_id=session):
        output = registry.execute("memory_evidence", refs=list(refs))
    return {m["ref"]: m for m in json.loads(output)["memories"]}


def test_evidence_follows_multiple_revisions_across_promotion(case):
    db, _, service, registry = case
    service.long_term._embed_batch = Mock(return_value=[])
    for i, (text, relation) in enumerate([("约周一", ""), ("更正为周二", "corrects"),
                                          ("改期到周五", "supersedes")], 1):
        mid = db.log("old", "user", text, "alice")
        previous = service.short_term.get_active(i - 1) if i > 1 else None
        action = dict(id="v", nature="belief", basis="stated", aspect="日期", subject="复诊",
                      content=f"复诊{text}", evidence=["person"], evidence_turn_ids=["t"],
                      quote=text, importance=0.9)
        ref = f"m0:{i-1}"
        assert service.form_actions(
            [action], source="turn_batch_review", user_id="alice", session_id="old",
            review_messages=[db.get_user_message(mid, "old")],
            evidence_by_turn={"t": (("person", str(mid)),)},
            review_candidates={ref: previous} if previous else {},
            changes=[dict(old=ref, new="v", relation=relation)] if previous else [])
    assert service.consolidate_for_dream()["created"] == 1
    with bind_tool_execution(tool_call_id="c", tool_name="memory_evidence", arguments={},
                             artifact_callback=None, person_id="alice", session_id="new"):
        result = json.loads(registry.execute("memory_evidence", refs=["m0:1"]))
    versions = result["evolution"]["beliefs"]
    assert versions["m0:1"]["state"] == "corrected"
    assert versions["m0:2"]["replaces"] == {"m0:1": "corrects"}
    assert versions["m1:1"]["replaces"] == {"m0:2": "supersedes"}
    assert versions["m1:1"]["state"] == "current"
    assert {s["text"] for s in result["evolution"]["later_statements"]} == {"更正为周二", "改期到周五"}


def test_private_speaker_follows_original_message_not_the_subject(case):
    db, people, service, registry = case
    quote = "小林说他已经确认了，我刚跟场馆复核。"
    db.log("old", "user", quote, "alice", metadata={"turn_id": "t"})
    fact, = service.form_actions([{"content": "小林确认了场馆", "evidence": ["person"]}],
                                 source="dialogue", user_id="alice", session_id="old", turn_id="t")
    ref = f"m0:{fact.memory_id}"
    assert lookup(registry, ref)[ref]["sources"][0]["speaker"] == "当前发言人"
    people.create_person("小周", person_id="alice")
    source, = lookup(registry, ref)[ref]["sources"]
    assert source["source"] == "person" and source["speaker"] == "小周"
    assert source["text"] == quote
    assert not lookup(registry, ref, person="bob", session="private")[ref]["sources"]


def test_agent_can_check_a_quote_without_dynamic_prefetch(case):
    from xiaomei_brain.agent.core import Agent
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_short_term_memories
    from xiaomei_brain.llm.types import NormalizedResponse, ToolCall
    from xiaomei_brain.tools.dynamic import DynamicToolLoader

    db, _, service, registry = case
    quote = "折弯另结，差的73元抹零。"
    summary = "折弯单独核算"
    db.log("old", "user", quote, "alice", metadata={"turn_id": "t"})
    fact, = service.form_actions([{"content": summary, "evidence": ["person"]}],
                                 source="dialogue", user_id="alice", session_id="old", turn_id="t")
    ref = f"m0:{fact.memory_id}"
    memory = SimpleNamespace(short_term_memories=[{"id": fact.memory_id, "content": summary}])
    prompt = "\n".join(_render_short_term_memories(SimpleNamespace(memory=memory)))
    llm = Mock()
    agent = Agent(llm=llm, tools=registry, max_steps=3)
    agent.user_id = agent.memory_scope_id = "alice"
    agent.session_id = "new"
    agent._dynamic_loader = DynamicToolLoader(registry, top_k=0)
    requests = []

    def respond(messages, tools, cancel_check=None):
        requests.append((list(messages), tools))
        if len(requests) == 1:
            llm._last_stream_response = NormalizedResponse(
                content="", finish_reason="tool_calls",
                tool_calls=[ToolCall(id="lookup", name="memory_evidence",
                                     arguments=json.dumps({"refs": [ref]}))],
            )
        else:
            llm._last_stream_response = NormalizedResponse(content="ok", finish_reason="stop")
            yield "ok"

    llm.chat_stream.side_effect = respond
    list(agent.stream([{"role": "system", "content": prompt}, {"role": "user", "content": "当时的原话？"}]))
    (first, tools), (second, next_tools) = requests
    assert sorted(t["function"]["name"] for t in tools) == [
        "history_read", "history_search", "memory_evidence", "memory_search",
    ]
    assert next_tools == tools
    assert f"[{ref}]" in str(first) and summary in str(first) and quote not in str(first)
    result, = [m for m in second if m.get("tool_call_id") == "lookup"]
    assert quote in result["content"]


def test_render_and_search_reference_the_related_memory_not_its_seed():
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import (
        _render_experience, _render_longterm_memories, _render_relation_chains,
    )

    seed = {"id": 5, "type": "common", "content": "本车发货"}
    related = {"memory_id": 7, "hop": 1, "type": "knowledge", "content": "折弯另计"}
    memory = SimpleNamespace(recalled_memories=[seed], relation_chains=[related],
                             experience=[{"memory_id": 8, "content": "核对货单"}, {"content": "无编号"}])
    si = SimpleNamespace(memory=memory)
    assert _render_longterm_memories(si)[2].startswith("- [m1:5] ")
    assert _render_relation_chains(si)[2].startswith("- [m1:7] ")
    assert _render_experience(si)[1:3] == ["- [m1:8] 核对货单", "- 无编号"]

    store = Mock()
    store.recall.return_value = [seed]
    store.get_relation_chain.return_value = [related]
    search = create_memory_search_tools(SimpleNamespace(longterm_memory=store, memory_scope_id="alice"))[0]
    lines = search.execute(query="发货").splitlines()
    assert any(line.startswith("- [m1:5] ") and "本车发货" in line for line in lines)
    assert any(line.startswith("- [m1:7] ") and "折弯另计" in line for line in lines)


def test_same_number_in_two_memory_layers_and_legacy_reference(case):
    db, _, service, registry = case
    for turn, text, retention in [
        ("first", "按实际数量结算。", "long_term"),
        ("second", "明天发第二批货。", "short_term"),
    ]:
        db.log("old", "user", text, "alice", metadata={"turn_id": turn})
        fact, = service.form_actions([
            {"content": text, "retention": retention, "evidence": ["person"]},
        ], source="dialogue", user_id="alice", session_id="old", turn_id=turn)
        assert fact.memory_id == 1
    out = lookup(registry, "m0:1", "1", "m1:1")
    assert list(out) == ["m0:1", "m1:1"]
    assert [s["text"] for s in out["m0:1"]["sources"]] == ["明天发第二批货。"]
    assert [s["text"] for s in out["m1:1"]["sources"]] == ["按实际数量结算。"]
    assert lookup(registry, "1") == lookup(registry, "m1:1")


def test_promoted_quote_is_not_the_tool_calculation(case):
    db, people, service, registry = case
    people.create_person("小周", person_id="alice")
    meta = {"turn_id": "t"}
    quote = "折弯另结，差的73元抹零。"
    db.log("old", "user", quote, "alice", metadata=meta)
    db.log("old", "user", "同一会话的其他事情", "alice", metadata={"turn_id": "other"})
    db.log("old", "tool", "36件 × 4米 = 144米", "alice", "calc", "c1", meta)
    db.log("old", "assistant", "已核实。", "alice", metadata=meta)
    fact, calc, answer = service.form_actions([
        {"content": "折弯144米单独结算，73元抹零", "importance": 0.9, "evidence": ["person"]},
        {"content": "计算出折弯件长度", "evidence": ["tool_result:c1"]},
        {"content": "我给出了回复", "retention": "long_term", "evidence": ["agent"]},
    ], source="dialogue", user_id="alice", session_id="old", turn_id="t")
    service.consolidate_for_dream()
    conn = db._get_conn()
    parent_id = conn.execute("SELECT consolidated_memory_id FROM memories0 WHERE id=?",
                             (fact.memory_id,)).fetchone()[0]
    parent = f"m1:{parent_id}"
    short = f"m0:{calc.memory_id}"
    refs = [parent, short, f"m1:{answer.memory_id}", f"m0:{fact.memory_id}"]
    out = lookup(registry, *refs, parent)
    assert list(out) == refs
    original, = out[parent]["sources"]
    assert original["source"] == "person" and original["text"] == quote
    assert original["speaker"] == "小周"
    assert "speaker" not in out[short]["sources"][0]
    assert "speaker" not in out[refs[2]]["sources"][0]
    assert out[short]["sources"][0]["tool"] == "calc"
    assert "144米" in out[short]["sources"][0]["text"]
    assert out[refs[2]]["sources"][0]["source"] == "agent"
    assert out[refs[3]]["sources"] == []
    for person, session in [("bob", "private"), ("bob", "new"), ("alice", "group"),
                            ("global", "old"), ("alice", "missing")]:
        hidden = lookup(registry, *refs, person=person, session=session)
        assert not any(item["sources"] for item in hidden.values())
    conn.execute("UPDATE memories0 SET scope_id='bob' WHERE id=?", (fact.memory_id,))
    conn.commit()
    assert not lookup(registry, parent)[parent]["sources"]


def test_group_not_speaker_and_revoked_sessions(case):
    db, people, service, registry = case
    people.create_person("小周", person_id="alice")
    db.log("group", "user", "同意分开发货", "alice", metadata={"turn_id": "t"})
    fact, = service.form_actions([
        {"content": "同意将两批材料分开发货", "evidence": ["person"]},
    ], source="dialogue", user_id="alice", session_id="group", turn_id="t")
    ref = f"m0:{fact.memory_id}"
    found = lookup(registry, ref, person="bob", session="group")
    assert found[ref]["sources"][0]["speaker"] == "群内其他发言人"
    assert lookup(registry, ref, session="group")[ref]["sources"][0]["speaker"] == "当前发言人"
    assert not lookup(registry, ref, session="other")[ref]["sources"]
    assert not lookup(registry, ref)[ref]["sources"]
    people.ensure_session("same-room", "conversation", "group")
    people.delete_session("group", "conversation", "group")
    assert not lookup(registry, ref, session="same-room")[ref]["sources"]


def test_repeated_promotions_keep_both_originals_without_replaying_turns(case):
    db, people, service, registry = case
    for sid, text in [("old", "折弯要单独算"), ("new", "折弯按之前说的分开结")]:
        db.log(sid, "user", text, "alice", metadata={"turn_id": sid})
        fact, = service.form_actions([
            {"content": "折弯件单独结算", "importance": 0.9, "evidence": ["person"]},
        ], source="dialogue", user_id="alice", session_id=sid, turn_id=sid)
        service.consolidate_for_dream()
    ref = "m1:" + str(db._get_conn().execute(
        "SELECT consolidated_memory_id FROM memories0 WHERE id=?", (fact.memory_id,),
    ).fetchone()[0])
    assert {s["text"] for s in lookup(registry, ref)[ref]["sources"]} == {
        "折弯要单独算", "折弯按之前说的分开结",
    }
    people.delete_session("old", "person", "alice")
    assert [s["text"] for s in lookup(registry, ref)[ref]["sources"]] == ["折弯按之前说的分开结"]


def test_artifact_is_a_revision_not_a_file_read(case):
    db, _, service, registry = case
    artifact = {"id": "sheet", "turn_id": "t", "name": "结算.xlsx",
                "source_relative_path": "private/path/结算.xlsx"}
    db.save_artifact("old", artifact, user_id="alice")
    fact, = service.form_actions([
        {"content": "制作了结算单", "evidence": ["artifact"]},
    ], source="dialogue", user_id="alice", session_id="old", turn_id="t")
    ref = f"m0:{fact.memory_id}"
    entry, = lookup(registry, ref)[ref]["sources"]
    assert entry["source"] == "artifact" and entry["name"] == "结算.xlsx"
    assert "private" not in str(entry) and "delivered" not in entry
    db.save_artifact("old", {**artifact, "name": "新版本.xlsx"}, user_id="alice")
    assert not lookup(registry, ref)[ref]["sources"]


def test_evidence_keeps_exact_archived_version(case, tmp_path):
    from xiaomei_brain.memory.sources import preserve

    db, _, service, registry = case
    item = {"id": "doc", "turn_id": "t", "name": "第一版.txt", "size": 3,
            "_original_digest": preserve(tmp_path, b"one")}
    db.save_artifact("old", item, user_id="alice")
    fact, = service.form_actions([
        {"content": "生成了第一版", "evidence": ["artifact"]},
    ], source="dialogue", user_id="alice", session_id="old", turn_id="t")
    ref = f"m0:{fact.memory_id}"
    before, = lookup(registry, ref)[ref]["sources"]
    assert before["ref"].startswith("source:")
    db.save_artifact("old", {**item, "name":"第二版.txt",
                              "_original_digest":preserve(tmp_path, b"two")}, user_id="alice")
    assert lookup(registry, ref)[ref]["sources"] == [before]


def test_internal_blocks_tool_secrets_and_long_content(case):
    db, _, service, registry = case
    meta = {"turn_id": "t"}
    db.log("old", "assistant", "<think>hidden</think>已核对<MEMORY>hidden</MEMORY>",
           "alice", metadata={**meta, "reasoning_content": "hidden"})
    db.log("old", "tool", json.dumps({"token_count": 9, "api_key": "hidden", "text": "a" * 2500}),
           "alice", "calc", "c", meta)
    db.log("old", "tool", json.dumps({"path": "hidden", "delivered": False}),
           "alice", "present_artifacts", "d", meta)
    fact, = service.form_actions([
        {"content": "记录核对与交付结果", "evidence": ["agent", "tool_result:c", "tool_result:d"]},
    ], source="dialogue", user_id="alice", session_id="old", turn_id="t")
    ref = f"m0:{fact.memory_id}"
    sources = lookup(registry, ref)[ref]["sources"]
    assert "hidden" not in str(sources)
    by_name = {s.get("tool", s["source"]): s for s in sources}
    assert by_name["agent"]["text"] == "已核对"
    assert by_name["calc"]["truncated"] and "[REDACTED]" in by_name["calc"]["text"]
    assert json.loads(by_name["present_artifacts"]["text"]) == {"delivered": False}


def test_bad_links_private_sources_and_retired_memories(case):
    db, people, service, registry = case
    db.log("old", "user", "有效来源", "alice", metadata={"turn_id": "t"})
    fact, = service.form_actions([{"content": "测试证据归属", "evidence": ["person"]}],
                                 source="dialogue", user_id="alice", session_id="old", turn_id="t")
    ref = f"m0:{fact.memory_id}"
    wrong_owner = db.log("private", "user", "越权", "bob")
    wrong_sender = db.log("old", "user", "越权", "bob")
    wrong_group = db.log("group", "user", "越权", "alice")
    intermediate = db.log("old", "assistant", "正在核查", "alice",
                          metadata={"tool_calls": [{"id": "c"}]})
    conn = db._get_conn()
    for kind, key in [("message", wrong_owner), ("message", wrong_sender), ("message", wrong_group),
                      ("message", intermediate), ("artifact", "invalid"), ("tool_result", wrong_owner)]:
        conn.execute("INSERT INTO memory_evidence_links VALUES (NULL,'short_term',?,?,?,1)",
                     (fact.memory_id, kind, str(key)))
    conn.commit()
    assert [r["text"] for r in lookup(registry, ref)[ref]["sources"]] == ["有效来源"]
    for clause in ["scope_type='world', scope_id='world', scope_verified=1",
                   "scope_type='person', scope_id='alice', valid_until=0",
                   "valid_until=NULL, status='discarded'"]:
        conn.execute(f"UPDATE memories0 SET {clause}")
        conn.commit()
        assert not lookup(registry, ref)[ref]["sources"]
    conn.execute("UPDATE memories0 SET status='active'")
    conn.commit()
    people.delete_session("new", "person", "alice")
    assert not lookup(registry, ref)[ref]["sources"]


def test_tool_schema_uses_only_memory_refs_and_trusted_context(case):
    *_, registry = case
    schema = registry.get("memory_evidence").parameters
    assert list(schema["properties"]) == ["refs"] and schema["additionalProperties"] is False
    assert schema["properties"]["refs"]["items"] == {"type": "string"}
    assert "error" in json.loads(registry.execute("memory_evidence", refs=["5"]))
    for kw in [{"person_id": "alice"}, {"session_id": "old"}, {"message_id": 1}]:
        assert registry.execute("memory_evidence", refs=["5"], **kw).startswith("Error:")
    with bind_tool_execution(tool_call_id="c", tool_name="memory_evidence", arguments={},
                             artifact_callback=None, person_id="alice", session_id="new"):
        for refs in [[], [1], ["1"] * 9, ["message:1"], ["m0:-1"], ["0"], ["9" * 19],
                     ["m1:0"], ["m1:01"], ["m1:9223372036854775808"], ["m2:1"], ["m1:m0:1"]]:
            assert "refs" in registry.get("memory_evidence").execute(refs=refs)["error"]
