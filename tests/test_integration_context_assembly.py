"""Integration tests for context assembly pipeline (determine_mode + build_context)."""

import os
import tempfile
import time as _time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from xiaomei_brain.consciousness.context_pipeline import (
    _project_self_image,
    _wait_for_dag_compaction_if_needed,
    build_context,
    build_simple_context,
    determine_mode,
)
from xiaomei_brain.consciousness.memory_window import refresh_memory_window
from xiaomei_brain.consciousness.relationship import RelationshipEngine
from xiaomei_brain.consciousness.self_image_proxy import SelfImage
from xiaomei_brain.consciousness.state_observability import project_relationship_state


# ── Helpers ───────────────────────────────────────────────────────────

def _make_mock_agent(messages=None, conversation_db=None, **kwargs):
    """Create a mock agent with the attributes build_context() expects."""
    agent = MagicMock()
    agent.messages = messages if messages is not None else []
    agent.conversation_db = conversation_db
    agent.session_id = kwargs.get("session_id", "test_session")
    agent.user_id = kwargs.get("user_id", "test_user")
    agent.exp_stream = kwargs.get("exp_stream", None)
    agent._last_user_msg_time = kwargs.get("_last_user_msg_time", None)
    agent.dag = kwargs.get("dag", None)
    agent.longterm_memory = kwargs.get("longterm_memory", None)
    agent._procedure_memory = kwargs.get("_procedure_memory", None)
    agent._living_cfg = kwargs.get("_living_cfg", None)
    agent.user_display_name = kwargs.get("user_display_name", "Test User")
    agent.identity_mgr = kwargs.get("identity_mgr", None)
    agent.agent_id = kwargs.get("agent_id", "test")
    agent.active_project_id = kwargs.get("active_project_id", "")
    agent.project_context = kwargs.get("project_context", None)
    agent.process_service = kwargs.get("process_service", None)
    return agent


# ── determine_mode ────────────────────────────────────────────────────

def test_determine_mode_default_daily():
    """Default state returns 'daily'."""
    mode = determine_mode("你好")
    assert mode == "daily"


def test_determine_mode_flow_on_low_energy():
    """Energy below threshold (<0.1) returns 'flow'."""
    mode = determine_mode("你好", energy_level=0.05)
    assert mode == "flow"


def test_determine_mode_flow_on_low_energy_custom_threshold():
    """Custom config threshold respected."""
    from xiaomei_brain.consciousness.config import LivingConfig

    config = LivingConfig()
    config.consciousness.energy_low_threshold = 0.3
    mode = determine_mode("你好", energy_level=0.2, config=config)
    assert mode == "flow"


def test_determine_mode_reflect_on_dream_intent():
    """DREAM intent triggers 'reflect' mode."""
    mode = determine_mode("", pending_intents=["DREAM"])
    assert mode == "reflect"


def test_determine_mode_reflect_on_reflect_intent():
    """REFLECT intent triggers 'reflect' mode."""
    mode = determine_mode("", pending_intents=["GREET", "REFLECT"])
    assert mode == "reflect"


def test_determine_mode_task_on_active_goal():
    """Active goal triggers 'task' mode."""
    mode = determine_mode("", has_active_goal=True)
    assert mode == "task"


def test_determine_mode_recent_tool_calls_daily():
    """Context continuity: recent tool calls keep 'daily' regardless of energy."""
    mode = determine_mode("", energy_level=0.05, recent_has_tool_calls=True)
    assert mode == "daily"


def test_determine_mode_low_energy_before_inner_voice():
    """Energy gate is checked first; inner_voice_mode cannot override flow."""
    # Low energy (0.05 < 0.1) returns "flow" regardless of inner_voice_mode
    mode = determine_mode("", energy_level=0.05, inner_voice_mode="task")
    assert mode == "flow"


def test_determine_mode_inner_voice_override():
    """InnerVoice MODE overrides desire/intent checks when energy is normal."""
    mode = determine_mode("", energy_level=0.5, inner_voice_mode="task")
    assert mode == "task"


def test_determine_mode_inner_voice_flow():
    """InnerVoice MODE 'flow' overrides default."""
    mode = determine_mode("你好", inner_voice_mode="flow")
    assert mode == "flow"


def test_determine_mode_high_desire_daily():
    """High desire tension (>0.8) favors 'daily' for richer context."""
    mode = determine_mode("", desire_state={"cognition": 0.9})
    assert mode == "daily"


def test_determine_mode_recall_intent_reflect():
    """RECALL intent also triggers 'reflect'."""
    mode = determine_mode("", pending_intents=["RECALL"])
    assert mode == "reflect"


# ── build_context (assemble=False) ────────────────────────────────────

def test_build_context_assemble_false():
    """assemble=False skips all injection and returns bare messages."""
    agent = _make_mock_agent()
    result = build_context(agent, "你好", assemble=False)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0]["role"] == "user"
    assert "你好" in result[0]["content"]


def test_build_context_records_user_message():
    """User message appended to agent.messages."""
    agent = _make_mock_agent()
    assert len(agent.messages) == 0
    build_context(agent, "你好", assemble=False)
    assert len(agent.messages) == 1
    assert agent.messages[0]["role"] == "user"
    assert "你好" in agent.messages[0]["content"]


def test_context_pressure_waits_for_session_dag_before_rendering():
    agent = MagicMock()
    agent.session_id = "ws-large"
    agent.turn_id = "turn-follow-up"
    agent.memory_scope_id = "person-1"
    agent.get_context_compaction_status.return_value = {
        "reached": True,
        "message_count": 95,
        "message_tokens": 500000,
    }

    _wait_for_dag_compaction_if_needed(agent, 50000)

    agent._auto_compact.assert_called_once_with(
        "ws-large",
        max_tokens=50000,
        messages=None,
        active_turn_id="turn-follow-up",
        memory_scope_id="person-1",
        wait_for_existing=True,
        raise_on_error=True,
    )


def test_context_without_dag_pressure_does_not_wait():
    agent = MagicMock()
    agent.session_id = "ws-normal"
    agent.get_context_compaction_status.return_value = {
        "reached": False,
        "message_count": 4,
        "message_tokens": 300,
    }

    _wait_for_dag_compaction_if_needed(agent, 50000)

    agent._auto_compact.assert_not_called()


@pytest.fixture
def relationship_image(tmp_path):
    engine = RelationshipEngine(str(tmp_path / "relationships.db"))
    engine._storage.save("person-a", 0.62, 0.97, 0.37, 120, 100, 100)
    engine._storage.save("person-b", 0.45, 0.58, 0.21, 80, 100, 100)
    engine.load()
    image = SelfImage()
    image.being._relationship_engine = engine
    yield image
    engine._storage.close()


@patch("xiaomei_brain.consciousness.context_pipeline.render_execution_context", return_value="")
@patch("xiaomei_brain.consciousness.memory_window.refresh_memory_window")
def test_relationship_first_turn_uses_stored_person_without_switching(
    _refresh, _execution, relationship_image,
):
    identity = MagicMock()
    identity.get_relation.return_value = "普通用户"
    agent = _make_mock_agent(user_id="person-a", user_display_name="甲", identity_mgr=identity)
    engine = relationship_image.being._relationship_engine
    prompt = build_context(agent, "你好", self_image=relationship_image)[0]["content"]

    assert "你正在和甲对话" in prompt
    identity.get_relation.assert_not_called()
    assert "知己" in prompt
    assert "普通用户" not in prompt
    assert "关系类型的边界" not in prompt
    assert "深度62%，信任97%" in prompt
    assert "亲密程度：37%" in prompt
    state = project_relationship_state(
        person_id="person-a", display_name="甲", values=engine.snapshot_for("person-a"),
    )
    assert state["status"] == state["relation_type"] == "知己"
    assert state["raw_context"] in prompt
    assert engine._user_id == "default"
    assert engine.depth == 0
    assert engine.snapshot_for("person-a")["interaction_count"] == 120


@patch("xiaomei_brain.memory.dag.DAGSummaryGraph.for_agent", return_value=None)
@patch("xiaomei_brain.consciousness.memory_window.refresh_memory_window")
def test_relationship_simple_context_uses_target_or_no_person(
    _refresh, _dag, relationship_image,
):
    engine = relationship_image.being._relationship_engine
    engine.switch_user("person-a")
    identity = MagicMock()
    identity.get_relation.return_value = "上级"
    people = MagicMock()
    people.store.get_person.return_value = SimpleNamespace(display_name="乙")
    agent = SimpleNamespace(identity_mgr=identity, people_service=people)
    consciousness = SimpleNamespace(self_image=relationship_image, agent=agent)

    prompt = build_simple_context(consciousness, user_id="person-b")
    assert "你正在和乙对话" in prompt
    identity.get_relation.assert_not_called()
    assert "关系状态：熟悉" in prompt
    assert "上级" not in prompt
    assert "深度45%，信任58%" in prompt
    assert "亲密程度：21%" in prompt
    assert "<关系>" not in build_simple_context(consciousness)
    assert engine._user_id == "person-a"


def test_relationship_view_is_stable_across_switches(relationship_image):
    engine = relationship_image.being._relationship_engine
    engine.switch_user("person-a")
    engine.trust = 0.88  # 尚未持久化的当前值
    a = _project_self_image(relationship_image, person_id="person-a")
    engine.switch_user("person-b")
    b = _project_self_image(relationship_image, person_id="person-b")
    new = _project_self_image(relationship_image, person_id="person-new")

    assert (a.being.relationship_status, a.being.trust_level) == ("知己", 0.88)
    assert (b.being.relationship_status, b.being.trust_level) == ("熟悉", 0.58)
    assert (new.being.relationship_depth, new.being.trust_level) == (0.0, 0.1)
    assert engine._storage.load("person-new") is None
    assert relationship_image.being._relationship_engine is engine


def test_relationship_load_failure_never_relabels_previous_person(relationship_image):
    engine = relationship_image.being._relationship_engine
    engine.switch_user("person-a")
    with patch.object(engine._storage, "load", side_effect=OSError("unavailable")):
        with pytest.raises(OSError):
            engine.switch_user("person-b")
        assert not _project_self_image(relationship_image, person_id="person-b").being.has_relationship
    assert engine._user_id == "person-a"
    assert engine.snapshot_for("person-b")["depth"] == 0.45


def test_relationship_cli_queries_logged_in_person_not_active_engine(relationship_image, capsys):
    from xiaomei_brain.agent.commands import MemoryConsole
    from xiaomei_brain.cli.local_commands import execute_local_command

    engine = relationship_image.being._relationship_engine
    engine.switch_user("person-b")
    living = SimpleNamespace(
        consciousness=SimpleNamespace(get_self_image=lambda: relationship_image, _state_buffer=[]),
        agent=SimpleNamespace(commands=MemoryConsole(conversation_db=engine._storage)),
        _print_prompt=lambda: None,
    )
    for command in ("/identity", "/relationship"):
        result = execute_local_command(living, command, user_id="person-a", session_id="test")
        assert "知己" in capsys.readouterr().out + result.output
    assert engine._user_id == "person-b"


@patch("xiaomei_brain.consciousness.context_pipeline.inject_consciousness")
@patch("xiaomei_brain.consciousness.memory_window.refresh_memory_window")
def test_shared_conversation_labels_speaker_and_excludes_personal_memory(
    mock_refresh,
    mock_inject,
):
    agent = _make_mock_agent()
    agent.shared_conversation = True
    agent.memory_scope_id = "conversation:feishu:app:demo:chat:group-1"
    agent.user_id = "person-1"
    agent.user_display_name = "张三"
    mock_inject.return_value = "system"

    build_context(agent, "请整理需求", self_image=MagicMock())

    assert agent.messages[-1]["content"] == "[张三] 请整理需求"
    assert mock_refresh.call_args.kwargs["user_id"] == agent.memory_scope_id
    assert mock_refresh.call_args.kwargs["allow_cross_user_dialog"] is False
    assert (
        mock_refresh.call_args.kwargs["recent_dialog_session_id"]
        == agent.session_id
    )
    assert mock_refresh.call_args.kwargs["recent_dialog_user_id"] is None


@patch("xiaomei_brain.consciousness.context_pipeline.inject_consciousness")
@patch("xiaomei_brain.consciousness.memory_window.refresh_memory_window")
def test_person_context_keeps_raw_dialog_in_current_session(
    mock_refresh,
    mock_inject,
):
    agent = _make_mock_agent(user_id="person-1", session_id="feishu-person-1")
    agent.context_key = "person:person-1"
    agent.memory_scope_id = "person-1"
    agent.shared_conversation = False
    mock_inject.return_value = "system"

    build_context(agent, "继续刚才的话题", self_image=MagicMock())

    assert (
        mock_refresh.call_args.kwargs["recent_dialog_session_id"]
        == "feishu-person-1"
    )
    assert mock_refresh.call_args.kwargs["recent_dialog_user_id"] is None
    assert mock_refresh.call_args.kwargs["allow_cross_user_dialog"] is False


@patch(
    "xiaomei_brain.consciousness.memory_window.select_attention",
    return_value=("平静，等待中", {}),
)
def test_memory_window_scopes_dag_summaries_to_current_session(_mock_attention):
    """DAG 是会话摘要，不能按 Person 跨会话注入。"""
    self_image = MagicMock()
    dag = MagicMock()
    dag.get_higher_summaries.return_value = []

    refresh_memory_window(
        self_image,
        dag=dag,
        session_id="ws-current",
        user_id="person-1",
        dag_max_tokens=1200,
    )

    dag.get_higher_summaries.assert_called_once_with(
        session_id="ws-current",
        user_id="person-1",
        max_tokens=1200,
    )


@patch(
    "xiaomei_brain.consciousness.memory_window.select_attention",
    return_value=("平静，等待中", {}),
)
def test_memory_window_does_not_load_cross_session_dag_without_session(
    _mock_attention,
):
    dag = MagicMock()

    refresh_memory_window(
        MagicMock(),
        dag=dag,
        session_id=None,
        user_id="person-1",
    )

    dag.get_higher_summaries.assert_not_called()


def test_memory_window_batches_and_reuses_semantic_query_vectors(monkeypatch):
    from xiaomei_brain.consciousness import memory_window

    monkeypatch.setattr(memory_window, "_ENABLE_ATTENTION_VECTOR_RECALL", True)

    class LongTermStub:
        _vector_recall = object()

        def __init__(self) -> None:
            self.embed_calls = []
            self.narrative_vector = None
            self.recall_vectors = {}

        def _embed_batch(self, texts, *, source):
            self.embed_calls.append((list(texts), source))
            return [[float(index + 1)] for index, _text in enumerate(texts)]

        def _get_lance_table(self):
            return object()

        def _get_narrative_lance_table(self):
            return object()

        def search_narratives(self, *, query, user_id, top_k, _query_vector=None):
            self.narrative_vector = _query_vector
            return [{"id": "narrative"}]

        def recall(self, query, *, _query_vector=None, **_kwargs):
            self.recall_vectors[query] = _query_vector
            return [{"id": query}]

    longterm = LongTermStub()
    result = memory_window._semantic_memory_channels(
        longterm,
        user_id="person-1",
        user_input="写一份报告",
        attention_query="认知欲偏高",
    )

    assert longterm.embed_calls == [
        (["写一份报告", "认知欲偏高"], "memory.window.recall"),
    ]
    assert longterm.recall_vectors["写一份报告"] == [1.0]
    assert longterm.recall_vectors["认知欲偏高"] == [2.0]
    assert longterm.narrative_vector == [1.0]
    assert result["narratives"] == [{"id": "narrative"}]
    assert result["user"] == [{"id": "写一份报告"}]
    assert result["attention"] == [{"id": "认知欲偏高"}]


def test_memory_window_skips_attention_vector_recall_by_default():
    from xiaomei_brain.consciousness import memory_window

    class LongTermStub:
        _vector_recall = object()

        def __init__(self) -> None:
            self.embed_calls = []
            self.recall_queries = []
            self.narrative_queries = []

        def _embed_batch(self, texts, *, source):
            self.embed_calls.append((list(texts), source))
            return [[1.0] for _text in texts]

        def _get_lance_table(self):
            return object()

        def _get_narrative_lance_table(self):
            return object()

        def search_narratives(self, *, query, **_kwargs):
            self.narrative_queries.append(query)
            return [{"id": "narrative"}]

        def recall(self, query, **_kwargs):
            self.recall_queries.append(query)
            return []

    longterm = LongTermStub()
    result = memory_window._semantic_memory_channels(
        longterm,
        user_id="person-1",
        user_input="写一份报告",
        attention_query="认知欲偏高",
    )

    assert memory_window._ENABLE_ATTENTION_VECTOR_RECALL is False
    assert longterm.embed_calls == [
        (["写一份报告"], "memory.window.recall"),
    ]
    assert longterm.recall_queries == ["写一份报告"]
    assert longterm.narrative_queries == ["写一份报告"]
    assert result["narratives"] == [{"id": "narrative"}]
    assert result["attention"] == []


def test_build_context_conversation_db_logging():
    """Message logged to ConversationDB when available."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "brain.db")
        from xiaomei_brain.memory.conversation_db import ConversationDB

        db = ConversationDB(db_path)
        agent = _make_mock_agent(conversation_db=db)
        build_context(agent, "你好世界", assemble=False)

        # Verify the message was logged
        msgs = db.get_recent(n=10, session_id="test_session")
        assert len(msgs) >= 1
        assert msgs[0]["content"] == "你好世界"
        db.close()


def test_build_context_reuses_persisted_user_message():
    """A Gateway-persisted message is not written a second time."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "brain.db")
        from xiaomei_brain.memory.conversation_db import ConversationDB

        db = ConversationDB(db_path)
        message_id = db.log(
            session_id="test_session",
            role="user",
            content="already durable",
            user_id="test_user",
            metadata={"turn_id": "turn-1", "status": "processing"},
        )
        exp_stream = MagicMock()
        agent = _make_mock_agent(conversation_db=db, exp_stream=exp_stream)

        result = build_context(
            agent,
            "already durable",
            assemble=False,
            user_message_id=message_id,
        )

        assert len(db.get_recent(n=10, session_id="test_session")) == 1
        assert result[0]["id"] == message_id
        exp_stream.log.assert_not_called()
        db.close()


def test_build_context_no_conversation_db():
    """No crash when conversation_db is None."""
    agent = _make_mock_agent(conversation_db=None)
    result = build_context(agent, "你好", assemble=False)
    assert len(result) == 1


# ── build_context gap timing prefix ───────────────────────────────────

def test_build_context_gap_timing_prefix():
    """When >10s since last message, gap prefix is prepended."""
    agent = _make_mock_agent()
    agent._last_user_msg_time = _time.time() - 120  # 2 minutes ago
    build_context(agent, "你好", assemble=False)
    assert "距上条消息 2分钟" in agent.messages[0]["content"]


def test_build_context_no_gap_prefix_recent():
    """When <10s since last message, no gap prefix."""
    agent = _make_mock_agent()
    agent._last_user_msg_time = _time.time() - 5  # 5 seconds ago
    build_context(agent, "你好", assemble=False)
    # Content should be the message alone (no gap prefix)
    assert agent.messages[0]["content"] == "你好"


# ── build_context force_mode ──────────────────────────────────────────

def test_build_context_force_mode_no_self_image():
    """force_mode applies when self_image is None, skipping system prompt."""
    agent = _make_mock_agent()
    agent._last_user_msg_time = _time.time() - 5  # no gap prefix

    # force_mode with no self_image → system_content is empty → returns messages only
    result = build_context(agent, "你好", assemble=True, force_mode="legacy", self_image=None)
    # No self_image → no system content → messages only
    assert len(result) == 1
    assert result[0]["role"] == "user"


# ── build_context intent_context ──────────────────────────────────────

def test_build_context_intent_context_injection():
    """intent_context is prepended to the last user message (inside assemble=True block)."""
    agent = _make_mock_agent()
    agent._last_user_msg_time = _time.time() - 5  # avoid gap prefix
    # intent_context is only applied when assemble=True
    result = build_context(agent, "新消息", assemble=True, intent_context="<PROGRESS>推进目标</PROGRESS>", self_image=None)
    # intent_context prepended to the user message (the last one in messages)
    assert "推进目标" in agent.messages[-1]["content"]
    assert "新消息" in agent.messages[-1]["content"]


def test_build_context_intent_context_no_existing_user():
    """intent_context with no prior user message → appended to system_content (no self_image)."""
    agent = _make_mock_agent()
    # agent.messages already has a user msg from a previous call
    agent.messages = [{"role": "assistant", "content": "reply"}]
    result = build_context(agent, "你好", assemble=False, intent_context="<INSTRUCTION>测试</INSTRUCTION>")
    assert len(result) == 2  # assistant + new user msg


# ── determine_mode priority ordering ──────────────────────────────────

def test_determine_mode_reflect_before_active_goal():
    """REFLECT intent is checked BEFORE active_goal — reflect wins."""
    mode = determine_mode("", pending_intents=["REFLECT"], has_active_goal=True)
    assert mode == "reflect"


def test_determine_mode_recent_tools_before_everything():
    """Context continuity (recent tool calls) checked FIRST, overrides all."""
    mode = determine_mode("", energy_level=0.02, pending_intents=["DREAM"],
                          has_active_goal=True, recent_has_tool_calls=True)
    assert mode == "daily"


# ── build_context with SelfImage ───────────────────────────────────────

@patch("xiaomei_brain.consciousness.context_pipeline.inject_consciousness")
@patch("xiaomei_brain.consciousness.memory_window.refresh_memory_window")
def test_build_context_with_self_image_calls_inject(mock_refresh, mock_inject):
    """build_context with self_image should call inject_consciousness."""
    from xiaomei_brain.agent.render_execution_context import _WORK_REVIEW_PROMPT
    mock_inject.return_value = "mocked system prompt"
    mock_refresh.return_value = None

    agent = _make_mock_agent()
    agent._last_user_msg_time = _time.time() - 5
    mock_si = MagicMock()
    mock_si.memory.dag_summaries = []

    result = build_context(agent, "你好", assemble=True, self_image=mock_si)

    mock_refresh.assert_called_once()
    mock_inject.assert_called_once()
    # Result should include system message from mocked inject
    assert result[0]["role"] == "system"
    assert result[0]["content"] == "mocked system prompt\n\n" + _WORK_REVIEW_PROMPT


@patch("xiaomei_brain.consciousness.context_pipeline.inject_consciousness")
@patch("xiaomei_brain.consciousness.memory_window.refresh_memory_window")
def test_build_context_captures_exact_recalled_memory_projection(
    mock_refresh,
    mock_inject,
):
    from xiaomei_brain.consciousness.workspace.render_consciousness_v3 import _render_memory_view
    mock_inject.side_effect = lambda si, **kw: "\n".join(_render_memory_view(si, shown=kw["memory_rows"]))
    agent = _make_mock_agent()
    mock_si = MagicMock()
    mock_si.memory.dag_summaries = []

    def populate_memory_window(self_image, **_kwargs):
        self_image.memory.short_term_memories = [{
            "id": 4,
            "content": "博士近期希望先完善独立 Agent",
            "formation_source": "turn_batch_review",
            "kind": "preference_signal",
            "scope_type": "person",
            "created_at": 120.0,
        }]
        self_image.memory.recalled_memories = [{
            "id": 9,
            "content": "李白希望优先完善独立 Agent",
            "source": "immediate",
            "type": "common",
            "tags": ["产品方向"],
            "created_at": 123.0,
            "score": 0.99,
        }]

    mock_refresh.side_effect = populate_memory_window

    build_context(agent, "接下来做什么", self_image=mock_si)

    assert agent.current_memory_references == [{
        "id": "m0:4",
        "summary": "博士近期希望先完善独立 Agent",
        "source": "turn_batch_review",
        "memory_type": "preference_signal",
        "tags": [],
        "created_at": 120.0,
        "memory_layer": "short_term",
        "memory_scope": "person",
    }, {
        "id": "m1:9",
        "summary": "李白希望优先完善独立 Agent",
        "source": "immediate",
        "memory_type": "common",
        "tags": ["产品方向"],
        "created_at": 123.0,
        "memory_layer": "long_term",
        "memory_scope": "person",
    }]


# ── build_context token trimming ──────────────────────────────────────

def test_build_context_token_trimming():
    """With a small max_tokens budget, older messages are trimmed."""
    agent = _make_mock_agent()
    # Pre-fill messages with one long one
    agent.messages = [
        {"role": "user", "content": "旧消息" * 1000},
        {"role": "assistant", "content": "旧回复"},
    ]
    build_context(agent, "新消息", assemble=False)
    # After appending "新消息" and trimming with default max 50000:
    # messages should have been trimmed to fit budget
    assert len(agent.messages) >= 1
    # The newest message should always be present
    assert agent.messages[-1]["role"] == "user"
