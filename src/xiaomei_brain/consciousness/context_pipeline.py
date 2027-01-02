"""上下文组装管线：通过 SelfImage + memory_window 统一组装。

记忆检索由 memory_window 推入 SelfImage，渲染由 inject_consciousness(mode) 统一输出。
DAG 持久化由 memory.dag 负责；Turn 边界、压缩选择和 token 裁剪由
Agent.context_compactor 统一负责。
"""

from __future__ import annotations

import contextvars
import logging
import copy
import time as _time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from xiaomei_brain.agent.message_utils import estimate_content_tokens
from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.cognition import CognitiveTurn
from xiaomei_brain.consciousness.relationship import RelationshipView
from xiaomei_brain.consciousness.workspace import inject_consciousness
from xiaomei_brain.consciousness.workspace.salience_profile import SalienceProfile
from xiaomei_brain.agent.render_execution_context import render_execution_context

logger = logging.getLogger(__name__)

_EXECUTION_CONTEXT_EXECUTOR = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="execution-context",
)


def _timed_execution_context(agent: Any, user_input: str, timing: dict | None = None) -> tuple[str, int]:
    if timing is not None:
        timing["execution_at"] = _time.time()
    started = _time.perf_counter()
    rendered = render_execution_context(agent, user_input)
    return rendered, round((_time.perf_counter() - started) * 1000)


def _project_self_image(self_image: Any, *, person_id: str | None = None) -> Any:
    """Create an execution-local view without cloning the Agent's identity.

    Memory windows and current-person fields are prompt material, not durable
    Agent self state.  Shallow-cloning the mutable projection modules keeps
    concurrent Person/session executions from overwriting each other while
    body, intent and durable identity remain shared.
    """
    projected = copy.copy(self_image)
    for name in ("memory", "mind", "history", "being"):
        value = getattr(self_image, name, None)
        if value is not None:
            setattr(projected, name, copy.copy(value))
    # 首轮回复前引擎可能还指向 default 或上一个人。读取不应切换共享引擎。
    being = getattr(projected, "being", None)
    engine = getattr(being, "_relationship_engine", None)
    if not person_id or person_id != getattr(self_image, "current_user_id", None):
        projected.preferred_names = []
    if engine is not None:
        being._relationship_engine = None
        if person_id and person_id not in {"global", "system", "default"}:
            try:
                values = engine.snapshot_for(person_id)
                being._relationship_engine = RelationshipView(
                    depth=float(values["depth"]),
                    trust=float(values["trust"]),
                    closeness=float(values["closeness"]),
                )
            except Exception:
                logger.exception("[ContextPipeline] 关系读取失败，本轮省略关系信息")
    return projected


def _wait_for_dag_compaction_if_needed(agent: Any, max_tokens: int) -> None:
    """Make an oversized previous Turn durable before building the next one.

    The normal three-Turn scheduler still performs background compaction.  This
    is only the pressure-path guard: if persisted unsummarized messages have
    already reached the DAG threshold, reuse the same per-session compaction
    lock and wait for the summary to be committed.  That closes the window in
    which token trimming could retain only the new user message.
    """

    session_id = str(getattr(agent, "session_id", "") or "").strip()
    status_getter = getattr(agent, "get_context_compaction_status", None)
    compact = getattr(agent, "_auto_compact", None)
    if not session_id or not callable(status_getter) or not callable(compact):
        return

    status = status_getter(session_id)
    if not isinstance(status, dict) or not status.get("reached"):
        return

    logger.info(
        "[ContextPipeline] 等待 DAG 上下文整理: session=%s messages=%s tokens=%s",
        session_id,
        status.get("message_count", 0),
        status.get("message_tokens", 0),
    )
    compact(
        session_id,
        max_tokens=max_tokens,
        messages=None,
        active_turn_id=str(getattr(agent, "turn_id", "") or ""),
        memory_scope_id=str(
            getattr(agent, "memory_scope_id", "global") or "global"
        ),
        wait_for_existing=True,
        raise_on_error=True,
    )

# ── 模式判定 ──────────────────────────────────────

def determine_mode(
    user_input: str,
    energy_level: float = 0.8,
    desire_state: dict | None = None,
    pending_intents: list[str] | None = None,
    has_active_goal: bool = False,
    recent_has_tool_calls: bool = False,
    inner_voice_mode: str = "",
    config: Any | None = None,
) -> str:
    """Determine operational mode based on consciousness state + InnerVoice MODE.

    Args:
        user_input: The user's current message.
        energy_level: Flame/energy level (0-1), from SelfImage.
        desire_state: Drive desire state dict {belonging, cognition, achievement, expression, significance}.
        pending_intents: Pending intents from SelfImage.
        has_active_goal: Whether there is an active goal in PurposeEngine.
        recent_has_tool_calls: Whether recent exchanges involved tool calls.
        inner_voice_mode: InnerVoice MODE judgment ("daily" or "task"). Only set
            after CHAT_TURN reflection; empty if not yet available.
        config: LivingConfig instance (uses defaults if not provided).

    Returns:
        "flow", "daily", "reflect", or "task".
    """
    if config is None:
        from .config import LivingConfig
        config = LivingConfig()
    cc = config.consciousness

    desire_state = desire_state or {}
    pending_intents = pending_intents or []

    # ── Context continuity: don't drop to flow mid-stream ──
    if recent_has_tool_calls:
        return "daily"

    # Flame low → flow (minimal context)
    if energy_level < cc.energy_low_threshold:
        return "flow"

    # Pending DREAM/REFLECT/RECALL intent → reflect (L3-triggered, explicit)
    if any(i in pending_intents for i in ("DREAM", "REFLECT", "RECALL")):
        return "reflect"

    # Active goal → task
    if has_active_goal:
        return "task"

    # InnerVoice MODE judgment (LLM-based, only after CHAT_TURN)
    if inner_voice_mode == "task":
        return "task"
    if inner_voice_mode == "flow":
        return "flow"
    if inner_voice_mode == "daily":
        return "daily"

    # High desire tension → daily (desire drives context need)
    max_desire = max(desire_state.get(k, 0) for k in ("belonging", "cognition", "achievement", "expression"))
    if max_desire > 0.8:
        return "daily"

    # Default: daily
    return "daily"


def build_context(
    agent: Any,
    user_input: str,
    consciousness_state: dict | None = None,
    intent_context: str = "",
    max_tokens: int = 50000,
    assemble: bool = True,
    images: list[str] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    image_analysis: str = "",
    self_image: Any = None,
    force_mode: str = "",
    inner_voice_mode: str = "",
    user_message_id: int | None = None,
    cognition: CognitiveTurn | None = None,
) -> list[dict[str, Any]]:
    """Build a turn while attributing every retrieval to its execution scene."""
    from xiaomei_brain.base.vector_trace import vector_trace_context
    from xiaomei_brain.memory.recall_trace import capture_recall
    with vector_trace_context(
        person_id=str(getattr(agent, "user_id", "") or ""),
        session_id=str(getattr(agent, "session_id", "") or ""),
        turn_id=str(getattr(agent, "turn_id", "") or ""),
    ), capture_recall(getattr(agent, "turn_id", "") and getattr(agent, "user_id", "")
                      and getattr(agent, "session_id", "")):
        return _build_context_impl(
            agent,
            user_input,
            consciousness_state=consciousness_state,
            intent_context=intent_context,
            max_tokens=max_tokens,
            assemble=assemble,
            images=images,
            attachments=attachments,
            image_analysis=image_analysis,
            self_image=self_image,
            force_mode=force_mode,
            inner_voice_mode=inner_voice_mode,
            user_message_id=user_message_id,
            cognition=cognition,
        )


def _build_context_impl(
    agent: Any,
    user_input: str,
    consciousness_state: dict | None = None,
    intent_context: str = "",
    max_tokens: int = 50000,
    assemble: bool = True,
    images: list[str] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    image_analysis: str = "",
    self_image: Any = None,
    force_mode: str = "",
    inner_voice_mode: str = "",
    user_message_id: int | None = None,
    cognition: CognitiveTurn | None = None,
) -> list[dict[str, Any]]:
    """组装完整上下文，返回可直接传入 ReAct 引擎的消息列表。

    assemble=False 时跳过所有组装，只记录消息 + 返回裸消息列表。

    Args:
        self_image: SelfImage 实例。提供时使用 inject_consciousness(mode) 生成 system prompt。
        images: 图片路径或 URL 列表（多模态输入）。
        force_mode: 强制指定模式（如 "legacy"），非空时跳过 determine_mode()。
    """
    pipeline_started = _time.perf_counter()
    timing = {"started_at": _time.time()}

    # 构建 content（纯文本 或 多模态数组）
    from xiaomei_brain.agent.message_utils import build_multimodal_content

    from xiaomei_brain.gateway.attachments import append_text_attachments, public_attachment_metadata

    images = images or []
    attachments = attachments or []
    # A failed or lightweight assembly must never inherit references from the
    # previous Person or turn.
    agent.current_memory_references = []
    model_input = append_text_attachments(user_input, attachments)
    if image_analysis:
        model_input += f"\n\n<image_analysis>\n{image_analysis}\n</image_analysis>"
    message_content: str | list[dict] = (
        build_multimodal_content(model_input, images)
        if images
        else model_input
    )

    # 1. 记录用户消息到 DB
    user_msg_id = user_message_id
    if agent.conversation_db and user_msg_id is None:
        public_attachments = public_attachment_metadata(attachments)
        meta: dict[str, Any] = {}
        if public_attachments:
            meta["attachments"] = public_attachments
        elif images:
            meta["images"] = images
        turn_id = getattr(agent, "turn_id", "")
        if isinstance(turn_id, str) and turn_id:
            meta["turn_id"] = turn_id
        user_msg_id = agent.conversation_db.log(
            session_id=agent.session_id,
            role="user",
            content=user_input,
            user_id=agent.user_id,
            metadata=meta or None,
        )

        # Co-write to experience stream
        if agent.exp_stream:
            try:
                agent.exp_stream.log(
                    type="user_msg",
                    content=user_input,
                    session_id=agent.session_id,
                    related_id=str(user_msg_id) if user_msg_id else "",
                    user_id=agent.user_id,
                )
            except Exception as e:
                logger.debug("[ExpStream] user_msg write failed: %s", e)

    # 2. 添加到 messages（带距上条消息的时间间隔）
    last_msg_time = getattr(agent, '_last_user_msg_time', None)
    gap_prefix = ""
    if last_msg_time and isinstance(message_content, str):
        gap = _time.time() - last_msg_time
        if gap >= 10:
            if gap < 60:
                gap_prefix = f"距上条消息 {int(gap)}秒 "
            elif gap < 3600:
                gap_prefix = f"距上条消息 {int(gap / 60)}分钟 "
            elif gap < 86400:
                gap_prefix = f"距上条消息 {int(gap / 3600)}小时 "
            else:
                gap_prefix = f"距上条消息 {int(gap / 86400)}天 "
    if isinstance(message_content, str):
        tagged_content = gap_prefix + message_content
    else:
        tagged_content = message_content  # 多模态数组不加前缀
    is_shared_conversation = getattr(agent, "shared_conversation", False) is True
    if is_shared_conversation:
        speaker = getattr(agent, "user_display_name", "") or getattr(
            agent, "user_id", "unknown"
        )
        speaker_prefix = f"[{speaker}] "
        if isinstance(tagged_content, str):
            tagged_content = speaker_prefix + tagged_content
        elif tagged_content and tagged_content[0].get("type") == "text":
            tagged_content[0] = {
                **tagged_content[0],
                "text": speaker_prefix + tagged_content[0].get("text", ""),
            }
    user_message = {
        "role": "user", "content": tagged_content, "id": user_msg_id,
    }
    turn_id = getattr(agent, "turn_id", "")
    if isinstance(turn_id, str) and turn_id:
        user_message["turn_id"] = turn_id
    agent.messages.append(user_message)

    # ── 开关：不组装时直接返回裸消息 ──
    logger.info("[ContextPipeline] ENTRY assemble=%s intent_ctx=%d", assemble, len(intent_context) if intent_context else 0)
    if not assemble:
        return list(agent.messages)

    # A very large completed Turn can exceed the live prompt budget by itself.
    # Ensure its existing DAG representation is ready before memory rendering
    # and token trimming; otherwise a short follow-up such as "不错" would be
    # sent with no preceding conversation at all.
    _wait_for_dag_compaction_if_needed(agent, max_tokens)

    # 3. 决定模式（consciousness-aware）
    cs = consciousness_state or {}
    recent_tool_calls = any(
        m.get("role") == "tool" or m.get("tool_calls")
        for m in agent.messages[-5:]
    )
    cfg = getattr(agent, '_living_cfg', None)

    if force_mode:
        mode = force_mode
    else:
        mode = determine_mode(
            user_input,
            energy_level=cs.get("energy_level", 0.8),
            desire_state=cs.get("desire_state", {}),
            pending_intents=cs.get("pending_intents", []),
            has_active_goal=cs.get("has_active_goal", False),
            recent_has_tool_calls=recent_tool_calls,
            inner_voice_mode=inner_voice_mode,
            config=cfg,
        )

    # 4. DAG auto-compact
    # 已移至 RoundScheduler._invoke_dag_compact() 异步 daemon 线程执行（每 3 轮）。
    # 此处保留注释：旧同步路径会阻塞对话（LLM 压缩耗时 4-10s），
    # 且与 daemon 线程争抢 _auto_compact 锁，导致异步路径白跑。
    # if agent.dag and agent.session_id:
    #     agent._auto_compact(
    #         agent.session_id, max_tokens, None,
    #     )

    # 5. 刷新记忆窗口 + 生成 system prompt
    system_content = ""
    memory_ms = 0
    consciousness_ms = 0
    execution_ms = 0
    execution_wait_ms = 0
    session_id = getattr(agent, "session_id", None)
    memory_scope_id = getattr(agent, "memory_scope_id", None)
    if not isinstance(memory_scope_id, str) or not memory_scope_id:
        memory_scope_id = getattr(agent, "user_id", "global")
    if cognition is not None:
        cognition = cognition.attend(memory_scope_id, session_id, user_input, user_msg_id)
    if self_image is not None:
        execution_future: Future[tuple[str, int]] = _EXECUTION_CONTEXT_EXECUTOR.submit(
            contextvars.copy_context().run,
            _timed_execution_context,
            agent,
            user_input,
            timing,
        )
        shared_self_image = self_image
        user_id = getattr(agent, "user_id", "")
        self_image = _project_self_image(self_image, person_id=user_id)
        # ── 统一路径：SelfImage + memory_window ──
        from .memory_window import refresh_memory_window

        # Only the per-request projection sees this turn, never the shared SelfImage.
        self_image._cognitive_turn = cognition
        timing["memory_at"] = _time.time()
        memory_started = _time.perf_counter()
        refresh_memory_window(
            self_image,
            longterm=getattr(agent, "longterm_memory", None),
            short_term=getattr(agent, "short_term_memory", None),
            dag=getattr(agent, "dag", None),
            conversation_db=getattr(agent, "conversation_db", None),
            procedure_memory=getattr(agent, "_procedure_memory", None),
            session_id=session_id,
            user_id=memory_scope_id,
            user_input=user_input,
            cognition=cognition,
            message_id=user_msg_id,
            turn_id=turn_id if isinstance(turn_id, str) else "",
            dag_max_tokens=max_tokens // 5,
            exp_stream=getattr(agent, "exp_stream", None),
            # Raw dialogue from another Person must never enter the active
            # conversation prompt. Cross-Person continuity can only come from
            # deliberately shared Agent knowledge, not private message rows.
            allow_cross_user_dialog=False,
            # 原始消息属于一次具体会话。Person 跨会话连续性只能来自
            # 长期记忆、关系和经验，不能通过 recent_dialog 绕过会话边界。
            recent_dialog_session_id=session_id,
            recent_dialog_user_id=None,
        )
        memory_ms = round((_time.perf_counter() - memory_started) * 1000)
        self_image.current_user_name = getattr(agent, 'user_display_name', '')
        self_image.current_user_id = user_id or "global"
        logger.info("[ContextPipeline] relation: user_id=%s → %s", user_id, getattr(self_image, "current_user_relation", ""))
        # 传递上条用户消息的时间戳，供 _render_header 计算时差
        self_image._last_user_msg_time = getattr(agent, '_last_user_msg_time', None)
        profile = _load_salience_profile(agent)
        timing["consciousness_at"] = _time.time()
        consciousness_started = _time.perf_counter()
        # Record selected rows, not pre-budget candidates or disabled sources.
        from xiaomei_brain.memory.observability import build_memory_references
        shown: list[dict] = []
        system_content = inject_consciousness(
            self_image, mode=mode, user_input=user_input, profile=profile, memory_rows=shown,
        )
        agent.current_memory_references = build_memory_references(shown, limit=len(shown))
        if cognition is not None:
            cognition.observations.shown(agent.current_memory_references)
        from xiaomei_brain.memory.recall_trace import observe
        observe(shown, shown=True)
        consciousness_ms = round((_time.perf_counter() - consciousness_started) * 1000)
        timing["wait_at"] = _time.time()
        execution_wait_started = _time.perf_counter()
        try:
            execution_context, execution_ms = execution_future.result()
        except Exception:
            logger.exception("[ContextPipeline] 执行上下文并行准备失败")
            execution_context = ""
        execution_wait_ms = round((_time.perf_counter() - execution_wait_started) * 1000)
        if execution_context:
            system_content += "\n\n" + execution_context
        # 记录当前消息的时间，供下次使用
        agent._last_user_msg_time = _time.time()
        shared_self_image._salience_profile = profile  # 反馈属于运行状态，不是人物投影
        # 日志：system prompt 中的 DAG 摘要数量
        dag_count = len(getattr(self_image.memory, 'dag_summaries', []))
        logger.info(
            "[ContextPipeline] 组装完成: mode=%s system_tokens=%d dag_summaries=%d",
            mode, estimate_content_tokens(system_content), dag_count,
        )
        logger.info(
            "[ContextPipeline/Timing] memory=%dms consciousness=%dms "
            "execution=%dms execution_wait=%dms elapsed=%dms",
            memory_ms,
            consciousness_ms,
            execution_ms,
            execution_wait_ms,
            round((_time.perf_counter() - pipeline_started) * 1000),
        )

    elif cognition is not None:
        # A stripped-down runtime with no SelfImage has no memory view at all.
        system_content = cognition.prompt()

    # intent_context: 任务约束放入最后一条用户消息（优先于 system prompt）
    # 放在 self_image 块外部，确保 PACE 等不传 self_image 的路径也能注入 PROGRESS 指令
    if intent_context:
        logger.info(
            "[ContextPipeline] intent_context_len=%d has_PROGRESS=%s",
            len(intent_context), "<PROGRESS>" in intent_context,
        )
        last_user = None
        for m in reversed(agent.messages):
            if m.get("role") == "user":
                last_user = m
                break
        if last_user is not None:
            last_user["content"] = intent_context + "\n\n" + last_user["content"]
        else:
            system_content += "\n" + intent_context

    # 6. 过滤已压缩消息
    if agent.dag:
        agent.messages = agent.dag.filter_compressed_messages(
            agent.messages, agent.session_id,
        )

    # 7. Token trimming preserves complete Turns and tool-call chains.
    system_tokens = estimate_tokens(system_content) if system_content else 0
    messages_budget = max(200, max_tokens - system_tokens - 500)
    logger.info(
        "[ContextPipeline] 裁剪前: %d条消息, system_tokens=%d, budget=%d, max_tokens=%d",
        len(agent.messages), system_tokens, messages_budget, max_tokens,
    )
    from xiaomei_brain.agent.context_compactor import ContextCompactor
    compactor = getattr(agent, "context_compactor", None)
    if not isinstance(compactor, ContextCompactor):
        compactor = ContextCompactor()
    active_turn_id = getattr(agent, "turn_id", "")
    if not isinstance(active_turn_id, str):
        active_turn_id = ""
    agent.messages = compactor.trim_to_budget(
        agent.messages,
        token_budget=messages_budget,
        active_turn_id=active_turn_id,
    )
    used = sum(
        estimate_content_tokens(message.get("content", ""))
        for message in agent.messages
    )
    logger.info(
        "[ContextPipeline] 裁剪后: %d条消息, used=%d tokens",
        len(agent.messages), used,
    )
    logger.info(
        "[ContextPipeline/Timing] ready_for_llm=%dms",
        round((_time.perf_counter() - pipeline_started) * 1000),
    )

    if self_image is not None:
        from xiaomei_brain.memory.recall_trace import publish_recall
        publish_recall(self_image, mode=mode, memory_ms=memory_ms, execution_ms=execution_ms,
                       execution_wait_ms=execution_wait_ms, consciousness_ms=consciousness_ms,
                       **timing,
                       ready_ms=round((_time.perf_counter() - pipeline_started) * 1000))
    # 8. 返回最终消息列表
    if system_content:
        return [{"role": "system", "content": system_content}] + agent.messages
    return list(agent.messages)


# ── 轻量上下文 ──────────────────────────────────────

def action_owner(agent, user_id: str, session_id: str) -> str:
    """Resolve a runtime scene, never infer ownership from a memory hit."""
    if not session_id:
        return user_id or "global"
    if not user_id:
        return ""
    db = getattr(agent, "conversation_db", None)
    if not callable(getattr(db, "_get_conn", None)):
        return user_id
    from xiaomei_brain.memory.evidence import history_owner
    try:
        return history_owner(db._get_conn(), user_id, session_id)
    except Exception:
        logger.warning("[ContextPipeline] 无法确认自主现场归属，本次跳过", exc_info=True)
        return ""


def build_simple_context(
    consciousness,
    mode: str = "daily",
    user_input: str = "",
    profile=None,
    user_id: str | None = None,
    session_id: str | None = None,
    *,
    cognitive_space=None,
) -> str:
    """Build an internal context under its explicit Person and Session scope."""
    from xiaomei_brain.base.vector_trace import vector_trace_context
    with vector_trace_context(
        person_id=str(user_id or ""),
        session_id=str(session_id or ""),
        turn_id="",
    ):
        return _build_simple_context_impl(
            consciousness,
            mode=mode,
            user_input=user_input,
            profile=profile,
            user_id=user_id,
            session_id=session_id,
            cognitive_space=cognitive_space,
        )


def _build_simple_context_impl(
    consciousness,
    mode: str = "daily",
    user_input: str = "",
    profile=None,
    user_id: str | None = None,
    session_id: str | None = None,
    cognitive_space=None,
) -> str:
    """轻量上下文组装：刷新记忆窗口 + 注入意识。返回 system prompt 文本。

    供主对话外的独立 LLM 调用使用（意图决策、主动行为、学习、社交感知等）。

    Args:
        user_id: Explicit Person scope. ``None`` means Agent-internal context.
        session_id: Explicit raw-dialog boundary. Person scope without a
            session can use relationship and durable Person memory, but never
            another session's raw messages.
    """
    from .memory_window import refresh_memory_window
    from xiaomei_brain.memory.dag import DAGSummaryGraph

    agent = getattr(consciousness, "agent", None)
    decision = mode in {"intent", "intent_scene"}
    work = mode == "work"
    scoped = decision or work
    db = getattr(agent, "conversation_db", None)
    scope_user_id = user_id or "global"
    cognition = None
    before_id = None
    if scoped:
        scope_user_id = action_owner(agent, user_id or "", session_id or "")
        if not scope_user_id:
            raise ValueError("自主现场已失效或归属不匹配")
        if cognitive_space is not None:
            cognition = cognitive_space.for_action(scope_user_id, session_id or "")
            if cognition:
                focus, _ = cognition.recall_cue(scope_user_id, session_id)
                user_input = user_input or focus
                cognition.query = user_input
        if session_id and callable(getattr(db, "_get_conn", None)):
            # No pending user message to exclude. Reuse the existing exclusive
            # evidence boundary, including the last completed turn.
            before_id = db._get_conn().execute("SELECT coalesce(max(id), 0)+1 FROM messages").fetchone()[0]

    shared_chat = scope_user_id.startswith("conversation:")
    projected = _project_self_image(consciousness.self_image, person_id=None if shared_chat else user_id)
    projected._intent_decision = decision
    projected._compact_scene = mode == "intent_scene"
    projected._scoped_work = work
    projected._cognitive_turn = cognition
    if agent is not None:
        refresh_memory_window(
            projected,
            longterm=getattr(agent, "longterm_memory", None),
            short_term=getattr(agent, "short_term_memory", None),
            dag=None if decision else DAGSummaryGraph.for_agent(getattr(consciousness, "_agent_id", "default")),
            conversation_db=None if scoped else db,
            procedure_memory=None if scoped else getattr(agent, "_procedure_memory", None),
            session_id=session_id,
            user_id=scope_user_id,
            user_input=user_input or None,
            cognition=cognition,
            message_id=before_id,
            exp_stream=None if scoped else getattr(consciousness, "exp_stream", None),
            allow_cross_user_dialog=False,
            recent_dialog_session_id=session_id,
            recent_dialog_user_id=None,
        )
    projected.current_user_id = user_id or ""
    people = getattr(agent, "people_service", None)
    person = people.store.get_person(user_id) if people and user_id else None
    projected.current_user_name = person.display_name if person else ""
    rendered = inject_consciousness(
        projected,
        mode=mode,
        user_input=user_input,
        profile=profile,
    )
    if agent is None:
        return rendered
    from .shared_experience import render_shared_experience
    shared = render_shared_experience(
        activity_service=getattr(agent, "activity_service", None),
        mission_service=getattr(agent, "mission_service", None),
        # A group speaker does not bring private Person-wide activity into
        # the group. Shared activity projection has no group scope yet.
        person_id="" if shared_chat else str(user_id or ""),
        session_id=str(session_id or ""),
        include_agent_scope=mode != "intent_scene",
        limit=2 if mode == "intent_scene" else 6,
    )
    return "\n\n".join(part for part in (rendered, shared) if part)


# ── Profile 加载辅助 ────────────────────────────────────

def _load_salience_profile(agent: Any) -> SalienceProfile:
    """加载或创建 SalienceProfile。"""
    from pathlib import Path

    agent_id = getattr(agent, 'agent_id', None) or getattr(agent, 'user_id', 'default')
    path = Path.home() / ".xiaomei-brain" / agent_id / "salience_profile.json"
    return SalienceProfile.load(path)
