"""Same question and storage, with or without a prior line of thought."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_integration_context_assembly import _make_mock_agent
from tests.test_memory_evolution import ALICE, BELIEF, EVENT, case, reviewed_turn, review_changes, turn
from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.cognition import CognitiveSpace
from xiaomei_brain.consciousness.context_pipeline import build_context, build_simple_context
from xiaomei_brain.consciousness.l2_engine import L2Engine
from xiaomei_brain.consciousness.memory_window import _semantic_memory_channels
from xiaomei_brain.consciousness.self_image_proxy import SelfImage
from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
from xiaomei_brain.memory import subjects


def test_decision_reads_live_scene_and_real_receipts_after_wait(case):
    db, service, _ = case
    reviewed_turn(case, "1", "返程改到清晨。", [
        dict(BELIEF, subject="返程", aspect="时间", content="返程改到清晨。")])
    person = SimpleNamespace(person_id="alice", display_name="小林")
    people = SimpleNamespace(list_people=lambda **kw: [person], get_person=lambda _: person)
    run = SimpleNamespace(
        id="run:1", runtime_session_id="autonomous:1", scope_type="session", person_id="alice",
        origin_session_id="a", source_type="intent", title="行程", status=SimpleNamespace(value="completed"),
        result_summary="已生成行程单", delivery_status="not_delivered", updated_at=123,
    )
    agent = SimpleNamespace(
        conversation_db=db, short_term_memory=service.short_term,
        people_service=SimpleNamespace(store=people),
        activity_service=SimpleNamespace(store=SimpleNamespace(list=lambda **kw: [run])),
    )
    pending = [{"user_id": "alice", "session_id": "a", "last_user_message": "返程"}]
    si = SelfImage()
    si.intent.intent_buffer = [
        dict(type="work", user_id="alice", session_id="a", params={"action": "联系客运站"}),
        dict(type="work", user_id="bob", session_id="b", content="其他人的工作"),
    ]
    c = SimpleNamespace(agent=agent, self_image=si, purpose=None, _cancel_check=None,
                        pending_intent_scopes=lambda: pending, consume_intent_scopes=Mock())
    engine = L2Engine(c)
    engine.cognition = CognitiveSpace()
    engine.cognition.begin_chat(SimpleNamespace(user_id="alice", session_id="a", memory_scope_id="alice"))
    engine.cognition.begin_review("alice", "a", ["m0:1"]).commit([
        {"activity": "new", "focus": "留意出发安排", "refs": ["m0:1"]}])
    model = Mock(return_value="---INTENT---\nINTENT: wait\nREASON: 暂无新进展")
    engine._get_l2_agent = lambda: SimpleNamespace(react_nodb=model)
    scopes = engine._decision_scopes()
    result = engine._call_intent_react("pending_conversations", decision_scopes=scopes)
    engine._finalize_decision_scopes(engine._parse_intent_response(result), scopes)
    c.consume_intent_scopes.assert_called_once_with(pending)
    pending.clear()
    work = engine.cognition.begin_work("alice", "a")
    assert "留意出发安排" in work.summary_prompt()
    work.take_summary('{"summary":"核对了行程单","threads":[{"activity":1,"focus":"留意出发安排是否匹配首班车"}]}')
    assert work.commit()
    scopes = engine._decision_scopes()
    assert scopes == [dict(user_id="alice", session_id="a", focus_only=True)]
    result = engine._call_intent_react("periodic", decision_scopes=scopes)
    engine._finalize_decision_scopes(engine._parse_intent_response(result), scopes)
    c.consume_intent_scopes.assert_called_once()
    assert model.call_count == 2
    system, question = [m["content"] for m in model.call_args.kwargs["messages"]]
    assert "留意出发安排是否匹配首班车" in system and "返程改到清晨。" in system
    assert "归属欲0%" in system and "控制感" not in system and "建议 reflect" not in question
    assert "已生成行程单" in system and "delivery=not_delivered" in system
    assert "联系客运站" in question and "其他人的工作" not in question
    assert "我记录了这次确认" not in system + question
    assert not getattr(si, "_cognitive_turn", None)
    shared = SimpleNamespace(user_id="alice", session_id="g", shared_conversation=True,
                             memory_scope_id="conversation:room")
    engine.cognition.begin_chat(shared)
    engine.cognition.begin_review("conversation:room", "g", []).commit([
        {"activity": "new", "focus": "群聊里的会面"}])
    run.scope_type = "person"
    text = build_simple_context(c, mode="intent", user_id="alice", session_id="g",
                                cognitive_space=engine.cognition)
    assert "群聊里的会面" in text and "留意出发安排" not in text and "返程改到清晨。" not in text
    assert "已生成行程单" not in text


def _consult(space, agent, ref):
    previous = space.begin_chat(agent)
    if ref.startswith(("m0:", "m1:")):
        previous.observations.tool("memory_evidence",
            '{"memories":[{"ref":"' + ref + '","sources":[{"source":"message"}]}]}', 7)
    else:
        previous.observations.tool("history_read", '{"ref":"' + ref + '","text":"已读"}', 7)
    previous.finish()
    assert previous.commit()


@patch("xiaomei_brain.consciousness.context_pipeline.render_execution_context", return_value="执行区")
def test_attention_changes_real_view_before_review_not_the_facts(_execution, case):
    _, service, _ = case
    for tid, aspect, fact in (("1", "入口", "绿庭入口在北门。"), ("2", "展期", "绿庭展期三天。")):
        reviewed_turn(case, tid, fact, [dict(BELIEF, subject="绿庭", aspect=aspect, content=fact)])

    def assemble(ref, question="绿庭的情况？", message_id=9):
        agent = _make_mock_agent(user_id="alice", session_id="a")
        agent.memory_scope_id = "alice"
        agent.short_term_memory = service.short_term
        space = CognitiveSpace()
        _consult(space, agent, ref)
        view = SelfImage()
        messages = build_context(agent, question, user_message_id=message_id, self_image=view,
                                 cognition=space.begin_chat(agent))
        text = messages[0]["content"]
        assert text.count("<认知空间>") == 1
        assert text.index("<认知空间>") < text.index("<对象记忆>") < text.index("</认知空间>") < text.index("执行区")
        assert not getattr(view, "_cognitive_turn", None)
        assert text.count("绿庭入口在北门。") == text.count("绿庭展期三天。") == 1
        return [item["id"] for item in agent.current_memory_references], text

    left, first = assemble("m0:1")
    right, second = assemble("m0:2")
    assert first.index("【本轮关注】") < first.index("<对象记忆>")
    assert left == ["m0:1", "m0:2"] and right == left[::-1]
    assert first.index("绿庭入口在北门。") < first.index("绿庭展期三天。")
    assert second.index("绿庭展期三天。") < second.index("绿庭入口在北门。")
    assert assemble("m0:1", "绿庭展期？")[0] == right
    earlier, by_source = assemble("msg:1")
    assert earlier == left and "关注线索：msg:1" in by_source
    # The current message is never its own historical input, even with a stale handle.
    same_turn = assemble("msg:3", message_id=3)[1]
    assert "【本轮关注】" not in same_turn and "msg:3" not in same_turn


@patch("xiaomei_brain.consciousness.context_pipeline.render_execution_context", return_value="执行区")
def test_focus_finds_unreferenced_fact_without_message_hits(_execution, case):
    _, service, _ = case
    reviewed_turn(case, "1", "返程改到清晨。", [
        dict(BELIEF, subject="返程", aspect="时间", content="返程改到清晨。")])
    store = service.short_term
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    agent.short_term_memory = store
    space = CognitiveSpace()
    key = space.begin_chat(agent).key
    assert space.begin_review(*key, []).commit([dict(activity="new", focus="核对出发时刻")])
    # Neither a name nor a reference. Only the focus search knows this row.
    hit = dict(store.get_active(1), semantic_match=.91)
    with patch.object(store, "recall", side_effect=lambda q, **kw: [hit] if q == "核对出发时刻" else []):
        text = build_context(agent, "然后呢？", self_image=SelfImage(),
                             cognition=space.begin_chat(agent))[0]["content"]
    assert text.count("返程改到清晨。") == 1 and "此前思路补充" in text
    assert [m["id"] for m in agent.current_memory_references] == ["m0:1"]


def test_foreground_is_separately_ranked_without_counting_a_second_visit(case):
    _, service, _ = case
    long = service.long_term
    long._get_lance_table = Mock()
    long._get_narrative_lance_table = Mock()
    long.search_narratives = Mock(return_value=[])
    long._embed_batch.side_effect = lambda texts, **kw: [[i] for i, _ in enumerate(texts)]
    long.recall.side_effect = lambda q, **kw: [dict(query=q, **kw)]
    args = dict(user_id="alice", user_input="还有吗", attention_query="平静，等待中")
    found = _semantic_memory_channels(long, focus_query="复查船期", **args)
    long._embed_batch.assert_called_once_with(["还有吗", "复查船期"], source="memory.window.recall")
    assert found["query_vector"] == found["user"][0]["_query_vector"] == [0]
    assert found["focus_vector"] == found["focus"][0]["_query_vector"] == [1]
    assert found["focus"][0]["record_access"] is False
    assert long.recall.call_count == 2
    long.recall.reset_mock()
    same = _semantic_memory_channels(long, focus_query="还有吗", **args)
    assert same["focus"] == same["user"] and long.recall.call_count == 1


@patch("xiaomei_brain.consciousness.context_pipeline.render_execution_context", return_value="执行区")
def test_direct_read_without_review_opens_authorized_evidence_only(_execution, case):
    _, service, _ = case
    reviewed_turn(case, "1", "茶室从二楼进入。", [
        dict(BELIEF, subject="茶室", aspect="入口", content="茶室从二楼进入。")])
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    agent.short_term_memory = service.short_term
    now = 0
    space = CognitiveSpace(clock=lambda: now)
    _consult(space, agent, "msg:1")
    current = space.begin_chat(agent)
    assert current.recall_cue("alice", "a") == ("", ("msg:1",))
    assert current.recall_cue("bob", "a") == current.recall_cue("alice", "b") == ("", ())

    def prompt(before):
        with patch.object(service.short_term, "recall", return_value=[]):
            return build_context(agent, "嗯", user_message_id=before, self_image=SelfImage(),
                                 cognition=space.begin_chat(agent))[0]["content"]

    assert "茶室从二楼进入。" not in prompt(1)
    assert "茶室从二楼进入。" in prompt(3)
    now = 301
    assert "茶室从二楼进入。" not in prompt(4)


def test_speculative_long_term_query_does_not_change_access_history(case):
    _, service, _ = case
    long = service.long_term
    mid = long.store("渡船改期", user_id="alice", mem_type="common")
    del long.recall  # Use the real long-term implementation instead of the fixture's stub.
    table = Mock()
    long._get_lance_table = Mock(return_value=table)
    table.search.return_value.metric.return_value.where.return_value.limit.return_value.to_list.return_value = [
        {"id": mid, "_distance": .1}]

    def history():
        return tuple(long._get_conn().execute(
            "SELECT access_count, last_accessed FROM memories WHERE id=?", (mid,)).fetchone())

    initial = history()
    args = dict(user_id="alice", mem_type="common", _query_vector=[1., 0.])
    assert long.recall("行程", record_access=False, **args)[0]["id"] == mid
    assert history() == initial
    table.search.side_effect = RuntimeError("vector offline")
    assert long.recall("渡船", record_access=False, **args)[0]["id"] == mid
    assert history() == initial
    assert long.recall("渡船", **args)[0]["id"] == mid
    assert history()[0] == initial[0] + 1


def test_previous_input_needs_a_finished_turn_and_a_current_match(case):
    _, service, _ = case
    store = service.short_term
    for tid, aspect, fact in (("1", "路线", "东游走河边。"), ("2", "时间", "东游周三出发。")):
        reviewed_turn(case, tid, fact, [dict(BELIEF, subject="东游", aspect=aspect, content=fact)])
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    now = 0
    space = CognitiveSpace(clock=lambda: now)
    previous = space.begin_chat(agent).attend("alice", "a", "东游走河边。", 1)

    def hits(question="周三出发"):
        current = space.begin_chat(agent).attend("alice", "a", question, 6)
        seed = store.get_active(2)
        rows, _ = store.complete_window([seed], [], current.query, person_id="alice", session_id="a",
                                        before_id=6, chat=True, attention=current, clues=[])
        return [m["id"] for m in rows]

    assert hits() == [2]
    previous.finish()
    assert previous.commit()
    assert hits() == [1, 2]
    assert hits("无关话题") == []
    now = 301
    assert hits() == [2]


def test_attention_can_open_a_different_branch_without_widening_the_graph(case):
    db, service, _ = case
    venues = ("秋园", "凉亭", "东湖", "溪谷", "山坡")
    for i, name in enumerate(venues):
        link, fact = f"写生班去{name}。", f"{name}在第{i}区。"
        reviewed_turn(case, str(i), link + fact, [
            dict(BELIEF, subject="写生班", aspect="地点", related_subject=name, content=link),
            dict(BELIEF, subject=name, aspect="位置", content=fact)])
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    space = CognitiveSpace()

    def branches(chat=True):
        current = space.begin_chat(agent).attend("alice", "a", "写生班")
        rows, _ = service.short_term.complete_window(
            [], [], current.query, person_id="alice", session_id="a", before_id=12,
            chat=chat, attention=current, clues=[])
        return {m["subject"] for m in rows if m["aspect"] == "位置"}

    baseline = branches()
    assert len(baseline) == 4
    fifth, = set(venues) - baseline
    sid, = subjects.subject_ids(db._get_conn(), ALICE, fifth)
    previous = space.begin_chat(agent)
    previous.observations.tool("history_search", '{"messages":[{}]}', 11, subject_ref=f"s:{sid}")
    previous.finish()
    assert previous.commit()
    changed = branches()
    assert len(changed) == 4 and fifth in changed
    assert branches(chat=False) == baseline


def test_thread_handles_are_scoped_and_inactive_threads_are_not_expanded():
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    space = CognitiveSpace()
    chat = space.begin_chat(agent)
    refs = ["s:1", "m0:2"]
    review = space.begin_review(*chat.key, refs)
    assert review.commit([dict(activity="new", focus="摄影", refs=["m0:2"]),
                          dict(activity="new", focus="展览", refs=refs + ["s:99"])])
    current = space.begin_chat(agent)
    hit = dict(id=3, nature="belief", subjects=[{"id": "s:1"}], scope_type="person",
               scope_id="alice", _root_candidate=True)
    assert current.recall_refs("alice", "a", recent=[hit]) == {2: tuple(refs)}
    assert not current.recall_refs("bob", "a", recent=[hit])
    assert not current.recall_refs("alice", "b", recent=[hit])
    assert not chat.recall_refs(*chat.key, recent=[hit])
    assert space.begin_review(*chat.key, []).commit([dict(activity="pause")])
    assert not space.begin_chat(agent).recall_refs(*chat.key, recent=[hit])
    assert space.begin_review(*chat.key, []).commit([dict(activity=1)])
    direct = dict(hit, id=2, subjects=[], semantic_match=.85)
    assert not space.begin_chat(agent).recall_refs(*chat.key, recent=[direct])
    assert space.begin_review(*chat.key, []).commit([dict(activity=1, done=True)])
    assert not space.begin_chat(agent).recall_refs(*chat.key, recent=[direct])


@patch("xiaomei_brain.consciousness.context_pipeline.render_execution_context", return_value="")
def test_turn_reopens_background_without_changing_review_focus(_execution, case):
    _, service, _ = case
    for tid, subject, fact in (("1", "翠苑", "翠苑入口在西侧。"), ("2", "合兴", "合兴从南门进。")):
        reviewed_turn(case, tid, fact, [dict(BELIEF, subject=subject, aspect="入口", content=fact)])
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    agent.short_term_memory = service.short_term
    space = CognitiveSpace()
    key = space.begin_chat(agent).key
    assert space.begin_review(*key, ["m0:1", "m0:2"]).commit([
        dict(activity="new", focus="留意老宅入口", refs=["m0:1"]),
        dict(activity="new", focus="留意会馆入口", refs=["m0:2"]),
    ])

    def project(change, query="接着看"):
        assert space.begin_review(*key, []).commit([change])
        messages = build_context(agent, query, self_image=SelfImage(), cognition=space.begin_chat(agent))
        return messages[0]["content"]

    # Same uninformative input and same two weak seeds. Only the independent
    # foreground may open its own record; the background remains a pointer.
    for change in (dict(activity=1), dict(activity=2), dict(activity="pause")):
        text = project(change)
        assert text.count("翠苑入口在西侧") == int(change["activity"] == 1)
        assert text.count("合兴从南门进") == int(change["activity"] == 2)
        assert "s:1 翠苑" in text and "s:2 合兴" in text
        assert ("此前思路补充" in text) == (change["activity"] != "pause")
        both = project(change, "翠苑、合兴怎么进？")
        assert both.count("翠苑入口在西侧") == both.count("合兴从南门进") == 1

    # The named subject is unrelated to either direction.
    reviewed_turn(case, "3", "花展在周日。", [
        dict(BELIEF, subject="花展", aspect="日期", content="花展在周日。")])
    query = "花展在什么时候？"
    first = project(dict(activity=1), query)
    other = project(dict(activity=2), query)
    paused = project(dict(activity="pause"), query)
    for text in (first, other, paused):
        assert "翠苑入口在西侧" not in text and "合兴从南门进" not in text
        assert "此前思路补充" not in text and "花展在周日" in text
    assert "留意老宅入口" in first and "留意会馆入口" in other
    assert "留意老宅入口" not in paused and "留意会馆入口" not in paused

    # Add a second handle to the background and revisit only its first one.
    assert space.begin_review(*key, ["m0:3"]).commit([
        dict(activity=1, refs=["m0:1", "m0:3"]), dict(activity=2)])
    turn_now = space.begin_chat(agent)
    text = build_context(agent, "翠苑怎么进？", self_image=SelfImage(), cognition=turn_now)[0]["content"]
    assert "留意老宅入口" in text and "留意会馆入口" not in text
    assert "花展在周日" in text and "此前思路补充" in text
    turn_now.finish()
    assert turn_now.commit()
    following = space.begin_chat(agent)
    assert following.previous.current.id == 2
    assert not following.recall_refs(*key, recent=[], permanent=[])
    assert "留意老宅入口" in following.prompt([]) and "留意会馆入口" not in following.prompt([])
    following.finish()
    assert following.commit()
    assert "留意会馆入口" in space.begin_chat(agent).prompt([])


def test_shared_neighbour_keeps_current_evidence_and_explicit_search(case):
    _, service, _ = case
    for tid, venue, aspect, detail in (("1", "夏展", "无障碍", "林安会准备坡道。"),
                                      ("2", "秋游", "路线", "林安决定走西山线。")):
        edge = f"{venue}由林安负责。"
        reviewed_turn(case, tid, edge + detail, [
            dict(BELIEF, subject=venue, aspect="负责人", related_subject="林安", content=edge),
            dict(BELIEF, subject="林安", aspect=aspect, content=detail)])
    store = service.short_term
    clues = []

    def project(query, chat=True):
        recent, _ = store.complete_window(
            [], [], query, person_id="alice", session_id="a", before_id=5, clues=clues, chat=chat)
        return {m["content"] for m in recent}

    assert project("夏展") == {"夏展由林安负责。", "林安会准备坡道。"}
    assert [(m["aspect"], m["directory_ref"]) for m in clues if m.get("directory_only")] == [
        ("路线", "s:2")]
    assert "林安决定走西山线。" in project("夏展", chat=False)
    assert project("林安") == {"夏展由林安负责。", "林安会准备坡道。", "秋游由林安负责。", "林安决定走西山线。"}


def test_weak_hit_does_not_open_whole_branch_or_hide_independent_hits(case):
    _, service, _ = case
    store = service.short_term
    reviewed_turn(case, "1", "夏展九点开始，入口朝北。", [
        dict(BELIEF, subject="夏展", aspect="时间", content="夏展九点开始。"),
        dict(BELIEF, subject="夏展", aspect="入口", content="夏展入口朝北。")])
    seed = dict(store.get_active(1), semantic_match=.58, text_match=0)
    clues = []

    def project(hit, chat=True):
        short, _ = store.complete_window([hit], [], "继续", person_id="alice", clues=clues, chat=chat)
        return {m["id"] for m in short}

    assert project(seed) == set()
    assert [(m["id"], m["directory_only"]) for m in clues] == [(1, True)]
    assert project(dict(seed, text_match=.4)) == {1}
    assert project(dict(seed, semantic_match=.83)) == {1, 2}
    assert project(seed, chat=False) == {1, 2}


def test_turn_ignores_neighbours_shared_handles_and_conflicting_hits():
    space = CognitiveSpace()
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    key = space.begin_chat(agent).key
    assert space.begin_review(*key, ["s:1", "m0:2", "m1:2"]).commit([
        dict(activity="new", focus="甲", refs=["s:1", "m0:2"]),
        dict(activity="new", focus="乙", refs=["s:1", "m1:2"])])
    hit = dict(id=2, nature="belief", subjects=[{"id": "s:1"}], scope_type="person",
               scope_id="alice", semantic_match=.86)
    turn_now = space.begin_chat(agent)
    for indirect in (dict(hit, id=7), dict(hit, via_relation="s:1"),
                     dict(hit, scope_id="bob"), dict(hit, window_notice="ambiguous")):
        assert not turn_now.recall_refs(*key, recent=[indirect])
    assert not turn_now.recall_refs(*key, recent=[hit], permanent=[hit])
    assert turn_now.recall_refs(*key, permanent=[hit]) == {2: ("s:1", "m1:2")}
    assert turn_now.recall_refs(*key, recent=[hit]) == {1: ("s:1", "m0:2")}


@patch("xiaomei_brain.consciousness.context_pipeline.render_execution_context", return_value="")
def test_same_chat_input_only_reviewed_handles_supply_extra_facts(_execution, case):
    db, service, _ = case
    reviewed_turn(case, "1", "夏展17点闭馆。", [
        dict(BELIEF, subject="夏展", aspect="时间", content="夏展17点闭馆。")])
    reviewed_turn(case, "2", "冬展入场凭证待定。", [
        dict(BELIEF, subject="冬展", aspect="凭证", state="pending", content="冬展入场凭证待定。")])
    winter, = subjects.subject_ids(db._get_conn(), ALICE, "冬展")

    def prompt(refs):
        agent = _make_mock_agent(user_id="alice", session_id="a")
        agent.memory_scope_id = "alice"
        agent.short_term_memory = service.short_term
        space = CognitiveSpace()
        chat = space.begin_chat(agent)
        assert space.begin_review(*chat.key, refs).commit([
            dict(activity="new", focus="核对两场安排", refs=refs)])
        with patch("xiaomei_brain.consciousness.memory_window.observe") as trace:
            messages = build_context(agent, "夏展几点关门？", self_image=SelfImage(),
                                     cognition=space.begin_chat(agent))
        added = [m["id"] for call in trace.call_args_list if call.args[1:] == ("thread",)
                 for m in call.args[0]]
        assert added == ([2] if refs else [])
        assert not any(m["role"] == "assistant" for m in messages)
        return messages[0]["content"], [r["id"] for r in agent.current_memory_references]

    base, primary = prompt([])
    enhanced, shown = prompt([f"s:{winter}", "m0:1"])
    assert "核对两场安排" in base and "核对两场安排" in enhanced
    assert "冬展入场凭证待定" not in base and "此前思路补充" not in base
    assert enhanced.index("夏展17点闭馆") < enhanced.index("冬展入场凭证待定")
    assert "两路召回" in enhanced and enhanced.count("夏展17点闭馆") == 1
    assert "思路 1 · 尚待核实" in enhanced and enhanced.count("冬展入场凭证待定") == 1
    assert primary == ["m0:1"] and shown == ["m0:1", "m0:2"]


def test_reviewed_handle_follows_promotion_and_correction_but_not_same_number(case):
    db, service, _ = case
    store = service.short_term
    args = dict(source="turn_batch_review", user_id="alice", session_id="a")
    turn(db, "1", "船票待确认。")
    service.form_actions([dict(EVENT, content="提到船票。"),
                          dict(BELIEF, content="船票待确认。", state="pending",
                               importance=.95, supported_by=["e1"])], turn_id="1", **args)
    assert service.consolidate_for_dream()["created"] == 1

    def recall(*refs):
        return store.recall_threads({1: refs}, person_id="alice", query="后来呢")

    first, = recall("m0:2")
    assert (first["memory_layer"], first["id"], first["state"]) == ("long_term", 1, "pending")
    turn(db, "2", "船票已出票。")
    service.form_actions([dict(BELIEF, content="船票已出票。")], turn_id="2", **args)
    assert review_changes(case, [dict(old="m1:1", new="m0:3", relation="supersedes")]).updated == 1
    for ref in ("m0:1", "m0:2", "m1:1"):
        current, = recall(ref)
        assert (current["memory_layer"], current["id"], current["content"]) == (
            "short_term", 3, "船票已出票。")
    assert not recall("m1:3", "source:1", "m0:2x")
    db._get_conn().execute("UPDATE memories0 SET valid_until=1 WHERE id=3")
    db._get_conn().commit()
    assert not recall("m0:1", "m0:2", "m1:1", "m0:3")


def test_scoped_handles_cannot_pull_in_another_person_or_group(case):
    db, service, _ = case
    for sid, person in (("b", "bob"), ("g", "alice")):
        turn(db, sid, "另一个范围的通知。", sid, person)
        service.form_actions([BELIEF], source="turn_batch_review", user_id=person,
                             session_id=sid, turn_id=sid)
    refs = {1: ("s:1", "s:2", "m0:1", "m0:2")}

    def visible(owner):
        return [m["id"] for m in service.short_term.recall_threads(refs, person_id=owner, query="继续")]

    assert visible("alice") == []
    assert visible("bob") == [1]
    assert visible("conversation:room") == [2]
    assert not service.short_term.recall_focus(
        refs[1], [], [], person_id="alice", query="", session_id="a", turn_id="", before_id=12)


def test_foreground_text_opens_only_its_named_object_even_without_search_seeds(case):
    _, service, _ = case
    for tid, subject, fact in (("1", "渡轮", "渡轮从南岸出发。"), ("2", "索道", "索道从北岸出发。")):
        reviewed_turn(case, tid, fact, [dict(BELIEF, subject=subject, aspect="起点", content=fact)])

    def search(name):
        rows = service.short_term.recall_focus((), [], [], query=name, person_id="alice",
                                               session_id="a", turn_id="", before_id=7)
        return [m["content"] for m in rows]

    assert search("留意渡轮") == ["渡轮从南岸出发。"]
    assert search("留意索道") == ["索道从北岸出发。"]


def test_joint_window_uses_one_budget_and_keeps_overflow_handles():
    from xiaomei_brain.memory.recall import rank_chat_memories

    def fact(i):
        return dict(id=i, memory_uid=str(i), memory_layer="short_term", content=f"记录{i}。" * 18,
                    nature="belief", scope_type="person", scope_id="alice", created_at=1)

    primary = [fact(1), fact(2)]
    primary[0]["origin_ref"] = "msg:12"
    primary[0]["discovered_via"] = "共同证据"
    focused = [dict(fact(i), thread_id=1, focus_origin="s:2") for i in (1, 3, 4, 5, 6, 7, 8)]
    scores = {1: (.83, .79), 2: (.26, .1), 8: (.24, .93)}
    extra = rank_chat_memories(primary, focused, query="去哪里", focus="车站",
                               semantic=lambda m: scores.get(m["id"], (.1, .2)))
    mem = SimpleNamespace(short_term_memories=primary, recall_clues=extra)
    shown = []
    text = "\n".join(_render_memory_view(SimpleNamespace(memory=mem), budget=535, shown=shown))
    assert [m["id"] for m in shown] == [1, 8]
    assert text.count("[m0:1]") == 1 and "共同证据 msg:12" in text and "关注线索：s:2" in text
    assert "两路召回" in text and "未展开（memory_evidence）：m0:2" in text
    assert estimate_tokens(text) <= 535


def test_joint_rank_distinguishes_tiers_and_keeps_only_a_directory_for_indirect_facets(case):
    _, service, _ = case
    recent = dict(id=1, memory_uid="recent", memory_layer="short_term", scope_type="person",
                  scope_id="alice", content="北门施工", nature="belief", created_at=1, aspect="入口", subject="展厅")
    older = dict(recent, memory_uid="older", memory_layer="long_term", content="南门可通行")
    other = dict(older, id=2, memory_uid="other", focus_indirect=True, thread_id=1, content="已订场地",
                 aspect="预定", subjects=[dict(id="s:2", name="展厅", role="primary")])
    extra = service.short_term.rank_chat_memories(
        [recent, older], [dict(older, thread_id=1, focus_origin="m1:1"), other],
        query="如何进入", focus="核对路线", channels={"focus": [dict(older, semantic_match=.94)]}, seeds=[])
    assert extra == [other] and other["directory_only"]
    assert older["joint_hit"] and "joint_hit" not in recent
    mem = SimpleNamespace(short_term_memories=[recent], important_memories=[older], recall_clues=extra)
    shown = []
    text = "\n".join(_render_memory_view(SimpleNamespace(memory=mem), shown=shown))
    assert [m["memory_uid"] for m in shown] == ["older", "recent"]
    assert "[m0:1]" in text and "[m1:1]" in text and "已订场地" not in text
    assert "s:2 展厅" in text and "预定" in text


def test_oversized_focus_does_not_block_other_rows_and_respects_layer_switches():
    primary = dict(id=3, memory_uid="first", content="本次问题的答复", nature="belief",
                   scope_type="person", scope_id="alice", created_at=1)
    related = dict(primary, thread_id=2, memory_layer="long_term", basis="inferred",
                   content="此前的一个判断", memory_uid="second")
    mem = SimpleNamespace(short_term_memories=[primary], recall_clues=[])
    si = SimpleNamespace(memory=mem)
    baseline = _render_memory_view(si, budget=280)
    mem.recall_clues = [dict(related, content="旧材料" * 200)]
    shown = []
    tight = "\n".join(_render_memory_view(si, budget=280, shown=shown))
    assert [m["memory_uid"] for m in shown] == ["first"]
    assert "本次问题的答复" in tight and estimate_tokens(tight) <= 280
    assert _render_memory_view(si, long=False, budget=280)[1:-1] == baseline[1:-1]
    mem.recall_clues = [related, dict(related, thread_id=1)]
    text = "\n".join(_render_memory_view(si))
    assert text.count("此前的一个判断") == 1 and "推断" in text
    assert text.index("[m0:3]") < text.index("[m1:3]")
