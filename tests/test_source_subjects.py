"""Integration: ordinary three-turn review, real archive, scoped tools, no LLM calls."""

import json
from types import SimpleNamespace

import pytest

from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.formation import MemoryFormationService
from xiaomei_brain.memory.review import TurnBatchMemoryReviewer
from xiaomei_brain.memory.short_term import ShortTermMemoryStore
from xiaomei_brain.memory.sources import preserve
from xiaomei_brain.people.store import PeopleStore
from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
from xiaomei_brain.tools.execution_context import bind_tool_execution
from xiaomei_brain.tools.registry import ToolRegistry


def person_quote(text, turn="T1"):
    return dict(evidence_turn_ids=[turn], evidence=["person"], quote=text)


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "brain.db"
    people = PeopleStore(path)
    for sid, scope in [("old", "alice"), ("later", "alice"), ("new", "alice"), ("bob", "bob")]:
        people.ensure_session(sid, "person", scope)
    people.ensure_session("room", "conversation", "wall")
    db = ConversationDB(path)
    short = ShortTermMemoryStore(str(path))
    service = MemoryFormationService(short_term=short, long_term=None, conversation_db=db)
    agent = SimpleNamespace(conversation_db=db, short_term_memory=short)
    registry = ToolRegistry()
    for tool in create_memory_search_tools(agent):
        registry.register(tool)

    def turn(tid, text, *contents, session="old", person="alice"):
        files = [dict(id=str(i), name="同名.txt", size=len(data), mime_type="text/plain",
                      _original_digest=preserve(tmp_path, data)) for i, data in enumerate(contents)]
        mid = db.log(session, "user", text, person, metadata=dict(turn_id=tid, attachments=files))
        db.log(session, "assistant", "收到", person, metadata=dict(turn_id=tid))
        return f"msg:{mid}"

    def review(*links, session="old", turns=1, actions=()):
        calls = []

        def chat(**kwargs):
            calls.append(kwargs["messages"][0]["content"])
            return SimpleNamespace(content=json.dumps(dict(actions=actions, source_links=links)))

        reviewer = TurnBatchMemoryReviewer(llm_client=SimpleNamespace(chat=chat),
            conversation_db=db, formation_service=service, longterm_memory=None)
        result = reviewer.review_next(person_id="alice", session_id=session, batch_turns=turns)
        assert len(calls) == 1
        return result, calls[0]

    def call(tool="history_search", *, session="new", person="alice", **args):
        with bind_tool_execution(tool_call_id="call", tool_name=tool, arguments=args,
                                 artifact_callback=None, person_id=person, session_id=session, turn_id="now"):
            answer = registry.execute(tool, **args)
        return answer if tool == "memory_search" else json.loads(answer)

    try:
        yield SimpleNamespace(db=db, people=people, short=short, turn=turn, review=review, call=call)
    finally:
        for store in (short, db, people):
            store.close()


def test_reading_and_speech_can_identify_an_original_without_claims(case):
    case.turn("a", "先留存。", b"old")
    case.review()
    meta = {"turn_id": "b"}
    msg = case.db.log("later", "user", "封面就是这次活动。", "alice", metadata=meta)
    tool = case.db.log("later", "tool", json.dumps({"content": "展期：五月至六月"}),
                       "alice", "read_document", "doc", meta)
    case.db.log("later", "assistant", "看到了。", "alice", metadata=meta)
    link = dict(operation="bind", subject="初夏展览", sources=["source:1"],
                evidence_turn_ids=["T1"], evidence=["tool_result:1", "person"])
    result, prompt = case.review(link, dict(link, subject="其他", evidence=["tool_result:2"]),
                                 session="later")
    assert "展期：五月至六月" in prompt
    assert result.source_link_changes == 1 and result.rejected == 1 and not result.memory_ids
    bound, = case.call("history_read", ref="source:1")["subjects"]
    assert bound["name"] == "初夏展览"
    assert set(bound["evidence_refs"]) == {f"tool:{tool}", f"msg:{msg}"}
    case.db._get_conn().execute("UPDATE conversation_sessions SET deleted_at=1 WHERE session_id='later'")
    assert "subjects" not in case.call("history_read", ref="source:1")


def test_late_identification_without_any_memory(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view

    c = case
    c.turn("a", "两张旧照，先存好。", b"one", b"two")
    c.review()
    assert "subjects" not in c.call("history_read", ref="source:1")
    msg = c.turn("b", "上次两张都是老屋。", session="later")
    c.turn("c", "第一张是客厅。", session="later")
    c.turn("d", "回头再看。", session="later")
    result, prompt = c.review(dict(operation="bind", subject="老屋", **person_quote("都是老屋"),
                                   sources=["source:1", "source:2"]), session="later", turns=3)
    assert result.processed and result.rejected == 0
    assert result.source_link_changes == 2 and result.changed_count == 0
    assert not c.short.list_active() and not result.memory_ids
    assert "source:1" in prompt and "source:2" in prompt and "source_links" in prompt
    assert prompt.index("source:1") < prompt.index("source:2")
    assert "msg:1 附件1" in prompt and "msg:1 附件2" in prompt
    clues = []
    c.short.complete_window([], [], "老屋的照片", person_id="alice", session_id="new",
                            before_id=100, clues=clues)
    view = "\n".join(_render_memory_view(SimpleNamespace(memory=SimpleNamespace(recall_clues=clues))))
    assert "source:1" in view and "资料线索" in view and "history_read" in view
    item = c.call("history_read", ref="source:1")
    assert item["text"] == "one"
    assert item["subjects"] == [dict(subject_ref="s:1", name="老屋", evidence=msg)]
    first = c.call(subject_ref="s:1", limit=1)
    second = c.call(subject_ref="s:1", limit=1, offset=first["next_offset"])
    assert [m["ref"] for m in first["messages"] + second["messages"]] == ["source:2", "source:1"]
    assert not second["has_more"]
    for ref in ("", "s:1"):
        found = c.call("memory_search", query="老屋", subject_ref=ref)
        assert "source:1" in found and "s:1" in found
    for ctx in [dict(session="bob", person="bob"), dict(session="room")]:
        assert not c.call(subject_ref="s:1", **ctx)["messages"]
        assert "error" in c.call("history_read", ref="source:1", **ctx)
    c.people.delete_session("later", "person", "alice")
    assert not c.call(subject_ref="s:1")["messages"]
    assert "subjects" not in c.call("history_read", ref="source:1")
    assert "source:1" not in c.call("memory_search", query="老屋")


def test_correct_one_of_several_subjects_without_rewriting_history(case):
    c = case
    c.turn("a", "照片里有老屋和阿宁", b"image")
    template = dict(operation="bind", sources=["source:1"], **person_quote("照片里有老屋和阿宁"))
    c.review(dict(template, subject="老屋"), dict(template, subject="阿宁"))
    assert len(c.call("history_read", ref="source:1")["subjects"]) == 2
    after = c.turn("b", "弄错了，是旧车站，不是老屋。")
    result, prompt = c.review(dict(operation="correct", old_subject_id="s:1", subject="旧车站",
                                   sources=["source:1"], **person_quote("是旧车站，不是老屋")))
    assert not result.rejected and "s:1" in prompt
    assert not c.call(subject_ref="s:1")["messages"]
    item = c.call("history_read", ref="source:1")
    assert [s["name"] for s in item["subjects"]] == ["阿宁", "旧车站"]
    assert item["subjects"][1]["evidence"] == after
    c.turn("c", "也不是阿宁。")
    c.review(dict(operation="unbind", subject_id="s:2", sources=["source:1"],
                  **person_quote("不是阿宁")))
    rows = c.db._get_conn().execute("""
        SELECT subject_id,evidence_id,retired_by FROM source_subjects ORDER BY subject_id
    """)
    assert [tuple(r) for r in rows] == [(1, 1, 3), (2, 1, 5), (3, 3, None)]
    c.people.delete_session("old", "person", "alice")
    assert not c.call(subject_ref="s:3")["messages"]


def test_unseen_refs_forged_evidence_and_ambiguous_target_cannot_reassign(case):
    c = case
    c.turn("a", "不应跨身份", b"secret", person="bob", session="bob")
    c.turn("b", "这两份是不同的两处北库。", b"A", b"B")
    first = dict(operation="bind", subject="北库", **person_quote("不同的两处北库"),
                 sources=["source:2"])
    result, prompt = c.review(first, dict(first, subject_id="new", sources=["source:3"]),
                              dict(first, sources=["source:1"]), dict(first, evidence="msg:1"),
                              dict(first, quote="未经确认"), dict(first, subject_id="s:99"))
    assert result.rejected == 4
    assert "source:1" not in prompt
    assert [f["ref"] for f in c.call(subject_ref="s:1")["messages"]] == ["source:2"]
    assert [f["ref"] for f in c.call(subject_ref="s:2")["messages"]] == ["source:3"]
    c.turn("c", "是新仓的。", b"C")
    c.review(dict(operation="bind", subject="新仓", sources=["source:4"], **person_quote("新仓")))
    c.turn("d", "好像也是北库的，等核实。")
    correction = dict(operation="correct", subject="北库", sources=["source:4"],
                      **person_quote("好像也是北库的"), old_subject_id="s:3")
    result, _ = c.review(correction, dict(correction, sources=["source:4", "source:2"], subject="旧仓"))
    assert result.rejected == 2
    assert c.call(subject_ref="s:3")["messages"][0]["ref"] == "source:4"
    assert not c.db._get_conn().execute("SELECT 1 FROM subjects WHERE name='旧仓'").fetchone()


def test_identification_uses_only_the_selected_person_quote(case):
    c = case
    c.turn("a", "先留一张。", b"one")
    mid = c.turn("b", "照片拍的是旧站。")
    c.turn("c", "照片拍的是旧站。")
    link = dict(operation="bind", sources=["source:1"], subject="旧站",
                **person_quote("拍的是旧站", "T2"))
    result, prompt = c.review(
        dict(link, evidence_turn_ids=["T1"]),
        dict(link, evidence_turn_ids=["T2", "T3"]),
        dict(link, evidence_turn_ids=["T2", "T4"]),
        dict(link, evidence=["agent"], quote="收到"),
        dict(link, evidence=["person", "agent"]),
        dict(link, evidence=[mid]),
        dict(link, evidence=mid),
        link, turns=3,
    )
    assert result.rejected == 7 and result.source_link_changes == 1
    assert '"source_links":[{' in prompt
    assert c.call("history_read", ref="source:1")["subjects"][0]["evidence"] == mid
    c.turn("d", "弄错了，应该是新站。")
    c.turn("e", "弄错了，应该是新站。")
    result, _ = c.review(dict(operation="correct", sources=["source:1"], subject="新站",
                              old_subject_id="s:1", evidence_turn_ids=["T1", "T2"],
                              evidence=["person"], quote="应该是新站"), turns=2)
    assert result.rejected == 1 and not result.source_link_changes
    assert c.call("history_read", ref="source:1")["subjects"] == [
        dict(subject_ref="s:1", name="旧站", evidence=mid)]


def test_group_subject_and_reread_older_than_review_directory(case):
    c = case
    c.turn("a", "先留一下", b"old", session="room")
    c.turn("b", "其他文件", *([b"later"] * 15), session="room")
    c.review(session="room", turns=2)
    read = c.call("history_read", ref="source:1", session="room")
    c.db.log("room", "tool", json.dumps(read), "alice", "history_read", "r", {"turn_id": "c"})
    c.turn("c", "刚才打开的这张是东院。", session="room")
    result, prompt = c.review(dict(operation="bind", sources=["source:1"], subject="东院",
                                   **person_quote("这张是东院")), session="room")
    assert result.source_link_changes == 1 and "source:1 " in prompt and "重查于T1" in prompt
    files = c.call(subject_ref="s:1", session="room", person="bob")["messages"]
    assert [f["ref"] for f in files] == ["source:1"]
    assert not c.call(subject_ref="s:1")["messages"]
    assert not c.call(subject_ref="s:1", session="bob", person="bob")["messages"]


def test_review_inherits_subject_from_revisited_file_or_directed_search(case, monkeypatch):
    c = case
    c.turn("first", "这张照片是老屋。", b"one")
    c.review(dict(operation="bind", subject="老屋", sources=["source:1"],
                  **person_quote("这张照片是老屋")))
    monkeypatch.setattr(c.short, "find_similar", lambda *a, **kw: [])
    meta = {"turn_id": "open"}
    c.db.log("later", "user", "翻翻看。", "alice", metadata=meta)
    read = c.call("history_read", ref="source:1", session="later")
    c.db.log("later", "tool", json.dumps(read), "alice", "history_read", "read", meta)
    c.db.log("later", "assistant", "找到了。", "alice", metadata=meta)
    _, prompt = c.review(session="later")
    assert "原件 source:1" in prompt and "重查于T1" in prompt
    assert "s:1 老屋" in prompt.split("仅作辨认线索】")[1].split("【相关历史经历】")[0]
    meta = {"turn_id":"look"}
    c.db.log("new", "user", "翻翻看。", "alice", metadata=meta)
    calls = [dict(id="look", function=dict(name="history_search",
                  arguments=json.dumps(dict(subject_ref="s:1"))))]
    c.db.log("new", "assistant", "", "alice", metadata=dict(meta, tool_calls=calls))
    c.db.log("new", "tool", json.dumps(c.call(subject_ref="s:1")), "alice",
             "history_search", "look", meta)
    c.db.log("new", "assistant", "找到了。", "alice", metadata=meta)
    _, prompt = c.review(session="new")
    assert "s:1 老屋" in prompt.split("仅作辨认线索】")[1].split("【相关历史经历】")[0]
    assert "重查于" not in prompt and "[tool_result:1 " not in prompt


def test_association_uses_the_identified_revision_not_latest(case, tmp_path):
    c = case

    def save(tid, data):
        c.db.save_artifact("old", dict(id="draft", turn_id=tid, name="draft.txt",
                                       mime_type="text/plain", size=len(data),
                                       _original_digest=preserve(tmp_path, data)), user_id="alice")

    save("a", b"v1")
    c.turn("a", "第一版是春展的。")
    c.review(dict(operation="bind", sources=["source:1"], **person_quote("第一版是春展的"),
                  subject="春展"))
    save("b", b"v2")
    files = c.call(subject_ref="s:1")["messages"]
    assert [f["ref"] for f in files] == ["source:1"]
    assert c.call("history_read", ref="source:1")["text"] == "v1"
    newer = c.call("history_read", ref="source:2")
    assert newer["text"] == "v2" and "subjects" not in newer


def test_materials_follow_a_single_verified_edge_without_rebinding(case):
    c = case
    text = "晨展在东馆举行。夜展也在东馆举行。第一张是晨展和东馆的，第二张是东馆的，第三张是夜展的。"
    msg = c.turn("a", text, b"shared", b"venue", b"other")
    link = dict(operation="bind", **person_quote(text))
    relation = dict(nature="belief", basis="stated", aspect="场地", related_subject="东馆",
                    **person_quote(text))
    result, _ = c.review(
        dict(link, subject="晨展", sources=["source:1"]),
        dict(link, subject="东馆", sources=["source:1", "source:2"]),
        dict(link, subject="夜展", sources=["source:3"]),
        actions=[dict(relation, subject="晨展", content="晨展在东馆举行。"),
                 dict(relation, subject="夜展", content="夜展也在东馆举行。")])
    assert result.rejected == 0 and result.source_link_changes == 4
    refs = {name: f"s:{sid}" for sid, name in c.db._get_conn().execute("SELECT id,name FROM subjects")}
    show, venue = refs["晨展"], refs["东馆"]
    first = c.call(subject_ref=show, limit=1)
    assert first["messages"][0]["ref"] == "source:1"
    assert first["messages"][0]["match"] == "direct"
    second = c.call(subject_ref=show, offset=first["next_offset"], limit=1)
    assert not second["has_more"]  # Neither the shared file again nor the other show.
    file, = second["messages"]
    assert (file["ref"], file["subject_ref"], file["evidence"]) == ("source:2", venue, msg)
    assert file["match"] == "related" and file["subject_name"] == "东馆"
    assert file["via"] == {"from": show, "aspect": "场地", "to": venue, "memory_ref": "m0:1"}
    reverse = c.call(subject_ref=venue)["messages"]
    assert [item["ref"] for item in reverse] == ["source:2", "source:1", "source:3"]
    assert reverse[0]["match"] == "direct" and reverse[2]["via"]["from"] == refs["夜展"]
    assert c.call("history_read", ref="source:2")["subjects"] == [
        dict(subject_ref=venue, name="东馆", evidence=msg)]
    assert not c.call(subject_ref=show, person="bob", session="bob")["messages"]
    assert not c.call(subject_ref=show, session="room")["messages"]
    clues = []
    c.short.complete_window([], [], "晨展", person_id="alice", session_id="new",
                            before_id=100, clues=clues)
    assert [r["sources"] for r in clues if "source_subject" in r] == [["source:1"], ["source:2"]]
    found = c.call("memory_search", query="晨展", subject_ref=show)
    assert "source:2" in found and "场地" in found and "source:3" not in found


def test_material_path_requires_a_live_relation_and_its_own_evidence(case):
    c = case
    c.turn("a", "这是东馆资料。", b"venue")
    c.review(dict(operation="bind", subject="东馆", sources=["source:1"], **person_quote("东馆资料")))
    text = "开幕展在东馆，闭幕展场地可能也是东馆。"
    c.turn("b", text, session="later")
    relation = dict(nature="belief", basis="stated", aspect="场地", related_subject="东馆",
                    **person_quote(text))
    c.review(session="later", actions=[
        dict(relation, subject="开幕展", content="开幕展在东馆。"),
        dict(relation, subject="闭幕展", state="pending", content="闭幕展可能在东馆。")])
    refs = {name: f"s:{sid}" for sid, name in c.db._get_conn().execute("SELECT id,name FROM subjects")}
    assert not c.call(subject_ref=refs["闭幕展"])["messages"]
    file, = c.call(subject_ref=refs["开幕展"])["messages"]
    assert file["match"] == "related" and file["ref"] == "source:1"
    c.people.delete_session("later", "person", "alice")
    assert not c.call(subject_ref=refs["开幕展"])["messages"]
    assert c.call(subject_ref=refs["东馆"])["messages"][0]["match"] == "direct"


def test_inference_routes_are_labelled_and_pending_is_only_a_lead(case):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view

    c = case
    c.turn("a", "这两张是东馆和西馆的资料。", b"east", b"west")
    link = dict(operation="bind", **person_quote("东馆和西馆的资料"))
    c.review(dict(link, subject="东馆", sources=["source:1"]),
             dict(link, subject="西馆", sources=["source:2"]))
    text = "开幕展在第一张图里，闭幕展可能在第二张图里。"
    c.turn("b", text, session="later")
    relation = dict(nature="belief", basis="inferred", aspect="场地", **person_quote(text))
    result, _ = c.review(session="later", actions=[
        dict(relation, subject="开幕展", related_subject="东馆", content="开幕展据此在东馆。"),
        dict(relation, subject="闭幕展", related_subject="西馆", content="闭幕展可能在西馆。", state="pending"),
        dict(relation, subject="另一展览", related_subject="西馆", content="另一展览在西馆。", state="current"),
    ])
    assert result.added == 3 and result.rejected == 0
    conn = c.db._get_conn()
    refs = {name: f"s:{sid}" for sid, name in conn.execute("SELECT id,name FROM subjects")}
    item, = c.call(subject_ref=refs["开幕展"])["messages"]
    assert item["ref"] == "source:1" and item["subject_ref"] == refs["东馆"]
    assert item["via"]["basis"] == "inferred" and item["via"]["memory_ref"] == "m0:1"
    assert not c.call(person="bob", session="bob", subject_ref=refs["开幕展"])["messages"]
    assert not c.call(subject_ref=refs["闭幕展"])["messages"]
    assert c.call(subject_ref=refs["另一展览"])["messages"][0]["via"]["basis"] == "inferred"
    clues = []
    recent, _ = c.short.complete_window([], [], "开幕展", person_id="alice", session_id="new",
                                        before_id=100, clues=clues)
    assert any(r.get("via", {}).get("basis") == "inferred" for r in clues)
    view = "\n".join(_render_memory_view(SimpleNamespace(memory=SimpleNamespace(
        short_term_memories=recent, recall_clues=clues))))
    assert "当前认知" in view and "推断，非直接确认" in view and "尚待核实" not in view
    current = c.call("memory_search", query="开幕展", subject_ref=refs["开幕展"])
    assert "当前认知 · 推断" in current and "关系为推断" in current and "source:1" in current
    pending = c.call("memory_search", query="闭幕展", subject_ref=refs["闭幕展"])
    assert "尚待核实 · 推断" in pending and "source:2" not in pending
    c.people.delete_session("later", "person", "alice")
    assert not c.call(subject_ref=refs["开幕展"])["messages"]


def test_same_name_readings_cannot_bind_the_other_attachment_by_position(case):
    c = case
    c.turn("a", "两份文件先收下。", b"east", b"west")
    meta = {"turn_id": "b"}
    c.db.log("old", "user", "看看分别是哪儿的。", "alice", metadata=meta)
    for i, text in enumerate(("east", "west")):
        c.db.log("old", "tool", json.dumps(dict(attachment_id=str(i), content=text)),
                 "alice", "read_document", f"doc{i}", meta)
    c.db.log("old", "assistant", "看过了。", "alice", metadata=meta)
    west = dict(operation="bind", subject="西馆", evidence_turn_ids=["T2"],
                evidence=["tool_result:1"], sources=["source:2"])
    east = dict(west, subject="东馆", evidence=["tool_result:2"], sources=["source:1"])
    result, prompt = c.review(dict(west, sources=east["sources"]), dict(east, sources=west["sources"]),
                              west, east, turns=2)
    assert '原件 source:2] "west"' in prompt and '原件 source:1] "east"' in prompt
    assert result.source_link_changes == 2 and result.rejected == 2
    for ref, subject in (("source:1", "东馆"), ("source:2", "西馆")):
        bound, = c.call("history_read", ref=ref)["subjects"]
        assert bound["name"] == subject


def test_repeated_attachment_id_does_not_select_an_original_by_recency(case):
    c = case
    # Each upload uses the session-local ID "0", so this reading has two candidates.
    c.turn("a", "第一份。", b"old")
    c.turn("b", "第二份。", b"new")
    meta = {"turn_id": "c"}
    c.db.log("old", "user", "帮我看一下。", "alice", metadata=meta)
    c.db.log("old", "tool", '{"attachment_id":"0","content":"new"}',
             "alice", "read_document", "read", meta)
    c.db.log("old", "assistant", "看完了。", "alice", metadata=meta)
    result, prompt = c.review(dict(operation="bind", subject="展厅", sources=["source:2"],
                                   evidence_turn_ids=["T3"], evidence=["tool_result:1"]), turns=3)
    assert '原件编号未确定] "new"' in prompt
    assert result.rejected == 1 and result.source_link_changes == 0


def test_object_materials_distinguish_cited_originals_from_identifications(case):
    c = case
    c.turn("a", "两份先收下。", b"one", b"two")
    c.review()
    # Two reads in the same turn, same file names, only one cited by each belief.
    meta = {"turn_id": "b"}
    c.db.log("old", "user", "再看看两份资料。", "alice", metadata=meta)
    reads = [c.db.log("old", "tool", json.dumps(dict(attachment_id=str(i), content=v)),
                      "alice", "read_document", f"doc{i}", meta) for i, v in enumerate(("one", "two"))]
    c.db.log("old", "assistant", "看过了。", "alice", metadata=meta)
    # Review numbers the most recent reading first, not by attachment order.
    action = dict(nature="belief", subject="春展", basis="observed", aspect="展期",
                  evidence_turn_ids=["T1"], evidence=["tool_result:2"], content="春展为期一天。")
    relation = dict(action, aspect="场地", related_subject="西馆", basis="inferred",
                    evidence=["tool_result:1"], content="据另一份资料推断，春展在西馆。")
    result, prompt = c.review(actions=[action, relation])
    assert '[tool_result:1 阅读结果，仅作资料；原件 source:2] "two"' in prompt
    assert '[tool_result:2 阅读结果，仅作资料；原件 source:1] "one"' in prompt
    assert result.added == 2 and result.source_link_changes == 0
    first, second = c.call(subject_ref="s:1")["messages"]
    assert (first["ref"], first["match"], first["evidence"]) == ("source:1", "evidence", f"tool:{reads[0]}")
    assert (first["memory_ref"], first["aspect"], first["basis"]) == ("m0:1", "展期", "observed")
    assert (second["ref"], second["basis"]) == ("source:2", "inferred")
    assert "subjects" not in c.call("history_read", ref=first["ref"])
    via = c.call(subject_ref="s:2")["messages"][0]
    assert via["via"]["basis"] == "inferred" and via["ref"] == "source:1"
    text = c.call("memory_search", query="春展", subject_ref="s:1")
    assert "认知依据" in text and "推断依据" in text
    assert not c.call(subject_ref="s:1", person="bob", session="bob")["messages"]
    assert not c.call(subject_ref="s:1", session="room")["messages"]

    c.turn("c", "这张是春展的。", session="later")
    c.review(dict(operation="bind", sources=["source:2"], subject_id="s:1",
                  **person_quote("这张是春展的")), session="later")
    page = c.call(subject_ref="s:1", limit=1)
    assert page["messages"][0]["match"] == "direct"
    last = c.call(subject_ref="s:1", limit=1, offset=page["next_offset"])
    assert not last["has_more"] and last["messages"] == [first]


def test_evidence_material_tracks_reread_not_neighbouring_files(case):
    c = case
    c.turn("a", "不同的资料。", b"old", b"other")
    c.review()
    meta = {"turn_id": "b"}
    c.db.log("later", "user", "翻一下旧档。", "alice", metadata=meta)
    read = c.call("history_read", ref="source:1", session="later")
    tool = c.db.log("later", "tool", json.dumps(read), "alice", "history_read", "r", meta)
    c.db.log("later", "assistant", "已查阅。", "alice", metadata=meta)
    action = dict(nature="belief", subject="展览", basis="observed", aspect="版本",
                  evidence_turn_ids=["T1"], evidence=["tool_result:1"], content="展览的旧版资料。")
    result, prompt = c.review(session="later", actions=[action])
    assert 'tool_result:1 阅读结果，仅作资料；原件 source:1' in prompt
    assert result.added == 1 and result.source_link_changes == 0
    found, = c.call(subject_ref="s:1")["messages"]
    assert (found["ref"], found["match"], found["evidence"]) == ("source:1", "evidence", f"tool:{tool}")
    c.people.delete_session("old", "person", "alice")
    assert not c.call(subject_ref="s:1")["messages"]
