"""Same question and storage, with or without a prior line of thought."""

from types import SimpleNamespace
from unittest.mock import patch

from tests.test_integration_context_assembly import _make_mock_agent
from tests.test_memory_evolution import ALICE, BELIEF, EVENT, case, reviewed_turn, review_changes, turn
from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.cognition import CognitiveSpace
from xiaomei_brain.consciousness.context_pipeline import build_context
from xiaomei_brain.consciousness.self_image_proxy import SelfImage
from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
from xiaomei_brain.memory import subjects


def test_thread_handles_are_scoped_and_inactive_threads_are_not_expanded():
    agent = _make_mock_agent(user_id="alice", session_id="a")
    agent.memory_scope_id = "alice"
    space = CognitiveSpace()
    chat = space.begin_chat(agent)
    refs = ["s:1", "m0:2"]
    review = space.begin_review(*chat.key, refs)
    assert review.commit([dict(activity="new", focus="展览", refs=refs + ["s:99"]),
                          dict(activity="new", focus="摄影", refs=["m0:2"], done=True)])
    current = space.begin_chat(agent)
    assert current.recall_refs("alice", "a") == {1: tuple(refs)}
    assert not current.recall_refs("bob", "a")
    assert not current.recall_refs("alice", "b")
    assert not chat.recall_refs(*chat.key)
    assert space.begin_review(*chat.key, []).commit([dict(activity="pause")])
    assert not space.begin_chat(agent).recall_refs(*chat.key)
    assert space.begin_review(*chat.key, []).commit([dict(activity=2, done=False)])
    assert list(space.begin_chat(agent).recall_refs(*chat.key)) == [2, 1]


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
    assert enhanced.index("夏展17点闭馆") < enhanced.index("【此前思路补充】")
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


def test_primary_rows_keep_their_budget_and_thread_rows_respect_layer_switches():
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
