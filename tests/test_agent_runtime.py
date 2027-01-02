from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from xiaomei_brain.activity import (
    ActivityService,
    ActivityStatus,
    ActivityStore,
    PauseReason,
)
from xiaomei_brain.agent.runtime import (
    AgentRuntimeContext,
    AgentRuntimeFactory,
    IsolatedAgentProvider,
)
from xiaomei_brain.cognition import CognitiveSpace
from xiaomei_brain.consciousness.action_dispatcher import ActionDispatcher, ActionExecutor
from xiaomei_brain.consciousness.action_item import ActionItem, ActionType
from xiaomei_brain.consciousness.autonomous_executor import AutonomousBehaviorExecutor
from xiaomei_brain.consciousness.intent import Intent, IntentType
from xiaomei_brain.consciousness.queue_storage import TaskQueueStorage
from xiaomei_brain.consciousness.self_image_proxy import SelfImage
from xiaomei_brain.llm.client import FatalLLMError, LLMCancelled
from xiaomei_brain.llm.types import NormalizedResponse, ToolCall
from xiaomei_brain.tools.base import Tool
from xiaomei_brain.tools.registry import ToolRegistry


class CloneableLLM:
    def clone_for_isolated_run(self):
        return CloneableLLM()


class FakeAgentInstance:
    def __init__(self) -> None:
        self.llm = CloneableLLM()
        self.tools = ToolRegistry()
        self.tools.register(Tool(
            name="echo",
            description="echo",
            parameters={"type": "object", "properties": {}},
            func=lambda: "ok",
        ))
        self._agent = SimpleNamespace(
            exp_stream=object(),
            longterm_memory=object(),
            tool_execution_environment=object(),
            tool_workspace_root="C:/agent/workspace",
            tool_working_directory="C:/agent/workspace/work",
            tool_output_root="C:/agent/workspace/outputs",
        )

    def _get_agent(self):
        return self._agent


def test_runtime_factory_creates_isolated_mutable_state() -> None:
    instance = FakeAgentInstance()
    factory = AgentRuntimeFactory(instance)
    context = AgentRuntimeContext(
        session_id="autonomous:test",
        turn_id="turn_1",
        user_id="system",
    )

    first = factory.create(context)
    second = factory.create(context)

    assert first is not second
    assert first.llm is not second.llm
    assert first.llm is not instance.llm
    assert first.tools is not second.tools
    assert first.tool_call_buffer is not second.tool_call_buffer
    assert first.messages is not second.messages
    assert first.exp_stream is second.exp_stream is instance._agent.exp_stream
    assert first.longterm_memory is instance._agent.longterm_memory
    assert (
        first.tool_execution_environment
        is second.tool_execution_environment
        is instance._agent.tool_execution_environment
    )
    assert first.tool_workspace_root == "C:/agent/workspace"
    assert first.tool_working_directory == "C:/agent/workspace/work"
    assert first.tool_output_root == "C:/agent/workspace/outputs"
    assert first.session_id == "autonomous:test"
    assert first.turn_id == "turn_1"


def test_autonomous_executor_is_non_blocking_and_serial() -> None:
    instance = FakeAgentInstance()
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    active = 0
    max_active = 0
    runtimes = []
    lock = threading.Lock()

    def execute(_item, runtime, cancel_check, _activity_context):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            runtimes.append(runtime)
        started.set()
        while not release.wait(0.01):
            if cancel_check():
                break
        with lock:
            active -= 1
            if len(runtimes) == 2:
                completed.set()
        return True

    executor = AutonomousBehaviorExecutor(instance, execute)
    item = SimpleNamespace(action_type=SimpleNamespace(value="work"))
    before = time.perf_counter()
    assert executor.submit(item)
    assert executor.submit(item)
    elapsed = time.perf_counter() - before

    assert elapsed < 0.1
    assert started.wait(1.0)
    release.set()
    assert completed.wait(2.0)
    executor.stop()

    assert max_active == 1
    assert len(runtimes) == 2
    assert runtimes[0] is not runtimes[1]
    assert all(runtime is not instance._agent for runtime in runtimes)


def test_autonomous_executor_prepares_runtime_before_execution() -> None:
    instance = FakeAgentInstance()
    completed = threading.Event()
    prepared = []
    observed = []

    def prepare(runtime, item):
        prepared.append((runtime, item))
        runtime.on_artifact = "owner-scoped-artifact-callback"

    def execute(item, runtime, _cancel_check, _activity_context):
        observed.append((item, runtime.on_artifact))
        completed.set()
        return True

    executor = AutonomousBehaviorExecutor(
        instance,
        execute,
        runtime_preparer=prepare,
    )
    item = SimpleNamespace(
        action_type=SimpleNamespace(value="work"),
        metadata={"user_id": "person-a", "session_id": "session-a"},
    )

    assert executor.submit(item)
    assert completed.wait(1.0)
    executor.stop()

    assert len(prepared) == 1
    assert prepared[0][1] is item
    assert observed == [(item, "owner-scoped-artifact-callback")]


def test_autonomous_executor_deduplicates_same_inflight_intent() -> None:
    instance = FakeAgentInstance()
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    calls = 0

    def execute(_item, _runtime, _cancel_check, _activity_context):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(1.0)
        completed.set()
        return True

    executor = AutonomousBehaviorExecutor(instance, execute)
    item = SimpleNamespace(
        action_type=SimpleNamespace(value="proactive"),
        metadata={"intent_id": "intent_same"},
    )

    assert executor.submit(item) is True
    assert started.wait(1.0)
    assert executor.has_inflight_intent("intent_same") is True
    assert executor.submit(item) is False
    release.set()
    assert completed.wait(1.0)

    deadline = time.time() + 1.0
    while executor.busy and time.time() < deadline:
        time.sleep(0.01)
    assert executor.has_inflight_intent("intent_same") is False
    assert executor.submit(item) is True
    executor.stop()
    assert calls in (1, 2)


def test_autonomous_executor_survives_fatal_model_error(tmp_path) -> None:
    instance = FakeAgentInstance()
    store = ActivityStore(tmp_path / "brain.db")
    service = ActivityService(store)
    observed = []
    completed = threading.Event()
    attempts = 0

    def execute(_item, _runtime, _cancel_check, _activity_context):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FatalLLMError("balance", status_code=402)
        completed.set()
        return True

    executor = AutonomousBehaviorExecutor(
        instance,
        execute,
        activity_service=service,
        model_failure_observer=observed.append,
    )
    item = SimpleNamespace(action_type=SimpleNamespace(value="work"))
    assert executor.submit(item)
    assert executor.submit(item)
    assert completed.wait(2.0)
    executor.stop()

    activities = store.list()
    assert len(activities) == 2
    assert {activity.status for activity in activities} == {
        ActivityStatus.FAILED,
        ActivityStatus.COMPLETED,
    }
    assert len(observed) == 1
    assert isinstance(observed[0], FatalLLMError)
    store.close()


def test_autonomous_executor_projects_lifecycle_and_realtime_pause(tmp_path) -> None:
    instance = FakeAgentInstance()
    store = ActivityStore(tmp_path / "brain.db")
    service = ActivityService(store)
    realtime_busy = threading.Event()
    entered = threading.Event()
    finished = threading.Event()

    def prepare(runtime, _item):
        runtime.on_artifact = lambda *_args: [{"id": "artifact-1"}]

    def execute(_item, runtime, cancel_check, activity_context):
        assert activity_context is not None
        entered.set()
        assert cancel_check() is False
        activity_context.report_progress(
            summary="Collected source material",
            current_step="summarize",
        )
        runtime.on_artifact("call-1", "present_artifacts", {}, "ok")
        finished.set()
        return True

    realtime_busy.set()
    executor = AutonomousBehaviorExecutor(
        instance,
        execute,
        activity_service=service,
        realtime_busy=realtime_busy.is_set,
        runtime_preparer=prepare,
    )
    item = SimpleNamespace(
        action_type=SimpleNamespace(value="tool"),
        content="learn_topic",
        reason="Learn Activity lifecycle design",
        source="drive",
        cooldown_key="learn:activity",
        metadata={"user_id": "person_1"},
    )
    assert executor.submit(item)
    assert entered.wait(1.0)

    deadline = time.time() + 1.0
    paused = None
    while time.time() < deadline:
        rows = store.list()
        paused = rows[0] if rows else None
        if paused is not None and paused.status is ActivityStatus.PAUSED:
            break
        time.sleep(0.01)

    assert paused is not None
    assert paused.pause_reason == PauseReason.REALTIME_MESSAGE.value
    assert paused.kind == "autonomous_learning"
    assert paused.scope_id == "person_1"

    realtime_busy.clear()
    assert finished.wait(1.0)
    deadline = time.time() + 1.0
    completed = None
    while time.time() < deadline:
        completed = store.list()[0]
        if completed.status is ActivityStatus.COMPLETED:
            break
        time.sleep(0.01)
    executor.stop()

    assert completed is not None
    assert completed.status is ActivityStatus.COMPLETED
    assert completed.current_step == "summarize"
    assert completed.runtime_session_id.startswith("autonomous:tool:")
    assert completed.delivery_status == "delivered"
    assert completed.delivery_target == "person_1"
    store.close()


def test_work_updates_origin_attention_without_an_extra_request(monkeypatch):
    space = CognitiveSpace()
    scene = SimpleNamespace(user_id="alice", session_id="one", memory_scope_id="alice")
    instance = FakeAgentInstance()
    instance._agent.exp_stream = Mock()
    instance.tools.register(Tool(
        name="history_read", description="read", parameters={"type": "object", "properties": {}},
        func=lambda: '{"ref":"source:6","text":"草图版本"}',
    ))
    runtime = AgentRuntimeFactory(instance).create(AgentRuntimeContext(
        session_id="autonomous:work:9", turn_id="turn_9", user_id="alice", memory_scope_id="alice",
    ))
    runtime.llm.chat = Mock(side_effect=[
        NormalizedResponse("", tool_calls=[ToolCall("a", "history_read", "{}")]),
        NormalizedResponse("更新了图例。"),
        NormalizedResponse('{"summary":"已核对草图。","threads":[{"activity":"new",'
                           '"focus":"底图版本是否一致","refs":["source:6","m0:999"]}]}'),
    ])
    living = SimpleNamespace(
        cognition=space, consciousness=SimpleNamespace(self_image=SelfImage()),
        _send_proactive=Mock(return_value=True), drive=None, _inner_voice=None, agent=None,
    )
    dispatcher = ActionDispatcher()
    dispatcher.inject_conscious_living(living)
    monkeypatch.setattr("xiaomei_brain.consciousness.action_dispatcher.build_simple_context",
                        lambda *args, **kwargs: "context")
    item = ActionItem(ActionType.WORK, 0.6, "核对草图", "准备交付", "intent", "intent_work",
                      metadata={"user_id": "alice", "session_id": "one", "scope_type": "session"})
    assert ActionExecutor(dispatcher).execute(item, runtime=runtime)
    assert runtime.llm.chat.call_count == 3
    summary_request = runtime.llm.chat.call_args.kwargs["messages"][-1]["content"]
    assert "更新了图例。" in summary_request and "source:6" in summary_request
    living._send_proactive.assert_called_once_with("更新了图例。", user_id="alice", session_id="one")
    runtime.exp_stream.log.assert_any_call(type="react_summary", content="已核对草图。", metadata={"label": "work"})
    assert space.decision_keys() == [("alice", "one")]
    assert "底图版本是否一致" in space.for_action("alice", "one").prompt(integrated=True)
    assert space.begin_chat(scene).recall_cue("alice", "one") == ("底图版本是否一致", ("source:6",))
    assert space.for_action("alice", "autonomous:work:9") is None
    assert space.for_action("bob", "one") is None and not space.snapshot().current


@pytest.mark.parametrize("stop_at", ["model", "before_send", "delivered"])
def test_work_shutdown_respects_delivery_boundary(tmp_path, monkeypatch, stop_at):
    path = tmp_path / "brain.db"
    storage = TaskQueueStorage(str(path))
    si = SelfImage()
    si.intent._storage = storage
    decision = Intent(IntentType.WORK, 55, "准备交付", params={
        "action": "核对草图", "user_id": "alice", "session_id": "one",
    }).to_dict()
    si.contribute_intent(decision)
    living = SimpleNamespace(
        consciousness=SimpleNamespace(get_self_image=lambda: si, self_image=si),
        _send_proactive=Mock(return_value=True), drive=Mock(), _inner_voice=Mock(), agent=None,
        cognition=CognitiveSpace(),
    )
    dispatcher = ActionDispatcher()
    dispatcher.inject_conscious_living(living)
    monkeypatch.setattr("xiaomei_brain.consciousness.action_dispatcher.build_simple_context",
                        lambda *args, **kwargs: "context")

    def chat(_llm, **kwargs):
        if stop_at == "model":
            worker.stop()
            raise LLMCancelled()
        if "threads" in kwargs["messages"][-1]["content"]:
            return NormalizedResponse('{"summary":"核对完毕","threads":[{"activity":"new","focus":"比较版本"}]}')
        return SimpleNamespace(content="尺寸一致", reasoning="", tool_calls=[])

    def publish(name, payload):
        if (stop_at == "before_send" and name == "activity.progress"
                and payload["activity"]["current_step"] == "completed"):
            worker.stop()
        if stop_at == "delivered" and name == "activity.delivery":
            worker.stop()

    monkeypatch.setattr(CloneableLLM, "chat", chat, raising=False)
    service = ActivityService(ActivityStore(path), publish=publish)
    worker = AutonomousBehaviorExecutor(FakeAgentInstance(), ActionExecutor(dispatcher).execute,
                                        activity_service=service)
    item = ActionItem(ActionType.WORK, 0.6, "核对草图", "准备交付", "intent", "intent_work",
                      metadata={**si.intent.intent_buffer[0], "intent_type": "WORK"})
    try:
        assert worker.submit(item)
        worker._thread.join(timeout=3)
        assert not worker._thread.is_alive()
        run, = service.store.list()
        restored = SelfImage()
        restored.intent._storage = storage
        restored.intent.load_from_storage()
        assert restored.intent.intent_buffer == si.intent.intent_buffer
        if stop_at == "delivered":
            assert living.cognition.decision_keys() == [("alice", "one")]
            assert not restored.intent.intent_buffer
            living._send_proactive.assert_called_once_with("尺寸一致", user_id="alice", session_id="one")
            assert run.status == ActivityStatus.COMPLETED and run.delivery_status == "delivered"
            assert run.result_summary == "尺寸一致"
        else:
            assert not living.cognition.decision_keys()
            assert restored.intent.intent_buffer == [decision]
            assert run.status == ActivityStatus.PAUSED and run.delivery_status == "pending"
            assert run.pause_reason == PauseReason.AGENT_STOPPING.value
            living._send_proactive.assert_not_called()
            living.drive.on_desire_satisfied.assert_not_called()
            living._inner_voice.on_task_done.assert_not_called()
    finally:
        worker.stop()
        service.store.close()
        storage.close()


def test_isolated_provider_returns_runtime_and_delegates_identity() -> None:
    instance = SimpleNamespace(id="xiaomei", name="小美")
    runtime = object()
    provider = IsolatedAgentProvider(instance, runtime)

    assert provider._get_agent() is runtime
    assert provider.id == "xiaomei"
    assert provider.name == "小美"


def test_autonomous_pace_uses_isolated_provider(monkeypatch) -> None:
    runtime = object()
    goal = SimpleNamespace(
        id="goal_1",
        description="继续学习",
        is_paused=lambda: False,
        is_completed=lambda: False,
    )
    purpose = SimpleNamespace(
        get_current=lambda: goal,
        get_sub_goals=lambda _goal_id: [],
        set_current=lambda _goal_id: None,
    )
    pace_args = {}

    class FakePaceRunner:
        def __init__(self, **kwargs):
            pace_args.update(kwargs)

    monkeypatch.setattr("xiaomei_brain.metacognition.PACERunner", FakePaceRunner)
    goal_manager = SimpleNamespace(
        _purpose=purpose,
        _drive=object(),
        _config=object(),
        _inner_voice=object(),
        _experience_memory=object(),
        _project_mental_model=object(),
        _goal_run_storage=object(),
        build_intent_context_for_goal=lambda _goal: "goal context",
    )
    run_args = {}

    def run_pace(msg, context, **kwargs):
        run_args.update({"msg": msg, "context": context, **kwargs})

    goal_manager._run_pace = run_pace
    living = SimpleNamespace(
        agent=SimpleNamespace(id="xiaomei"),
        purpose=purpose,
        conversation_driver=SimpleNamespace(goal_manager=goal_manager),
        drive=None,
    )
    executor = ActionExecutor(SimpleNamespace(_conscious_living=living))
    executor._runtime_local.runtime = runtime
    executor._runtime_local.cancel_check = lambda: False

    assert executor._auto_progress_goal(goal)
    assert pace_args["agent_provider"]._get_agent() is runtime
    assert run_args["pace_runner"].__class__ is FakePaceRunner
    assert run_args["mark_realtime_busy"] is False
