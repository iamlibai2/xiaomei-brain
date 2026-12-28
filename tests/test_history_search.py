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
    tail = lookup(reg, **args, offset=page["next_offset"])
    assert not tail["has_more"] and tail["messages"][0]["text"] == "周二的会议不变"
    answer, = lookup(reg, source="agent", query="茶歇")["messages"]
    assert answer["source"] == "agent" and "周三" in answer["text"]
    assert not lookup(reg, around=answer["ref"])["messages"]
    assert lookup(reg, source="agent", around=answer["ref"])["messages"] == [answer]
    for bad in ({"query": []}, {"query": ["词", 12]}, {"query": ["a"] * 13},
                {"source": "invalid", "query": "词"}):
        assert reg.execute("history_search", **bad).startswith("Error:")
    assert "error" in lookup(reg, query=["   "])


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
