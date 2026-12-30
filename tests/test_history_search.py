"""Exercise the registered tool without any extracted memories, vectors or DAG."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.people.store import PeopleStore
from xiaomei_brain.tools.builtin.memory_search import create_memory_search_tools
from xiaomei_brain.tools.execution_context import bind_tool_execution
from xiaomei_brain.tools.registry import ToolRegistry


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "brain.db"
    people = PeopleStore(path)
    db = ConversationDB(path)
    people.create_person("小周", person_id="alice")
    for sid, owner in [("old", "alice"), ("new", "alice"), ("private", "bob")]:
        people.ensure_session(sid, "person", owner)
    for sid in ("group", "other"):
        people.ensure_session(sid, "conversation", sid)
    registry = ToolRegistry()
    for tool in create_memory_search_tools(SimpleNamespace(conversation_db=db)):
        registry.register(tool)
    try:
        yield db, people, registry
    finally:
        db.close()
        people.close()


def lookup(registry, *, person="alice", session="new", turn="now", **args):
    with bind_tool_execution(tool_call_id="c", tool_name="history_search", arguments=args,
                             artifact_callback=None, person_id=person, session_id=session, turn_id=turn):
        return json.loads(registry.execute("history_search", **args))


def reread(registry, ref, *, person="alice", session="new", **args):
    with bind_tool_execution(tool_call_id="r", tool_name="history_read", arguments={"ref": ref},
                             artifact_callback=None, person_id=person, session_id=session, turn_id="now"):
        return json.loads(registry.execute("history_read", ref=ref, **args))


def test_attachment_references_follow_scope_and_verified_backup(case, tmp_path):
    from xiaomei_brain.backup.service import AgentBackupService
    from xiaomei_brain.memory.sources import blob_path, preserve, verified_bytes

    db, people, reg = case
    data = b"original"
    digest = preserve(tmp_path, data)
    item = dict(id="f", name="清单.txt", mime_type="text/plain", size=len(data), _original_digest=digest)
    mid = db.log("old", "user", "看清单", "alice", metadata={"attachments": [item]})
    original, = lookup(reg, query="清单", kind="attachment")["messages"]
    ref = original["ref"]
    assert reread(reg, f"msg:{mid}")["files"] == [original]
    assert reread(reg, ref, offset=2, limit=3)["text"] == "igi"
    assert digest not in str(reread(reg, ref))
    assert "error" in reread(reg, ref, person="bob", session="private")
    assert "error" in reread(reg, ref, session="group")
    backup = AgentBackupService(tmp_path, [db.db_path])
    snap = backup.backup_now(reason="test")
    assert verified_bytes(snap.path, digest, len(data)) == data
    blob_path(tmp_path, digest).write_bytes(b"tampered")
    assert reread(reg, ref)["availability"] == "unavailable"
    with pytest.raises(ValueError, match="integrity"):
        backup.backup_now(reason="test")
    assert verified_bytes(snap.path, digest, len(data)) == data
    people.delete_session("old", "person", "alice")
    assert "error" in reread(reg, ref, details_only=True)


def test_archive_hint_only_for_visible_files_after_deduplication(case, tmp_path):
    from xiaomei_brain.memory.sources import preserve

    db, _, reg = case
    for n, data in enumerate((b"first", b"second")):
        item = dict(id=str(n), name="notes.txt", mime_type="text/plain", size=len(data),
                    _original_digest=preserve(tmp_path, data))
        db.log("old", "user", "归档资料", "alice", metadata={"attachments": [item]})

    page = lookup(reg, query="归档资料")
    assert "history_read" in page["read_hint"]
    refs = [msg["files"][0]["ref"] for msg in page["messages"]]
    assert [reread(reg, ref)["text"] for ref in refs] == ["first", "second"]
    assert "read_hint" not in lookup(reg, query="归档资料")
    assert "read_hint" not in lookup(reg, query="归档资料", person="bob", session="private")
    files = lookup(reg, kind="attachment", query="notes.txt")
    assert "history_read" in files["read_hint"]
    assert [f["ref"] for f in files["messages"]] == refs


def test_group_remote_materialized_in_place(case, tmp_path):
    from xiaomei_brain.memory.sources import preserve

    db, _, reg = case
    item = dict(id="remote", name="手册.txt", mime_type="text/plain")
    mid = db.log_group_message(session_id="group", channel="feishu", issuer="t", external_message_id="1",
                               external_subject="x", content="资料", person_id="bob",
                               metadata={"remote_attachment": item})
    page = lookup(reg, session="group", query="手册", kind="attachment")
    assert "read_hint" not in page
    file, = page["messages"]
    assert file["availability"] == "remote_only"
    ref = file["ref"]
    assert "text" not in reread(reg, ref, session="group")
    db.update_group_message_metadata(mid, {"materialized_attachment": dict(
        item, size=3, _original_digest=preserve(tmp_path, b"doc"))})
    assert reread(reg, ref, session="group")["text"] == "doc"
    assert "error" in reread(reg, ref, session="other")
    assert "error" in reread(reg, ref, person="bob", session="private")


def test_revoked_file_cannot_be_replayed_from_reread_result(case, tmp_path):
    from xiaomei_brain.memory.sources import preserve

    db, people, reg = case
    db.log("old", "user", "资料", "alice", metadata={"attachments": [
        dict(id="one", name="资料.txt", size=6, _original_digest=preserve(tmp_path, b"secret")),
    ]})
    file, = lookup(reg, kind="attachment", query="资料")["messages"]
    content = json.dumps(reread(reg, file["ref"]))
    mid = db.log("new", "tool", content, "alice", "history_read", "x", {"turn_id":"then"})
    db.log("new", "tool", content, "alice", "history_search", "y", {"turn_id":"then"})
    hit, = lookup(reg, query="secret", kind="tool_result")["messages"]
    assert hit["ref"] == f"tool:{mid}"
    people.delete_session("old", "person", "alice")
    assert not lookup(reg, query="secret", kind="tool_result")["messages"]
    assert "error" in reread(reg, hit["ref"])


def test_browser_download_and_activity_delivery_are_different_sources(case, tmp_path):
    from xiaomei_brain.activity.service import ActivityService
    from xiaomei_brain.activity.store import ActivityStore

    db, _, reg = case
    path = tmp_path / "workspace" / "downloads" / "manual.txt"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"edition 1")
    data = dict(name=path.name, downloaded=True, size=9, workspace_path="downloads/manual.txt")
    db.log("old", "tool", json.dumps(data), "alice", "browser_control", "dl", {"turn_id":"then"})
    path.write_bytes(b"edition 2")
    store = ActivityStore(db.db_path)
    try:
        ActivityService(store).create(category="work", kind="work", title="manual",
            scope_type="person", scope_id="alice", person_id="alice",
            origin_session_id="old", delivery_status="not_delivered")
        hits = lookup(reg, kind=["resource","receipt"], query="manual")["messages"]
        resource, receipt = hits
        assert reread(reg, resource["ref"])["text"] == "edition 1"
        assert reread(reg, receipt["ref"])["status"] == "not_delivered"
        assert "error" in reread(reg, receipt["ref"], session="private", person="bob")
    finally:
        store.close()


def test_version_chain_and_tool_result_references(case, tmp_path, monkeypatch):
    from xiaomei_brain.gateway import artifacts

    db, _, reg = case
    monkeypatch.setattr(artifacts, "_agent_root", lambda _: tmp_path)
    path = tmp_path / "workspace" / "outputs" / "report.txt"
    path.parent.mkdir(parents=True)
    for i, text in enumerate(("first", "second")):
        path.write_text(text, encoding="utf-8")
        item, = artifacts.discover_tool_artifacts("demo", "old", "t", "write", {"path":str(path)}, "ok")
        db.log("old", "tool", "written " + text, "alice", tool_name="write",
               tool_call_id=str(i), metadata={"turn_id":"t"})
        db.save_artifact("old", item, user_id="alice", tool_call_id=str(i))
    path.unlink()
    first, second = lookup(reg, query="report.txt", kind="artifact")["messages"]
    old = reread(reg, first["ref"])
    assert old["text"] == "first"
    linked = {v["relation"]: v["ref"] for v in old["links"]}
    assert linked["next"] == second["ref"]
    assert reread(reg, second["ref"])["text"] == "second"
    tool, = lookup(reg, query="written first", kind="tool_result")["messages"]
    assert linked["tool_result"] == tool["ref"]
    assert reread(reg, tool["ref"])["files"] == [first]
    assert "error" in reread(reg, tool["ref"], session="private", person="bob")


def test_reread_sheet_and_vision_on_demand_only(case, tmp_path, monkeypatch):
    import base64
    import io
    from unittest.mock import Mock

    from xiaomei_brain.gateway import attachments
    from xiaomei_brain.plugin.registry import PluginRegistry
    from xiaomei_brain.plugins.tools.document_spreadsheet.extractor import SpreadsheetExtractor

    db, _, _ = case
    monkeypatch.setattr(attachments, "_agent_root", lambda _: tmp_path)
    book = pytest.importorskip("openpyxl").Workbook()
    book.active.append(["first"])
    book.create_sheet("second").append(["second", 123])
    buffer = io.BytesIO()
    book.save(buffer)
    image = b"original-image"
    prepared, _, paths = attachments.prepare_attachments("demo", "old", [
        dict(id=name, name=name, mime_type=mime, size=len(data),
             data_base64=base64.b64encode(data).decode("ascii"))
        for name, mime, data in [("sample.xlsx", SpreadsheetExtractor.mime_types[0], buffer.getvalue()),
                                 ("sample.png", "image/png", image)]
    ])
    db.log("old", "user", "请核对", "alice", metadata={"attachments":prepared})
    for path in paths:
        path.unlink()
    plugins = PluginRegistry()
    plugins.register_document_extractor(SpreadsheetExtractor())
    model = Mock(supports_vision=True)
    model.chat.return_value = SimpleNamespace(content="仅为识别结果")
    agent = SimpleNamespace(conversation_db=db, _registry=plugins, llm=model)
    registry = ToolRegistry()
    for tool in create_memory_search_tools(agent):
        registry.register(tool)
    sheet, photo = lookup(registry, query="sample", kind="attachment")["messages"]
    first = reread(registry, sheet["ref"])["document"]
    assert first["content"] == "first"
    result = reread(registry, sheet["ref"], section=first["sections"][1]["key"])
    assert "123" in result["document"]["content"]
    assert "notice" in reread(registry, photo["ref"])
    assert "error" in reread(registry, photo["ref"], person="bob", session="private", question="描述")
    model.chat.assert_not_called()
    assert reread(registry, photo["ref"], question="描述")["interpretation"] == "仅为识别结果"
    content = model.chat.call_args.kwargs["messages"][0]["content"]
    assert base64.b64decode(content[1]["image_url"]["url"].split(",")[1]) == image


def test_find_unextracted_message_and_correction_only_in_original_session(case):
    db, _, reg = case
    db.log("old", "user", "我们说的是北库。", "alice")
    hit = db.log("old", "user", "补发 18 米。", "alice", metadata={"attachments": [{
        "name": r"C:\secret\回单.pdf", "local_path": "private", "url": "token"}]})
    db.log("old", "assistant", "工具中间消息", "alice", metadata={"tool_calls": [{}]})
    db.log("old", "tool", "工具内容", "alice")
    db.log("new", "user", "另一会话。", "alice")
    db.log("old", "assistant", "<think>隐藏</think>记下来了。", "alice")
    db.log("old", "user", "等等，实际是 16 米。", "alice")
    db.log("new", "user", "你说补发了多少？", "alice", metadata={"turn_id": "now"})
    before = db._get_conn().total_changes
    match, = lookup(reg, query="补发")["messages"]
    assert match["ref"] == f"msg:{hit}" and match["speaker"] == "小周"
    assert match["attachments"] == ["回单.pdf"] and "secret" not in str(match)
    context = lookup(reg, around=match["ref"], source="both")["messages"]
    assert [m["text"] for m in context] == [
        "我们说的是北库。", "补发 18 米。", "记下来了。", "等等，实际是 16 米。",
    ]
    assert context[2]["source"] == "agent"
    assert not lookup(reg, query="隐藏", source="agent")["messages"]
    assert db._get_conn().total_changes == before


def test_time_only_and_literal_search_have_stable_pages(case):
    db, _, reg = case
    start = datetime(2026, 3, 2).timestamp()
    for delta, text in [(-1, "之前"), (0, "50%_A"), (0, "50xxA"), (1, "之后"), (86400, "次日")]:
        mid = db.log("old", "user", text, "alice")
        db._get_conn().execute("UPDATE messages SET created_at=? WHERE id=?", (start + delta, mid))
    db._get_conn().commit()
    day = dict(start="2026-03-02", end="2026-03-02", limit=2)
    page = lookup(reg, **day)
    assert [m["text"] for m in page["messages"]] == ["50%_A", "50xxA"]
    rest = lookup(reg, **day, offset=page["next_offset"])
    assert [m["text"] for m in rest["messages"]] == ["之后"] and not rest["has_more"]
    matches = lookup(reg, query="%_a", start=day["start"], end="2026-03-02 00:00:01", turn="next")
    assert [m["text"] for m in matches["messages"]] == ["50%_A"]


def test_private_scope_and_deleted_or_forged_anchors(case):
    db, people, reg = case
    old = db.log("old", "user", "记录 1", "alice")
    foreign = db.log("private", "user", "记录 2", "bob")
    db.log("new", "user", "记录 3", "bob")
    db.log("group", "user", "记录 4", "alice")
    assert not lookup(reg, around=f"msg:{foreign}")["messages"]
    assert [m["text"] for m in lookup(reg, query="记录")["messages"]] == ["记录 1"]
    people.delete_session("old", "person", "alice")
    assert not lookup(reg, query="记录")["messages"]
    assert not lookup(reg, around=f"msg:{old}")["messages"]
    for sid in ("old", "private", "missing"):
        assert "error" in lookup(reg, session=sid, query="记录")


def test_group_chatter_and_mentions_are_scoped_and_not_counted_twice(case):
    db, _, reg = case
    db.log("old", "user", "出发，私聊", "alice")
    for sid, external_id in [("group", "a"), ("group", "b"), ("other", "c"), ("group", "d")]:
        db.log_group_message(
            session_id=sid, channel="feishu", issuer="tenant", external_message_id=external_id,
            external_subject="external", content="出发", person_id="bob", display_name="小陈",
            metadata={"remote_attachment": {"name": "路书.pdf", "token": "hidden"}},
        )
    db.log("group", "user", "出发，收到吗？", "bob", metadata={"external_message_id": "b"})
    db.log("group", "assistant", "收到。", "bob")
    db.log("group", "user", "出发时间？", "alice",
           metadata={"external_message_id": "d", "turn_id": "now"})
    hits = lookup(reg, session="group", query="出发")["messages"]
    assert [m["text"] for m in hits] == ["出发", "出发，收到吗？"]
    assert hits[0]["speaker"] == "小陈" and hits[0]["attachments"] == ["路书.pdf"]
    ref = hits[0]["ref"]
    assert not lookup(reg, around=ref)["messages"]
    assert not lookup(reg, session="other", around=ref)["messages"]
    context = lookup(reg, session="group", person="conversation:group", around=ref, source="both")["messages"]
    assert [m["text"] for m in context] == ["出发", "出发，收到吗？", "收到。"]
    assert "error" in lookup(reg, session="group", person="conversation:other", query="出发")
    assert [m["source"] for m in lookup(reg, session="group", query="收到", source="agent")["messages"]] == ["agent"]


def test_long_message_can_be_read_through_to_its_final_correction(case):
    db, _, reg = case
    body = "初稿：" + "资料" * 700 + "更正：三号库房。"
    db.log("old", "user", body, "alice")
    head, = lookup(reg, query="初稿")["messages"]
    tail, = lookup(reg, around=head["ref"], text_offset=head["next_text_offset"])["messages"]
    assert head["text"] + tail["text"] == body
    assert "next_text_offset" not in tail
    assert "三号库房" in lookup(reg, query="更正")["messages"][0]["text"]
    assert not lookup(reg, person="bob", session="private", around=head["ref"],
                      text_offset=head["next_text_offset"])["messages"]


def test_missing_identity_and_invalid_filters_fail_closed(case):
    _, _, reg = case
    assert "error" in json.loads(reg.execute("history_search", query="找"))
    schema = reg.get("history_search").parameters
    assert not schema["additionalProperties"]
    assert not {"session_id", "person_id", "user_id"}.intersection(schema["properties"])
    for args in ({"limit": 0}, {"offset": -1}, {"person_id": "bob"}, {"session_id": "old"}):
        assert reg.execute("history_search", query="找", **args).startswith("Error: 工具参数错误")
    for args in ({}, {"start": "昨天"}, {"start": "2026-04-02", "end": "2026-04-01"},
                 {"query": "找", "around": "msg:2"}, {"around": "m1:2"}):
        assert "error" in lookup(reg, **args)


def test_any_keyword_matches_once_per_message_before_paging(case):
    db, _, reg = case
    first = db.log("old", "user", "茶歇，改到周二", "alice")
    db.log("old", "assistant", "茶歇，改到周三", "alice")
    second = db.log("old", "user", "茶歇，改到周二", "alice")
    db.log("private", "user", "周二", "bob")
    db.log("old", "user", "周二的会议不变", "alice")
    args = dict(query=["周二", "茶歇", "茶歇"], limit=2)
    page = lookup(reg, **args)
    assert [m["ref"] for m in page["messages"]] == [f"msg:{first}", f"msg:{second}"]
    assert [m["matched_terms"] for m in page["messages"]] == [["周二", "茶歇"]] * 2
    tail = lookup(reg, **args, offset=page["next_offset"])
    assert not tail["has_more"] and tail["messages"][0]["text"] == "周二的会议不变"
    assert tail["messages"][0]["matched_terms"] == ["周二"]
    answer, = lookup(reg, source="agent", query="茶歇")["messages"]
    assert answer["source"] == "agent" and "周三" in answer["text"]
    assert not lookup(reg, around=answer["ref"])["messages"]
    assert lookup(reg, source="agent", around=answer["ref"])["messages"] == [answer]
    for bad in ({"query": []}, {"query": ["词", 12]}, {"query": ["a"] * 13},
                {"source": "invalid", "query": "词"}):
        assert reg.execute("history_search", **bad).startswith("Error:")
    assert "error" in lookup(reg, query=["   "])


def test_match_reasons_only_use_visible_fields(case):
    db, _, reg = case
    db.log("old", "user", "两车运费 860", "alice", metadata={"attachments": [
        {"name": r"C:\hidden\签收.PDF", "local_path": "private"}]})
    query = ["hidden", "private", "松栈", "运费", "签收.pdf"]
    hit, = lookup(reg, query=query)["messages"]
    assert hit["matched_terms"] == ["运费", "签收.pdf"]
    assert lookup(reg, query=query)["messages"] == [{"ref": hit["ref"], "seen": True}]
    db.log("old", "assistant", "<think>不可见</think>第一车", "alice")
    answer, = lookup(reg, query=["第一车", "不可见"], source="agent")["messages"]
    assert answer["matched_terms"] == ["第一车"]


def test_seen_is_per_turn_and_session_with_explicit_reread(case):
    db, people, reg = case
    db.log("old", "user", "原定周三", "alice")
    db.log("old", "assistant", "好的", "alice")
    db.log("old", "user", "现改周四", "alice")
    first, = lookup(reg, query="原定")["messages"]
    ref = first["ref"]
    repeated = {"ref": ref, "seen": True}
    assert lookup(reg, query="周三", source="both")["messages"] == [repeated]
    context = lookup(reg, around=ref)["messages"]
    assert context[0] == first and context[1]["text"] == "现改周四"
    assert lookup(reg, around=context[1]["ref"])["messages"] == [repeated, context[1]]
    for kwargs in ({"turn": "later"}, {"session": "old"}, {"turn": ""}, {"turn": ""}):
        assert lookup(reg, query="周三", **kwargs)["messages"] == [first]
    assert lookup(reg, query="周三")["messages"] == [repeated]
    people.delete_session("old", "person", "alice")
    assert not lookup(reg, query="周三")["messages"]
    assert not lookup(reg, around=ref)["messages"]
