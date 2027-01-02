"""ConsciousLiving: 带意识的 Agent 生命周期测试版。

基于 AgentLiving，集成意识系统（火焰骨架 + LLM加柴）。

核心改变：
- 主循环每秒调用 tick_L0（火焰骨架维护）
- 动态加柴时机（异常触发、复杂反思、用户空闲）
- Intent 消费测试（执行命令）

状态流转：
    DORMANT → WAKING → AWAKE ⇄ SLEEPING → DREAMING → SLEEPING ...

与 AgentLiving 的区别：
- 意识系统独立运行（火焰骨架）
- 动态 LLM 加柴（不是固定频率）
- Intent 可触发行为

Usage:
    from xiaomei_brain.consciousness.conscious_living import ConsciousLiving
    from xiaomei_brain.agent.agent_manager import AgentManager

    manager = AgentManager()
    agent = manager.build_agent(agent_id)

    living = ConsciousLiving(agent)
    living.put_message("你好")
    living.run()  # blocking
"""

from __future__ import annotations

import logging
import os
import re
from collections import deque
from datetime import datetime
from pathlib import Path
import threading
import time
from typing import Any

# Windows: speechbrain 会懒加载 k2_fsa（无依赖），失败后污染导入链
# 导致后续所有基于 huggingface_hub 的模块（embedding、longterm）无法正常 import。
# 必须在 speechbrain 被导入之前，把 k2_fsa 注册为假模块，阻止懒加载触发。
import sys as _sys
_k2_fsa = type(_sys)("speechbrain.integrations.k2_fsa")
_k2_fsa.__package__ = "speechbrain.integrations"
_sys.modules.setdefault("speechbrain.integrations", type(_sys)("speechbrain.integrations"))
_sys.modules.setdefault("speechbrain.integrations.k2_fsa", _k2_fsa)

from .action_dispatcher import ActionDispatcher
from .living import Living, LivingState, LivingMessage, HEARTBEAT_NORMAL, HEARTBEAT_DREAM, _STOP_SENTINEL
from .core import Consciousness, ConsciousnessReport
from .intent import Intent
from .storage import ConsciousnessStorage
from .self_image_proxy import SelfImage

from ..cognition import CognitiveSpace
from ..drive import DriveEngine
from ..purpose import PurposeEngine, IntentUnderstanding
from .conversation_driver import ConversationDriver
from .message_gateway import MessageGateway
from .agent_comms import AgentComms
from .layer0 import Layer0Autonomous
from .layer2 import Layer2DefaultNetwork
from .attention_layer import AttentionLayer
from ..llm.client import FatalLLMError
from ..llm.usage import usage_context
from ..gateway.router import Router, InboundMsg, OutputRoute
from ..plugin import boot_plugins
from ..cli.boot import boot_section, boot_line

logger = logging.getLogger(__name__)

_ASSISTANT_TIME_PREFIX_RE = re.compile(
    r"^(?:\[\d{2}-\d{2}\s+\d{2}:\d{2}\]\s*)+"
)


# ── 配置辅助 ──────────────────────────────────────────────────────

def _load_port_from_config_json(agent_id: str, key: str) -> int:
    """从 agent 的 config.json 读取端口配置，默认 -1 表示未设置。"""
    import json
    path = os.path.join(os.path.expanduser("~/.xiaomei-brain"), agent_id, "config.json")
    try:
        if not os.path.exists(path):
            return -1
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg.get(key, -1)
    except Exception:
        return -1


# ── Re-exports（向后兼容）───────────────────────────────────────────────
# LivingState, LivingMessage 移动到 living.py，此处保持导入路径兼容

# ── ConsciousLiving ─────────────────────────────────────────────────────

class ConsciousLiving(Living):
    """带意识的 Agent 生命周期。

    主循环：
    - 每秒调用 tick_L0（火焰骨架）
    - 每分钟调用 tick_L1（异常检测）
    - 动态触发 L2/L3（LLM加柴）
    - 定期产生内在想法（内在感知）

    Intent 消费：
    - 测试命令：`intent` 查看当前意图
    - 测试命令：`fuel` 手动触发加柴
    - 测试命令：`think` 查看内在想法
    """

    def __init__(
        self,
        agent_instance: Any,
        idle_threshold: float = 0,
        dream_interval: float = 0,
        idle_short: float = 0,
        session_id: str = "main",
        user_id: str = "global",
        tick_interval: float = 0,  # L0 心跳间隔（秒）
        load_consciousness: bool = True,  # 是否加载意识系统
        config: Any | None = None,  # LivingConfig
    ) -> None:
        # 解析 agent_id（统一来源）
        self._agent_id = getattr(agent_instance, "id", None) or getattr(agent_instance, "agent_id", "")

        # 读取统一配置
        from ..config import load_agent_config
        agent_cfg = load_agent_config(self._agent_id)
        self._config = config or agent_cfg.consciousness
        self._drive_config = agent_cfg.drive

        boot_section("记忆系统")
        boot_line("加载配置", "OK")

        super().__init__(
            agent_instance=agent_instance,
            idle_threshold=idle_threshold or self._config.living.idle_threshold,
            dream_interval=dream_interval or self._config.living.dream_interval,
            idle_short=idle_short or self._config.living.idle_short,
            session_id=session_id,
            user_id=user_id,
            tick_interval=tick_interval or self._config.living.tick_interval,
        )
        self._state_projection_lock = threading.RLock()
        self._living_state_since = time.time()
        self._state_focus = ""
        self._state_focus_summary = ""
        self._state_focus_since = 0.0
        self._last_intent_summary: dict[str, Any] | None = None
        from ..llm.service_health import ModelServiceHealth
        self._model_service_health = ModelServiceHealth()

        from .action_broker import ActionBroker
        from .event_hub import EventHub
        from .interaction_broker import InteractionBroker
        from .turn_registry import ActiveTurnRegistry
        from ..gateway.event_projection import GatewayEventProjection
        self._event_hub = EventHub()
        self._turn_registry = ActiveTurnRegistry()
        self._gateway_event_projection = GatewayEventProjection(
            lambda: getattr(self, "_router", None),
        )
        self._event_hub.subscribe(self._turn_registry.handle_event)
        self._event_hub.subscribe(self._persist_interaction_event)
        self._event_hub.subscribe(self._gateway_event_projection)
        self._interaction_broker = InteractionBroker(self._event_hub.publish)
        self._action_broker = ActionBroker(self._event_hub.publish)

        # 自主行为计时器（独立于 _last_active，不干扰空闲检测）
        self._last_autonomous: float = 0

        # 包装 LLM 客户端：自动控制上下文总 token 量
        from ..agent.context_guard import ContextGuard
        if not isinstance(self.agent.llm, ContextGuard):
            self.agent.llm = ContextGuard(self.agent.llm, max_tokens=80000)

        # ── 记忆系统初始化 ───────────────────────────────────────────
        db_path = os.path.expanduser(
            f"~/.xiaomei-brain/{self._agent_id}/memory/brain.db"
        )

        # SelfModel 加载（从 identity.md）
        identity_path = os.path.expanduser(
            f"~/.xiaomei-brain/{self._agent_id}/identity.md"
        )
        if os.path.exists(identity_path):
            from ..memory.self_model import SelfModel
            self_model = SelfModel.load(identity_path)
            if self_model and (self_model.purpose_seed.identity or self_model.seed_text):
                self.agent.self_model = self_model
                boot_line("SelfModel (身份种子)", "OK", "1 条身份")
            else:
                boot_line("SelfModel (身份种子)", "WARN", "未能加载")
        else:
            boot_line("SelfModel (身份种子)", "WARN", "identity.md 不存在")

        # ConversationDB（SQLite, 原始消息一字不差）
        from ..memory.conversation_db import ConversationDB
        self.agent.conversation_db = ConversationDB(db_path)
        boot_line("ConversationDB", "OK")

        # 获取底层 LLMClient（穿透 ContextGuard）
        _llm = self.agent.llm
        if hasattr(_llm, '_llm'):
            _llm = _llm._llm

        # DAG 摘要图 + LongTermMemory
        from ..memory.dag import DAGSummaryGraph
        from ..memory.longterm import LongTermMemory
        dag = DAGSummaryGraph.for_agent(self._agent_id, llm_client=_llm)
        self.agent.longterm_memory = LongTermMemory(db_path)
        from ..memory.short_term import ShortTermMemoryStore
        from ..memory.formation import MemoryFormationService
        self.agent.short_term_memory = ShortTermMemoryStore(db_path)
        self.agent.memory_formation = MemoryFormationService(
            short_term=self.agent.short_term_memory,
            long_term=self.agent.longterm_memory,
            conversation_db=self.agent.conversation_db,
        )
        self.agent.dag = dag
        boot_line("摘要图谱 (DAG)", "OK")
        ltm_count = self.agent.longterm_memory.count() if hasattr(self.agent.longterm_memory, 'count') else 0
        boot_line("长期记忆", "OK", f"{ltm_count} 条" if ltm_count else "")

        # 确保 embedding 模型在 speechbrain 之前加载完毕（Windows speechbrain k2_fsa 懒加载会污染 HF Hub 导入链）
        from xiaomei_brain.base.shared_embedder import SharedEmbedder
        shared = SharedEmbedder.get_or_create()
        if not shared.wait_ready(timeout=60):
            logger.warning("[ConsciousLiving] Embedding 模型 warmup 超时，将在首次使用时重试")
        else:
            boot_line("Embedding 模型", "OK", "已就绪")

        # ProcedureMemory（过程记忆：学习 + 关键词触发）
        from ..memory.procedure import ProcedureMemory
        self.agent._procedure_memory = ProcedureMemory(db_path, llm_client=_llm)
        self.agent._procedure_memory.build_index()
        boot_line("过程记忆 (ProcedureMemory)", "OK")

        # Essence（底色存储：不可变身份片段）
        from ..consciousness.essence import Essence
        self.agent._essence = Essence(db_path)

        # MemoryExtractor（需要 dag + longterm_memory）
        from ..memory.extractor import MemoryExtractor
        self.agent.memory_extractor = MemoryExtractor(
            llm_client=_llm,
            longterm_memory=self.agent.longterm_memory,
            conversation_db=self.agent.conversation_db,
            formation_service=self.agent.memory_formation,
        )

        # 设置延迟绑定工具的依赖引用（工具已在 init_agent() 注册）
        # purpose_ref / resume_trigger: PurposeEngine 创建后绑定
        purpose_ref = [None]
        resume_trigger = [None]
        self.agent._purpose_ref = purpose_ref
        self.agent._resume_trigger = resume_trigger

        # MemoryConsole
        from ..agent.commands import MemoryConsole
        self.agent.commands = MemoryConsole(
            conversation_db=self.agent.conversation_db,
            dag=dag,
            longterm_memory=self.agent.longterm_memory,
            memory_extractor=self.agent.memory_extractor,
            agent_instance=self.agent,
        )

        # Per-agent 输出目录隔离
        # Use the deployed instance's real directory.  Reconstructing it from
        # ``~`` here would create a second path source when AgentRegistry uses
        # a custom base directory.
        agent_base_dir = self.agent.agent_dir() or os.path.expanduser(
            f"~/.xiaomei-brain/{self._agent_id}"
        )
        from ..tools.builtin import file_ops
        file_ops.set_output_base(agent_base_dir)
        # AgentManager owns the canonical execution paths.  Re-apply them here
        # for older/custom startup paths without mutating one Core directly.
        skill_loader = getattr(self.agent, "_skill_loader", None)
        skill_resource_roots = skill_loader.resource_roots() if skill_loader else []
        self.agent.configure_tool_paths(
            agent_base_dir,
            extra_read_only_roots=skill_resource_roots,
        )

        boot_line("记忆提取器", "OK")

        boot_section("驱动与目的")

        # Drive 系统（边缘系统）- 延迟加载
        self.drive = DriveEngine(self._agent_id, load=False, config=self._drive_config)
        boot_line("Drive 边缘系统", "OK")

        # 设置 Token 预算（从 LivingParams 读取）
        self.drive.token_budget_daily = float(self._config.living.daily_token_budget)
        self.drive.token_budget_monthly = float(self._config.living.monthly_token_budget)
        self.drive.token_reset_hour = int(self._config.living.daily_token_reset_hour)

        # 注入 Token 回调到 LLM 客户端（穿透 ContextGuard）
        llm = self.agent.llm
        if hasattr(llm, '_llm'):
            llm._llm._token_callback = self.drive.record_token_usage
        else:
            llm._token_callback = self.drive.record_token_usage

        # Drive keeps its compact daily/monthly pressure counter.  The usage
        # ledger separately preserves auditable per-call facts for analysis.
        from ..llm.usage_store import UsageStore
        from .dream.diagnostics import record_usage as record_dream_usage
        self.usage_store = UsageStore(db_path)

        def _record_llm_usage(record) -> None:
            record_dream_usage(record)
            usage_id = self.usage_store.record(record)
            payload = record.to_dict()
            payload.update({"id": usage_id, "_agent_global": True})
            self._event_hub.publish(
                "usage.updated",
                payload,
                session_id=record.session_id,
                turn_id=record.turn_id,
            )

        if hasattr(llm, '_llm'):
            llm._llm._usage_callback = _record_llm_usage
        else:
            llm._usage_callback = _record_llm_usage
        vision_llm = getattr(self.agent, "vision_llm", None)
        if vision_llm is not None:
            vision_llm._usage_callback = _record_llm_usage

        # Model traces preserve the provider-specific request body separately
        # from conversation memory. They are diagnostic data and never enter
        # the Agent's recall or message tables.
        from ..llm.client import set_model_trace_callback
        from ..llm.trace_store import ModelTraceStore

        trace_directory = os.path.expanduser(
            f"~/.xiaomei-brain/{self._agent_id}/logs/model-traces"
        )

        def _publish_model_trace(event: str, payload: dict[str, Any]) -> None:
            event_payload = dict(payload)
            event_payload["_agent_global"] = True
            self._event_hub.publish(
                event,
                event_payload,
                session_id=str(payload.get("session_id") or ""),
                turn_id=str(payload.get("turn_id") or ""),
            )

        self.model_trace_store = ModelTraceStore(
            trace_directory,
            on_change=_publish_model_trace,
        )

        def _record_model_trace(action: str, payload: dict[str, Any]) -> str | None:
            if action == "begin":
                return self.model_trace_store.begin(payload)
            if action == "complete":
                self.model_trace_store.complete(
                    str(payload.get("id") or ""),
                    response=payload.get("response"),
                    error=str(payload.get("error") or ""),
                    latency_ms=float(payload.get("latency_ms") or 0.0),
                    status=str(payload.get("status") or ""),
                )
            return None

        set_model_trace_callback(_record_model_trace)
        if hasattr(llm, '_llm'):
            llm._llm._trace_callback = _record_model_trace
        else:
            llm._trace_callback = _record_model_trace

        # Vector diagnostics are append-only JSONL rather than business data.
        # Candidate scores stay in this Agent's directory; the shared
        # embedding service only contributes timing and cache facts.
        from ..base.vector_trace import (
            VectorTraceStore,
            set_vector_trace_callback,
        )

        def _publish_vector_trace(event: str, payload: dict[str, Any]) -> None:
            event_payload = dict(payload)
            event_payload["_agent_global"] = True
            self._event_hub.publish(
                event,
                event_payload,
                session_id=str(payload.get("session_id") or ""),
                turn_id=str(payload.get("turn_id") or ""),
            )

        self.vector_trace_store = VectorTraceStore(
            os.path.join(agent_base_dir, "logs", "vector-traces.jsonl"),
            on_change=_publish_vector_trace,
        )
        set_vector_trace_callback(self.vector_trace_store.append)

        # CronScheduler（闹钟系统）
        from ..schedule import CronScheduler
        self.cron_scheduler = CronScheduler(self._agent_id)

        # Purpose 系统（前额叶层）- 延迟加载
        llm_client = None
        if agent_instance and hasattr(agent_instance, "llm"):
            llm_client = agent_instance.llm
        self.purpose = PurposeEngine(
            agent_id=self._agent_id,
            llm_client=llm_client,
            drive=self.drive,
            load=False,
            essence=self.agent._essence,
        )
        boot_line("Purpose 前额叶", "OK")

        # 绑定 purpose_ref，使 goal 工具可用
        pr = getattr(agent_instance, '_purpose_ref', None)
        if pr:
            pr[0] = self.purpose

        # Intent Understanding
        self.intent_understanding = IntentUnderstanding(llm_client)

        # ── [Layer 3] InnerVoice: 统一内心声音 ──
        from ..metacognition.inner_voice import InnerVoice
        self._inner_voice = InnerVoice(
            llm=llm_client,
            self_image=None,  # 延迟设置（consciousness 创建后）
            drive=self.drive,
            purpose=self.purpose,
            exp_stream=getattr(agent_instance, "exp_stream", None),
            longterm_memory=getattr(agent_instance, "longterm_memory", None),
            user_id=user_id,
        )

        # ── SocialCognition: 社会认知引擎 ──
        from ..metacognition.social_cognition import SocialCognition
        self._social_cognition = SocialCognition(
            llm=llm_client,
            self_image=None,  # 延迟设置（consciousness 创建后）
            drive=self.drive,
            exp_stream=getattr(agent_instance, "exp_stream", None),
            longterm_memory=getattr(agent_instance, "longterm_memory", None),
        )
        conversation_db = getattr(agent_instance, "conversation_db", None)
        initialize_checkpoints = getattr(
            conversation_db,
            "initialize_memory_review_checkpoints",
            None,
        )
        if callable(initialize_checkpoints):
            initialize_checkpoints("social_cognition")

        # ── [Layer 2] Experience Memory: 经验记忆 ──
        from ..memory.experience import ExperienceMemory
        ltm = getattr(agent_instance, 'longterm_memory', None)
        self._experience_memory = ExperienceMemory(ltm) if ltm else None

        # ── [Layer 2] Project Mental Model: 项目认知地图 ──
        from ..metacognition.project_mental_model import (
            ProjectMentalModel, ProjectMentalModelStorage,
        )
        _pmm_storage = ProjectMentalModelStorage(str(db_path))
        self._project_mental_model = ProjectMentalModel(_pmm_storage, agent_id=self._agent_id)

        # ── GoalRunStorage（统一任务执行持久化）──
        from ..metacognition import GoalRunStorage
        goal_run_storage = GoalRunStorage(db_path)

        self.cognition = CognitiveSpace(
            turn_progress=self._turn_registry.snapshot,
            pending_intents=lambda: self.consciousness.self_image.intent.intent_buffer,
        )
        self._event_hub.subscribe(self.cognition.observe_realtime)
        self._event_hub.subscribe(self.cognition.observe_activity)

        # ConversationDriver: 对话驱动（消息路由、ReAct、RoundScheduler 后处理）
        # GoalManager 内嵌其中，负责目标全生命周期（意图分析、PACE 执行、确认）
        self.conversation_driver = ConversationDriver(
            parent=self,
            purpose=self.purpose,
            drive=self.drive,
            agent=agent_instance,
            intent_understanding=self.intent_understanding,
            config=self._config,
            on_confirm_required=self.on_confirm_required,
            inner_voice=self._inner_voice,
            experience_memory=self._experience_memory,
            project_mental_model=self._project_mental_model,
            goal_run_storage=goal_run_storage,
            resume_trigger=resume_trigger,
            procedure_memory=getattr(self.agent, '_procedure_memory', None),
            longterm_memory=getattr(agent_instance, 'longterm_memory', None),
        )

        # MessageGateway（消息入口预处理：命令检测、身份解析、会话切换）
        self._gateway = MessageGateway()

        # AgentComms（Agent 间通讯：收件箱、消息处理、系统提示词）
        self._comms = AgentComms()

        # ActionDispatcher（统一动作分发）
        self._dispatcher = ActionDispatcher()
        # 清醒时由后台线程检查消息，空闲和苏醒时由主线程调度。一次收集和提交不可交叉。
        self._dispatch_lock = threading.Lock()
        self._handling_person = ""

        boot_section("意识系统")

        # 意识系统（引用 Drive 和 Purpose）- 只创建结构
        cc = self._config.consciousness if self._config else None
        self.consciousness = Consciousness(
            agent_instance,
            drive=self.drive,
            purpose=self.purpose,
            consciousness_config=cc,
            cron_scheduler=self.cron_scheduler,
        )
        self.agent._consciousness = self.consciousness
        self.consciousness._cancel_check = lambda: self._cancel_requested
        self._load_consciousness = load_consciousness
        self.agent.commands._self_image = self.consciousness.self_image
        self.consciousness.self_image._context_config = self._config.context
        boot_line("意识核心", "OK", f"agent={self._agent_id}")

        # ── 内感受（Interoception）—— 身体状态感知 ──
        from .interoception import Interoception
        self.interoception = Interoception(burn_start_time=time.time())
        logger.info("[ConsciousLiving] Interoception 已创建")

        si = self.consciousness.self_image

        # ── 持久化（SelfImageStore 统一入口）────────────────────
        from .queue_storage import TaskQueueStorage
        from .self_image_store import SelfImageStore
        queue_storage = TaskQueueStorage(db_path)
        self.consciousness._store = SelfImageStore(self._agent_id, queue_storage)
        si.intent._storage = queue_storage
        snapshot_exists = self.consciousness._store.snapshot_path.exists()
        logger.info("[ConsciousLiving] SelfImageStore 已创建并注入")
        boot_line("SelfImageStore", "OK", "已恢复" if snapshot_exists else "新创建")

        # ── 关系引擎（RelationshipEngine）─────────────────────
        from .relationship import RelationshipEngine
        self._relationship_engine = RelationshipEngine(db_path, user_id="default")
        self._relationship_engine.load()
        si.being._relationship_engine = self._relationship_engine
        rel_summary = self._relationship_engine.get_summary()
        logger.info("[ConsciousLiving] RelationshipEngine 已创建并注入: %s", rel_summary)
        boot_line("关系引擎", "OK", str(rel_summary))

        # ── 学习子系统 ──────────────────────────────────────
        from ..learn import LearningQueue, KnowledgeStorage, LearningEngine
        ltm = getattr(agent_instance, "longterm_memory", None)
        agent_id = getattr(agent_instance, "id", "") if agent_instance else self._agent_id
        self._learn_queue = LearningQueue(si, storage=queue_storage)
        self._learn_storage = KnowledgeStorage(agent_id, ltm, queue=self._learn_queue)
        self._learn_engine = LearningEngine(self, self._learn_queue, self._learn_storage)

        # InnerVoice → SelfImage 连接
        if self._inner_voice:
            self._inner_voice._self_image = si
            self._inner_voice._learn_queue = self._learn_queue
        # SocialCognition → SelfImage 连接
        if self._social_cognition:
            self._social_cognition._self_image = si
        # 注入到 Consciousness（用于按 Person/Session 调度社会认知复盘）
        self.consciousness._social_cognition = self._social_cognition
        self._social_cognition._consciousness = self.consciousness
        # ProjectMentalModel / ExperienceMemory / LearningQueue → SelfImage
        si._project_mental_model = self._project_mental_model
        si._experience_memory = self._experience_memory
        si._learn_queue = self._learn_queue

        # LearningQueue → L2Engine（供 LEARN 意图 TOPIC 入队）
        l2_engine = self.consciousness._get_l2_engine()
        l2_engine.cognition = self.cognition
        l2_engine._learn_queue = self._learn_queue

        # ── 经验流（统一时间线）──────────────────────────────
        from ..memory.experience_stream import ExperienceStream
        exp_stream = ExperienceStream(db_path)
        # 注入到各子系统
        self.drive.exp_stream = exp_stream
        self.consciousness.exp_stream = exp_stream
        # 注入到 AgentInstance（供 l2_engine 等访问）
        self.agent.exp_stream = exp_stream
        # 注入到 Agent 核心（供 core.py stream/react_nodb 使用）
        agent_core = self.agent._get_agent()
        agent_core.exp_stream = exp_stream
        # 延迟注入：InnerVoice / SocialCognition 在 ExperienceStream 之前创建，需要后置设置
        self._inner_voice._exp_stream = exp_stream
        self._social_cognition._exp_stream = exp_stream
        self.purpose.exp_stream = exp_stream
        exp_count = exp_stream.count()
        logger.info("[ConsciousLiving] 经验流已创建并注入")
        boot_line("经验流", "OK", f"{exp_count} 条" if exp_count else "空")

        # AgentActivity is the observable lifecycle of concrete background
        # runs. It owns only its new table; Assignment, Goal/PACE, and Dream
        # remain authoritative for their own state and checkpoints.
        from xiaomei_brain.activity import ActivityService, ActivityStore
        self._activity_service = ActivityService(
            ActivityStore(db_path),
            experience_stream=exp_stream,
            publish=self._event_hub.publish,
        )
        self.agent.activity_service = self._activity_service
        agent_core.activity_service = self._activity_service
        self.agent.cognitive_space = agent_core.cognitive_space = self.cognition
        interrupted_activities = self._activity_service.recover_interrupted()
        logger.info(
            "[ConsciousLiving] Activity service initialized (%d interrupted)",
            len(interrupted_activities),
        )
        boot_line(
            "Agent Activity",
            "OK",
            (
                f"{len(interrupted_activities)} interrupted"
                if interrupted_activities
                else "ready"
            ),
        )

        # Mission is a new long-running responsibility domain. It reuses the
        # generic isolated autonomous executor and Activity projection, but it
        # does not depend on Goal/PACE, Assignment, Project, or Workspace state.
        from .missions import (
            MissionRunner,
            MissionService,
            MissionStore,
            create_mission_tools,
        )
        skill_loader = getattr(self.agent, "_skill_loader", None)
        self._mission_service = MissionService(
            MissionStore(db_path),
            skill_exists=lambda name: bool(
                skill_loader and skill_loader.view_skill(str(name or ""))
            ),
        )
        self._mission_runner = MissionRunner(
            self._mission_service,
            self.consciousness,
            skill_loader=skill_loader,
            send_proactive=self._send_proactive,
        )
        self.agent.mission_service = self._mission_service
        agent_core.mission_service = self._mission_service
        for mission_tool in create_mission_tools(self._mission_service):
            if self.agent.tools.get(mission_tool.name) is None:
                self.agent.tools.register(mission_tool)
        dynamic_loader = getattr(self.agent, "_dynamic_loader", None)
        if dynamic_loader is not None:
            dynamic_loader.build_index()
        l2_engine._mission_service = self._mission_service
        logger.info("[ConsciousLiving] Mission service initialized")
        boot_line("Missions", "OK")

        # ── 底色（Essence）—— 由 ConsciousLiving.__init__() 创建 ──
        essence = getattr(self.agent, '_essence', None)
        if essence is not None:
            self.consciousness.essence = essence
            agent_core.essence = essence
            _essence_count = essence.count()
            logger.info("[ConsciousLiving] Essence 已关联 (%d 条底色)", _essence_count)
            boot_line("本质底色 (Essence)", "OK", f"{_essence_count} 条底色")
            if self._load_consciousness:
                self.consciousness.self_image._essence = essence
        else:
            logger.warning("[ConsciousLiving] Essence 未找到，底色功能禁用")

        # DreamEngine（梦境总控）- 在 consciousness 创建之后
        from .dream import DreamEngine
        self._dream_engine = DreamEngine(
            consciousness=self.consciousness,
            drive=self.drive,
            ltm=getattr(self.agent, 'longterm_memory', None),
            extractor=getattr(self.agent, 'memory_extractor', None),
            llm=getattr(self.agent, 'llm', None),
            procedure_memory=getattr(self.agent, '_procedure_memory', None),
            exp_stream=exp_stream,
        )
        has_llm = getattr(self.agent, 'llm', None) is not None
        boot_line("梦境引擎", "OK", "LLM已连接" if has_llm else "LLM缺失")

        # 命令注册表 — 从 living_commands 加载（测试/调试/系统操作）
        from .living_commands import COMMAND_REGISTRY, list_commands as _list_cmds
        self._list_commands = lambda: _list_cmds(self)
        self._intent_commands = {}
        self._commands_taking_args: set = set()
        for name, (handler, takes_args) in COMMAND_REGISTRY.items():
            self._intent_commands[name] = lambda a="", h=handler: h(self, a)
            if takes_args:
                self._commands_taking_args.add(handler)

        # ── 多用户身份管理 ─────────────────────────────────────────
        from xiaomei_brain.contacts.manager import IdentityManager
        import os as _os
        _contacts_dir = _os.path.join(_os.path.expanduser(f"~/.xiaomei-brain/{self._agent_id}"), "contacts")
        self._identity_mgr = IdentityManager(_contacts_dir)
        self.agent._get_agent().identity_mgr = self._identity_mgr
        logger.info("[ConsciousLiving] 身份管理器已初始化")

        # ── 人物与外部身份（新增域，不改动现有 user_id 数据链路）──────
        # 这里只初始化空服务；Person 必须由登记或明确操作创建，不能从
        # identities.yaml 自动推断，否则“旧联系人”会被误当成已确认身份。
        from xiaomei_brain.people import PeopleService
        self._people_service = PeopleService.for_agent_db(db_path)
        from xiaomei_brain.people import PeopleBiometricService
        _people_biometrics_dir = _os.path.join(
            _os.path.expanduser(f"~/.xiaomei-brain/{self._agent_id}"),
            "people",
            "biometrics",
        )
        self._people_biometrics = PeopleBiometricService(
            self._people_service,
            _people_biometrics_dir,
        )
        from xiaomei_brain.people import IdentityLinkService
        from xiaomei_brain.channels import ChannelConfigurationService
        self._identity_link_service = IdentityLinkService(self._people_service)
        self._channel_configuration = ChannelConfigurationService(self._agent_id)
        self.agent.people_service = self._people_service
        self.agent._get_agent().people_service = self._people_service
        self.agent.people_biometrics = self._people_biometrics
        self.agent._get_agent().people_biometrics = self._people_biometrics
        logger.info("[ConsciousLiving] 人物服务已初始化")
        boot_line(
            "人物与身份",
            "OK",
            f"{len(self._people_service.store.list_people())} 人物",
        )

        # Agent data is authoritative on the Agent host. Workspace business
        # data has its own database so it can grow without coupling operational
        # queries and migrations to memory and consciousness tables in brain.db.
        agent_root = Path(db_path).expanduser().resolve().parent
        workspace_root = agent_root / "workspaces"
        workspace_db_path = workspace_root / "workspaces.db"
        from xiaomei_brain.backup import AgentBackupService
        self._backup_service = AgentBackupService(
            agent_root,
            (Path(db_path), workspace_db_path),
        )

        # 统一加载所有子系统（先加载数据，确保 drive/purpose/self_image 已就绪）
        # Projects share brain.db while owning only their independent tables.
        # They organize work but do not execute it in place of Assignment.
        from xiaomei_brain.projects import (
            ProjectService,
            ProjectStore,
            ProjectWorkspaceManager,
        )
        from xiaomei_brain.execution.workspace_layout import AgentWorkspaceLayout
        project_agent_root = self.agent.agent_dir() or Path(db_path).resolve().parents[1]
        project_root = AgentWorkspaceLayout.create(project_agent_root).projects
        self._project_service = ProjectService(
            ProjectStore(db_path),
            ProjectWorkspaceManager(project_root),
            publish=self._event_hub.publish,
        )
        self.agent.project_service = self._project_service
        self.agent._get_agent().project_service = self._project_service
        logger.info("[ConsciousLiving] Project service initialized")
        boot_line("Project system", "OK")

        # Workspaces belong to this Agent's world. Person links describe who is
        # involved and which projection Desktop may request; they are not
        # ownership of the Agent or Workspace. The prototype stored in brain.db
        # is imported once after creating a consistent pre-migration backup.
        from xiaomei_brain.workspaces import WorkspaceService, WorkspaceStore
        self._workspace_service = WorkspaceService(
            WorkspaceStore(
                workspace_db_path,
                legacy_db_path=db_path,
                before_legacy_migration=lambda: self._backup_service.backup_now(
                    reason="workspace_schema_migration",
                ),
                before_schema_migration=lambda: self._backup_service.backup_now(
                    reason="workspace_schema_migration",
                ),
            ),
            publish=self._event_hub.publish,
            before_business_migration=lambda: self._backup_service.backup_now(
                reason="workspace_business_schema_migration",
            ),
        )
        self.agent.workspace_service = self._workspace_service
        workspace_core = self.agent._get_agent()
        workspace_core.workspace_service = self._workspace_service
        from xiaomei_brain.workspaces import render_workspace_tool_selection_context
        workspace_core.add_tool_selection_context_provider(
            render_workspace_tool_selection_context,
        )
        from xiaomei_brain.workspaces.content_resolver import (
            WorkspaceAssetContentResolver,
        )
        self._workspace_asset_resolver = WorkspaceAssetContentResolver(
            self._workspace_service,
            self.agent.conversation_db,
            self._agent_id,
        ).resolve
        self.agent.workspace_asset_resolver = self._workspace_asset_resolver
        self.agent._get_agent().workspace_asset_resolver = (
            self._workspace_asset_resolver
        )
        logger.info(
            "[ConsciousLiving] Workspace service initialized: %s",
            workspace_db_path,
        )
        boot_line("Workspaces", "OK", str(workspace_db_path))

        # Process is deliberately separate from ProjectStep: the former is a
        # user-selected delivery standard, the latter is the Agent's own map.
        from xiaomei_brain.processes import ProcessService, ProcessStore
        self._process_service = ProcessService(
            ProcessStore(db_path),
            self._project_service,
            publish=self._event_hub.publish,
        )
        self._project_service.set_completion_guard(
            self._process_service.completion_blocker,
        )
        self.agent.process_service = self._process_service
        self.agent._get_agent().process_service = self._process_service
        logger.info("[ConsciousLiving] Process service initialized")
        boot_line("Process contracts", "OK")

        # Assignments share this Agent's brain.db while owning independent
        # tables. All lifecycle writes pass through the domain service.
        from xiaomei_brain.assignments import AssignmentService, AssignmentStore
        self._assignment_service = AssignmentService(
            AssignmentStore(db_path),
            person_exists=lambda person_id: (
                self._people_service.store.get_person(person_id) is not None
            ),
            publish=self._event_hub.publish,
        )
        self.agent.assignment_service = self._assignment_service
        self.agent._get_agent().assignment_service = self._assignment_service
        from xiaomei_brain.projects import ProjectExecutionCompletionGuard
        self.agent._get_agent().add_completion_guard(
            ProjectExecutionCompletionGuard(
                self._project_service,
                self._process_service,
                self._assignment_service,
            )
        )
        # A production background Runner must own an isolated runtime. We only
        # construct the scheduler when one is explicitly injected; silently
        # reusing the live conversation Agent Core would corrupt concurrent chat.
        self._assignment_scheduler = None
        self._assignment_worker_service = AssignmentService(
            AssignmentStore(db_path),
            person_exists=lambda person_id: (
                self._people_service.store.get_person(person_id) is not None
            ),
            publish=self._event_hub.publish,
        )
        assignment_runner = getattr(self.agent, "assignment_runner", None)
        from xiaomei_brain.assignments import (
            AssignmentExecutor,
            AssignmentScheduler,
            IsolatedAssignmentRunner,
        )
        if not callable(assignment_runner):
            assignment_runner = IsolatedAssignmentRunner(
                self.agent,
                self._assignment_worker_service,
                realtime_busy=lambda: bool(self._chatting),
                project_service=self._project_service,
            )
        self._assignment_scheduler = AssignmentScheduler(
            AssignmentExecutor(
                self._assignment_worker_service,
                agent_id=self._agent_id,
                runner=assignment_runner,
                activity_service=self._activity_service,
                project_service=self._project_service,
                model_failure_observer=lambda error: self._on_model_service_failure(
                    error,
                    source="assignment",
                ),
            ),
            model_available=lambda: self._model_service_health.available,
        )
        self.agent.assignment_runner = assignment_runner
        self.agent.assignment_scheduler = self._assignment_scheduler
        self.agent._get_agent().assignment_scheduler = self._assignment_scheduler
        logger.info("[ConsciousLiving] Assignment service initialized")
        boot_line("委托系统", "OK")

        self._setup_all()

        # 调试日志目录 + 提前建文件（方便 tail -f）
        _agent_home = os.path.expanduser(f"~/.xiaomei-brain/{self._agent_id}")
        self._debug_dir = os.path.join(_agent_home, "debug")
        os.makedirs(self._debug_dir, exist_ok=True)
        for _df in ("layer0.log", "layer2.log", "living.log", "comms.log"):
            _p = os.path.join(self._debug_dir, _df)
            if not os.path.exists(_p):
                with open(_p, "w") as _f:
                    _f.write("")

        # Router：消息路由 + 输出分发
        self._router = Router()
        from xiaomei_brain.body.embodiment import EmbodimentCommandBroker
        self._embodiment_command_broker = EmbodimentCommandBroker(self._router)

        # 启动插件系统，加载频道适配器 + body 器官
        self._boot_plugins()
        for name in self._registry.list_channels():
            adapter = self._registry.get_channel(name)
            if adapter:
                self._router.register_adapter(name, adapter)

        self._router.register_peer(
            peer_type="human", peer_id="*", channel="cli",
            session_id="main", output_type="cli", output_target="stdout",
        )
        logger.info("[ConsciousLiving] Router 已创建 (%d 个频道)", len(self._registry.list_channels()))

        # ── Body 身体感官层（Layer0 之前创建，Layer0 需要 body）──
        boot_section("身体与感知")
        from ..body import Body

        self.body = Body()

        # 从插件系统装配器官（body/ 插件已通过 ctx.register_sense() 注册）
        pending = self._registry.get_pending_senses()
        for sense, device in pending:
            self.body.register_sense(sense, device)
            logger.info("[ConsciousLiving] 装配器官: %s → %s",
                        sense.name, device.__class__.__name__)
        if self.body.eyes:
            self.body.eyes.vision_usage_callback = _record_llm_usage

        # 填充延迟绑定引用，使工具函数能解析到 body/identity_mgr
        from ..plugins.body._refs import body_ref, identity_mgr_ref, living_ref
        body_ref[0] = self.body
        identity_mgr_ref[0] = self._identity_mgr
        living_ref[0] = self

        # Embodiments describe every body instance this Agent can currently
        # act through. Channel adapters remain responsible for transport.
        from ..body.embodiment import EmbodimentManager
        self._embodiment_manager = EmbodimentManager(self._router)
        self._embodiment_manager.register_local(self.body)
        remote_body_count = 0
        for channel_name in self._registry.list_channels():
            channel_adapter = self._registry.get_channel(channel_name)
            if (
                channel_adapter is not None
                and self._embodiment_manager.register_channel(
                    channel_name,
                    channel_adapter,
                ) is not None
            ):
                remote_body_count += 1
        logger.info(
            "[ConsciousLiving] EmbodimentManager 已创建（本地 1，远端 %d）",
            remote_body_count,
        )
        boot_line(
            "Embodiment 身体实例",
            "OK",
            f"1 本地 / {remote_body_count} 远端",
        )

        # 将 IdentityManager 的共享生物特征注入感官层
        if self._identity_mgr.face_id.known_names:
            if self.body.eyes:
                self.body.eyes.inject_face_id(self._identity_mgr.face_id)
                logger.info("[ConsciousLiving] 人脸特征已注入 Eyes")
        if self._identity_mgr.speaker_id.known_voices:
            if self.body.ears:
                self.body.ears.inject_speaker_id(self._identity_mgr.speaker_id)
                logger.info("[ConsciousLiving] 声纹已注入 Ears")

        organ_count = len(pending)
        logger.info("[ConsciousLiving] Body 身体感官层已创建（%d 个器官），引用已注入插件",
                    organ_count)
        boot_line("Body 身体感官", "OK", f"{organ_count} 个器官")

        # ExpressionMonitor：实时表情监控（独立后台线程，~10 FPS）
        # 需要 EmotiEffLib ONNX 模型，不存在时跳过
        print("[ExpressionMonitor] 开始初始化...", flush=True)
        self._expression_monitor = None
        try:
            _onnx_model = os.path.expanduser("~/.cache/emotiefflib/enet_b2_7.onnx")
            if not os.path.exists(_onnx_model):
                logger.warning("[ExpressionMonitor] ONNX 模型未下载 (%s)，跳过", _onnx_model)
            elif self.body is None or self.body.eyes is None or self.body.eyes.device is None:
                logger.warning("[ExpressionMonitor] 无摄像头设备，跳过 (body=%s eyes=%s device=%s)",
                            self.body is not None,
                            self.body.eyes is not None if self.body else False,
                            self.body.eyes.device is not None if self.body and self.body.eyes else False)
            else:
                from ..body.perception.expression_monitor import ExpressionMonitor

                camera = self.body.eyes.device
                logger.info("[ExpressionMonitor] 创建中... camera=%s interval=3.0s", type(camera).__name__)

                self._expression_monitor = ExpressionMonitor(
                    drive=self.drive,
                    self_image=self.consciousness.self_image,
                    face_id=self._identity_mgr.face_id if self._identity_mgr else None,
                    camera=camera,
                )
                if self.body.eyes.enabled:
                    self._expression_monitor.start()
                    boot_line("实时表情监控 (ExpressionMonitor)", "OK")
                else:
                    logger.info("[ExpressionMonitor] eyes.enabled=False，已创建但未启动")
        except Exception as e:
            logger.warning("[ExpressionMonitor] 启动失败: %s", e)

        # Layer 0：自主层线程（火焰骨架 + Drive 衰减 + 异常检测 + 内感受 + 身体感官）
        self._layer0 = Layer0Autonomous(
            consciousness=self.consciousness,
            drive=self.drive,
            tick_interval=1.0,
            debug_file=os.path.join(self._debug_dir, "layer0.log"),
            interoception=self.interoception,
            body=self.body,
        )
        logger.info("[ConsciousLiving] Layer0 已创建")
        boot_line("Layer0 自主层", "OK")

        # DMN：默认模式网络线程（L2 加柴 + social_cognition + L3 沉思 + 入梦信号）
        self._layer2 = Layer2DefaultNetwork(
            consciousness=self.consciousness,
            check_interval=self._config.consciousness.l2_check_interval,
            debug_file=os.path.join(self._debug_dir, "layer2.log"),
            state_observer=self._observe_layer2_state,
            internal_report_observer=self._record_internal_processing,
            model_available=lambda: self._model_service_health.available,
            model_failure_observer=lambda error: self._on_model_service_failure(
                error,
                source="layer2",
            ),
        )
        logger.info("[ConsciousLiving] Layer2 已创建")
        boot_line("Layer2 默认模式网络", "OK")

        # Layer 1：注意层（会话管理——保存/恢复/切换）
        agent_core = self.agent._get_agent()
        self._attention = AttentionLayer(agent_core)
        logger.info("[ConsciousLiving] AttentionLayer 已创建")
        boot_line("注意层 (AttentionLayer)", "OK")

        # ── Gateway 入站门 ──────────────────────────────────────────
        boot_section("通讯层")
        from ..gateway import Gateway
        self._gateway_inbound = Gateway(living=self, router=self._router, config=self._config)
        from xiaomei_brain.channels import ChannelRuntimeService
        self._channel_runtime = ChannelRuntimeService(self)
        self._gateway_inbound.set_identity_mgr(self._identity_mgr)
        logger.info("[ConsciousLiving] Gateway 入站门已创建")
        boot_line("Gateway 入站门", "OK")

        # 注入 DAG + 配置 + 回调到 Agent（替代原 _inject_context_assembler）
        self._inject_dag_to_agent()

        # 初始化过程记忆（ProcedureMemory — LLM学习 + 关键词触发）
        db_path = getattr(self.agent, "db_path", None)
        if db_path is None:
            db_path = os.path.expanduser(f"~/.xiaomei-brain/{self._agent_id}/memory/brain.db")
        self.consciousness.init_procedure_memory(db_path)

        # ActionDispatcher 初始化（接入外部引用）
        from .rules import _init_rules, RULES
        drive_config = getattr(self.drive, 'config', None)
        _init_rules(drive_config=drive_config, living_config=self._config)
        self._dispatcher.load_rules(RULES)
        boot_line("行为规则", "OK", f"{len(RULES)} 条规则")
        self._dispatcher.inject_conscious_living(self)
        self._dispatcher.inject_learn_engine(self._learn_engine)
        self._dispatcher.enable_autonomous_execution(
            self.agent,
            idle_poll=self._poll_awake_messages,
            can_send_proactive=self._can_send_proactive,
        )

        # 设置延迟绑定工具的依赖引用（工具已在 init_agent() 注册）
        self.agent._drive = self.drive
        self.agent._cron_scheduler = self.cron_scheduler
        self.agent._living = self

        from ..tools.builtin.manage_session import set_living
        set_living(self)

        from ..tools.builtin.clarify import set_clarify_callback, _cli_callback
        set_clarify_callback(_cli_callback)

        # 记录初始化摘要
        self._log_initialization()

        # TUI 日志缓冲区
        self._log_buffer: deque[str] = deque(maxlen=200)       # Living 线程日志
        self._comms_log: deque[str] = deque(maxlen=200)         # Comms 线程日志

        # 调试日志文件路径
        self._debug_living_file = os.path.join(self._debug_dir, "living.log")
        self._debug_comms_file = os.path.join(self._debug_dir, "comms.log")

        # Agent 间通讯
        self._setup_comms(db_path)

        # 注册周期任务
        self.register_periodic("heartbeat", self._config.living.tick_interval, self._heartbeat)
        self.register_periodic("death_check", 60.0, self._check_death)  # 每分钟检查生存状态
        self.register_periodic("model_service_probe", 5.0, self._probe_model_service)
        self.register_periodic(
            "agent_backup",
            60 * 60,
            lambda _state: self._backup_service.backup_if_due(
                max_age_seconds=24 * 60 * 60,
                reason="scheduled",
            ),
        )

        # 启动 Layer 0 自主层线程 + DMN 默认模式网络线程
        if self._load_consciousness:
            self._layer0.start()
            self._layer2.start()

            # 内感受：注入线程引用（start 后 _thread 才存在）
            self.interoception.set_threads({
                "layer0": self._layer0._thread,
                "layer2": self._layer2._thread,
            })

            # 内感受：注入 LLM 客户端引用（穿透 ContextGuard 到底层 LLMClient）
            if hasattr(self.agent, 'llm') and self.agent.llm is not None:
                llm_client = getattr(self.agent.llm, '_llm', self.agent.llm)  # ContextGuard._llm 或裸 LLMClient
                self.interoception.set_llm_callback(llm_client)
                try:
                    llm_client._interoception = self.interoception
                except Exception as e:
                    logger.debug("无法设置 _interoception 属性: %s", e)

    # _register_* 方法已移除 — 工具注册统一移至 init_agent()，
    # ConsciousLiving 只负责设置依赖引用（agent._drive, agent._consciousness 等）

    def _check_round_alarms(self) -> None:
        """对话轮次完成后检查轮次闹钟。"""
        due = self.cron_scheduler.on_round_complete()
        if not due:
            return
        from .intent import Intent, IntentType
        for job in due:
            intent = Intent(
                type=IntentType.ALARM,
                priority=85,
                content=f"闹钟「{job.name}」响了。{job.action_hint or job.reason}",
                params={
                    "scope_type": job.scope_type,
                    "user_id": job.person_id,
                    "session_id": job.session_id,
                },
            )
            if self.consciousness.self_image is not None:
                self.consciousness.self_image.contribute_intent(intent.to_dict())
            logger.info("[ConsciousLiving] 轮次闹钟触发: %s (每%d轮)", job.name, job.round_interval)

    def _log_initialization(self) -> None:
        """记录 ConsciousLiving 初始化摘要"""
        logger.info("=" * 50)
        logger.info("[ConsciousLiving] 初始化摘要")
        logger.info("=" * 50)

        # 基本信息
        logger.info("  agent_id          : %s", self._agent_id)
        logger.info("  session_id        : %s", self.session_id)
        logger.info("  user_id           : %s", self.user_id)

        # 子系统状态
        logger.info("")
        logger.info("  子系统状态:")
        logger.info("    Drive 系统      : %s", "已加载" if self.drive and self.drive._loaded else "未加载")
        logger.info("    Purpose 系统    : %s", "已加载" if self.purpose and self.purpose._loaded else "未加载")
        logger.info("    意识系统        : %s", "已加载" if self._load_consciousness else "未加载（无意识模式）")

        # 意识系统详情（如果已加载）
        if self._load_consciousness and self.consciousness:
            logger.info("")
            logger.info("  意识系统详情:")
            si = self.consciousness.get_self_image()
            logger.info("    火焰状态:")
            logger.info("      agent_state   : %s", si.perception.agent_state)
            logger.info("      energy_level  : %.2f", si.body.energy)
            logger.info("      age           : %ds", int(si.history.consciousness_age))
            logger.info("      idle_duration : %ds", int(si.perception.user_idle_duration))
            logger.info("")
            logger.info("    身份信息:")
            identity_name = si.being.name
            logger.info("      identity      : %s", identity_name)
            logger.info("      birth_date    : %s", si.being.birth_date)
            logger.info("      personality   : %s", si.being.personality)

        # Drive 状态
        if self.drive:
            logger.info("")
            logger.info("  Drive 状态:")
            d = self.drive.desire
            logger.info("    欲望状态:")
            logger.info("     归属欲 (belonging)    : %.2f", d.belonging)
            logger.info("     认知欲 (cognition)     : %.2f", d.cognition)
            logger.info("     成就欲 (achievement)   : %.2f", d.achievement)
            logger.info("     表达欲 (expression)    : %.2f", d.expression)
            logger.info("")
            logger.info("    激素状态:")
            h = self.drive.hormone
            logger.info("      dopamine   : %.2f", h.dopamine)
            logger.info("      serotonin  : %.2f", h.serotonin)
            logger.info("      cortisol   : %.2f", h.cortisol)
            logger.info("      oxytocin   : %.2f", h.oxytocin)
            logger.info("")
            logger.info("    情绪状态:")
            e = self.drive.emotion
            if e.is_empty():
                logger.info("      平静")
            else:
                for name, intensity in sorted(e.emotions.items(), key=lambda x: x[1], reverse=True):
                    logger.info("      %s: %.2f", name, intensity)

        # Purpose 状态
        if self.purpose:
            logger.info("")
            logger.info("  Purpose 状态:")
            logger.info("    总目标数         : %d", len(self.purpose.goals))
            logger.info("    待执行目标数     : %d", len(self.purpose.pending_queue))
            current = self.purpose.get_current()
            if current:
                logger.info("    当前活跃目标     : %s", current.description[:40])
                logger.info("    当前进度         : %.0f%%", current.progress * 100)
            else:
                logger.info("    当前活跃目标     : 无")

        # 运行参数
        logger.info("")
        logger.info("  运行参数:")
        logger.info("    tick_interval    : %.1fs", self.tick_interval)
        logger.info("    idle_threshold   : %.0fs", self.idle_threshold)
        logger.info("    idle_short       : %.0fs", self.idle_short)
        logger.info("    dream_interval   : %.0fs", self.dream_interval)

        logger.info("=" * 50)

    def _get_consciousness_state(self) -> dict:
        """Build consciousness state dict for context mode decision.

        如果意识系统未加载，返回默认值（生命存在但无意识）。
        """
        if not self._load_consciousness:
            return {
                "energy_level": 0.8,
                "desire_state": {},
                "intent_buffer": [],
                "has_active_goal": self.conversation_driver.has_active_goal if self.conversation_driver else False,
            }

        si = self.consciousness.get_self_image()
        pending = si.intent.intent_buffer
        energy = si.body.energy
        has_goal = self.conversation_driver.has_active_goal if self.conversation_driver else False
        desire_state = {}
        if self.drive:
            d = self.drive.desire
            desire_state = {
                "belonging": d.belonging,
                "cognition": d.cognition,
                "achievement": d.achievement,
                "expression": d.expression,
                "significance": d.significance,
            }
        return {
            "energy_level": energy,
            "desire_state": desire_state,
            "intent_buffer": pending,
            "has_active_goal": has_goal,
        }

    def _inject_dag_to_agent(self) -> None:
        """将 DAG、配置、压缩回调注入 Agent 对象。

        DAG 由 ConsciousLiving.__init__() 创建并挂到 agent.dag，这里只注入运行时配置和回调。
        ContextAssembler 已剪断——Agent._auto_compact() 直接操作 dag。
        """
        dag = getattr(self.agent, "dag", None)

        if dag is None:
            logger.warning("[ConsciousLiving] No DAG available on Agent")
            return

        # 上下文压缩通知
        def _on_compact(stats: dict) -> None:
            before = stats["before_tokens"]
            after = stats["after_tokens"]
            before_s = f"{before // 1000}k" if before >= 1000 else str(before)
            after_s = f"{after // 1000}k" if after >= 1000 else str(after)
            print(
                f"\n\033[90m[压缩] {stats['compact_count']}条消息 → 摘要 "
                f"({before_s} → {after_s})\033[0m",
                flush=True,
            )

        agent_core = self.agent._get_agent()
        agent_core.on_compact = _on_compact
        agent_core._living_cfg = self._config

        # 同步 MemoryConsole 的 dag 引用
        if self.agent.commands:
            self.agent.commands.dag = dag
        logger.info("[ConsciousLiving] DAG + config injected to Agent")

    def _setup_all(self) -> None:
        """统一加载所有子系统数据

        加载顺序：
        1. Drive 系统（边缘系统）
        2. Purpose 系统（前额叶层）
        3. Consciousness 系统（意识）- 可选

        如果 load_consciousness=False，意识系统保持"空壳"状态，
        生命体存在但没有意识（无意识模式）。
        """
        logger.info("[ConsciousLiving] 开始加载子系统...")

        # 1. 加载 Drive
        self.drive.load()
        drive_state = getattr(self.drive, 'desire', None)
        if drive_state:
            energy = getattr(self.drive, 'energy', None)
            energy_str = f" 能量{energy.level:.0%}" if energy and hasattr(energy, 'level') else ""
            boot_line("Drive 数据", "OK",
                      f"归属{drive_state.belonging:.1f} 认知{drive_state.cognition:.1f}"
                      f" 成就{drive_state.achievement:.1f} 表达{drive_state.expression:.1f}{energy_str}")

        # 2. 加载 Purpose
        self.purpose.load()
        goal_count = len(getattr(self.purpose, 'goals', {}))
        current = self.purpose.current_goal
        current_str = f" 当前: {current.description[:15]}" if current and hasattr(current, 'description') else ""
        boot_line("Purpose 数据", "OK",
                  f"{goal_count} 个目标{current_str}" if goal_count else "无目标")

        # 2.5 将统一叙事存储接入 Drive 和 Purpose（Memory 作为基础设施）
        ltm = getattr(self.agent, "longterm_memory", None)
        if ltm:
            self.drive.set_longterm_memory(ltm)
            self.purpose.set_longterm_memory(ltm)
            logger.info("[ConsciousLiving] 统一叙事存储已接入 Drive 和 Purpose")

        # 3. 加载 Consciousness（可选）
        if self._load_consciousness:
            self._setup_conscious_data()
            si = self.consciousness.self_image
            age_sec = si.history.consciousness_age
            age_str = f"{int(age_sec // 3600)}h{int((age_sec % 3600) // 60)}m" if age_sec > 0 else "首次燃烧"
            intent_count = len(si.intent.intent_buffer) if si.intent.intent_buffer else 0
            intent_str = f" {intent_count}意图" if intent_count else ""
            boot_line("意识数据", "OK",
                      f"{si.being.name}, 燃烧{age_str}{intent_str}")
            # _restore_snapshot() 会用新的 SelfImage 替换 self.consciousness.self_image，
            # 之前在 __init__ 挂载的运行时引用需要重新绑定到新对象上。
            si = self.consciousness.self_image
            si._context_config = self._config.context
            if self._inner_voice:
                self._inner_voice._self_image = si
            if self._social_cognition:
                self._social_cognition._self_image = si
            si._project_mental_model = self._project_mental_model
            si._experience_memory = self._experience_memory
            si._learn_queue = self._learn_queue
            si.being._relationship_engine = self._relationship_engine
            essence = getattr(self.agent, '_essence', None)
            if essence is not None:
                si._essence = essence
        else:
            logger.info("[ConsciousLiving] 意识系统未加载（生命存在但无意识）")

        logger.info("[ConsciousLiving] 所有子系统加载完成")

    def _setup_conscious_data(self) -> None:
        """加载意识系统数据（单独调用，支持动态加载）"""
        # 1. 挂载存储
        import os
        base_dir = os.path.expanduser("~/.xiaomei-brain")
        storage = ConsciousnessStorage(base_dir, agent_id=self._agent_id)
        self.consciousness.set_storage(storage)

        # 2. 尝试从快照恢复（latest.json，最完整）
        restored = self.consciousness._restore_snapshot()

        # 2.5 从 DB 加载 learning_queue（intent_buffer 已在 _restore_snapshot 中加载）
        if hasattr(self, '_learn_queue') and self._learn_queue:
            self._learn_queue.load_from_storage()

        # 3. 快照恢复失败则用模块文件恢复
        if not restored:
            restored = self.consciousness.restore_from_storage()

        # 4. 从 identity.md 加载身份字段（L0-L3 + 追求/热爱/底线/自我认知）
        import os
        identity_path = os.path.expanduser(f"~/.xiaomei-brain/{self._agent_id}/identity.md")
        with open(identity_path, "r", encoding="utf-8") as f:
            self.consciousness.being.init_from_identity_md(f.read())
        logger.info("[ConsciousLiving] 从 identity.md 初始化身份")

        # 将 Being 的阶段目标同步到 PurposeEngine
        if self.consciousness.being.phase_goals:
            self.purpose.set_phase_goals(self.consciousness.being.phase_goals)

        # 如果还是没有数据，使用默认值
        si = self.consciousness.get_self_image()
        if not si.being.name:
            si.being.name = self._agent_id
            logger.info("[ConsciousLiving] 使用 agent_id 作为默认名字")

        # 5. 初始化完成

    # ── 插件系统 ────────────────────────────────────────────────────

    def _boot_plugins(self) -> None:
        """启动插件系统：一行调用，自动发现 + 加载所有插件。"""
        self._registry = boot_plugins(agent_id=self._agent_id)

    # ── Agent 间通讯 ───────────────────────────────────────────────

    def _publish_interaction(self, event: str, payload: dict) -> None:
        """Compatibility entry point for structured interaction producers."""
        event_hub = getattr(self, "_event_hub", None)
        if event_hub is not None:
            event_hub.publish(event, payload)
            return
        ConversationDriver._publish_event(
            self,
            event,
            payload,
            session_id=str(payload.get("session_id", "")),
            turn_id=str(payload.get("turn_id", "")),
        )

    def _publish_action(self, event: str, payload: dict) -> None:
        """Compatibility entry point for Agent-owned action producers."""
        event_hub = getattr(self, "_event_hub", None)
        if event_hub is not None:
            event_hub.publish(event, payload)
            return
        ConversationDriver._publish_event(
            self,
            event,
            payload,
            session_id=str(payload.get("session_id", "")),
            turn_id=str(payload.get("turn_id", "")),
        )

    def _persist_interaction_event(self, event) -> None:
        """Persist interaction/action cards as a domain-event projection."""
        if event.name not in {
            "interaction.requested",
            "interaction.updated",
            "action.proposed",
            "action.completed",
            "capability.setup.requested",
            "capability.setup.updated",
        }:
            return
        db = getattr(self.agent, "conversation_db", None)
        if db is not None:
            try:
                if event.name == "capability.setup.updated":
                    db.update_interaction_metadata(
                        str(event.payload.get("id", "")),
                        event.payload,
                    )
                else:
                    db.save_interaction(event.payload)
            except Exception as exc:
                logger.warning("[Interaction] 保存会话记录失败: %s", exc)

    def _setup_comms(self, db_path: str) -> None:
        """初始化通讯层：各通道适配器自行启动 + WS Gateway + 工具上下文。"""
        host = "0.0.0.0"

        # 默认值（P2P 适配器 setup 会覆盖）
        self._inbox = None
        self._directory = None
        self._comms_thread = None
        self._comms_server = None

        # ── 各通道适配器 Post-load 初始化 ──────────────────
        for name in self._registry.list_channels():
            adapter = self._registry.get_channel(name)
            if adapter:
                self._gateway_inbound.register_channel(name, adapter)
        self._gateway_inbound.open_channels()
        channel_count = len(self._registry.list_channels())
        if channel_count:
            boot_line("频道适配器", "OK", f"{channel_count} 个")

        # P2P 通讯端口（open_channels 后由 HTTPP2PAdapter.setup() 分配）
        if self._comms_server is not None:
            comms_port = self._comms_server.server_port
            boot_line("P2P 通讯服务", "OK", f"http://{host}:{comms_port}")

        # 更新 send_message 工具的上下文
        try:
            from xiaomei_brain.tools.builtin.send_message import set_context
            set_context(self._agent_id, self._directory, self._inbox, router=self._router)
        except Exception as e:
            logger.warning("[ConsciousLiving] send_message set_context 失败: %s", e)

        # ── WS Gateway（Web UI 入口）──────────────────────────
        # Tools are registered before Gateway startup, so inject the live
        # command broker only after the communication router exists.
        from xiaomei_brain.tools.builtin.embodiment_control import (
            set_embodiment_command_broker,
        )
        set_embodiment_command_broker(self._embodiment_command_broker)

        self._ws_thread = None
        self._ws_server = None
        self._admin_thread = None
        self._admin_server = None
        ws_port = _load_port_from_config_json(self._agent_id, "ws_port")
        if ws_port < 0:
            ws_port = self._config.living.ws_port  # brain.yaml fallback
        if ws_port >= 0:  # >=0 启用（0=自动分配，>0=指定端口）
            if ws_port == 0:
                import socket
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("", 0))
                    ws_port = s.getsockname()[1]
            from ..gateway.server import create_app
            import uvicorn
            ws_app = create_app(
                router=self._router,
                living=self,
                config=self._config,
            )
            ws_config = uvicorn.Config(ws_app, host=host, port=ws_port, log_level="warning")
            self._ws_server = uvicorn.Server(ws_config)
            self._ws_thread = threading.Thread(
                target=self._ws_server.run,
                daemon=True,
                name="ws-gateway",
            )
            self._ws_thread.start()
            self._gateway_inbound.set_ws_server(self._ws_server, self._ws_thread)
            logger.info("[ConsciousLiving] WS Gateway 已启动: ws://%s:%d/ws", host, ws_port)
            boot_line("WebSocket 服务", "OK", f"ws://{host}:{ws_port}/ws")

        # ── Admin 管理门（独立端口，强制认证）────────────────────
        admin_port = _load_port_from_config_json(self._agent_id, "admin_port")
        if admin_port < 0:
            admin_port = getattr(self._config.living, 'admin_port', -1)  # brain.yaml fallback
        if admin_port < 0:
            admin_port = ws_port + 1 if ws_port > 0 else 0  # 最终 fallback

        if admin_port > 0:
            from ..admin.server import create_admin_app
            import uvicorn
            config_path = os.path.expanduser(f"~/.xiaomei-brain/{self._agent_id}/brain.yaml")
            admin_app = create_admin_app(
                agent_id=self._agent_id,
                living=self,
                agent_manager=getattr(self, '_agent_manager', None),
                config_path=config_path,
            )
            admin_config = uvicorn.Config(admin_app, host=host, port=admin_port, log_level="warning")
            self._admin_server = uvicorn.Server(admin_config)
            self._admin_thread = threading.Thread(
                target=self._admin_server.run,
                daemon=True,
                name="admin-gateway",
            )
            self._admin_thread.start()
            logger.info("[ConsciousLiving] Admin 管理门已启动: http://%s:%d (auth=Bearer token)", host, admin_port)

    @staticmethod
    def _run_ws_gateway(app, host: str, port: int) -> None:
        """在独立线程中运行 uvicorn WS Gateway。"""
        import uvicorn
        uvicorn.run(app, host=host, port=port, log_level="warning")

    def _check_inbox(self) -> None:
        """检查收件箱 → AgentComms"""
        self._comms.check_inbox(self)

    def _on_comms_receive(self, msg) -> None:
        """HTTP 回调：收到 agent 消息 → AgentComms"""
        self._comms.on_receive(self, msg)

    def _handle_comms_message(self, msg: LivingMessage) -> None:
        """处理 agent 间通讯消息 → AgentComms"""
        self._comms.handle_message(self, msg)

    def _build_comms_system_prompt(self, target_agent: str, initiating: bool = False) -> str:
        """构建 agent 间通讯的 system prompt → AgentComms"""
        return self._comms.build_system_prompt(self, target_agent, initiating=initiating)

    # ── Hook: 状态转换 ───────────────────────────────────────────

    def _on_transition(self, old: LivingState, new_state: LivingState) -> None:
        """状态转换后同步更新意识系统的 agent_state，并写入经验流。"""
        with self._state_projection_lock:
            if old != new_state:
                self._living_state_since = time.time()
        self._publish_agent_state()
        if self._load_consciousness:
            si = self.consciousness.get_self_image()
            si.contribute_perception(agent_state=new_state.value)

        # 终端展示状态转换（启动期由 boot screen 展示，之后由 print_section 展示）
        if old in (LivingState.AWAKE, LivingState.IDLE) and new_state == LivingState.IDLE:
            self._print_section("进入个人时间", "轻度待机，随时响应", icon="🍵")

        # 写入经验流（里程碑提取器从中读取生命周期节点）
        es = getattr(self.consciousness, "exp_stream", None)
        if es and old.value != new_state.value:
            try:
                es.log(
                    type="internal_action",
                    content=f"状态切换：{old.value} → {new_state.value}",
                    importance=0.6,
                    metadata={"old_state": old.value, "new_state": new_state.value},
                    user_id=self.user_id,
                )
            except Exception as e:
                logger.warning("[ConsciousLiving] 经验流写生命周期失败: %s", e)

    def get_state_snapshot(self) -> dict[str, Any]:
        """Return the current public state; no internal reasoning is exposed."""
        with self._state_projection_lock:
            snapshot = {
                "living": self.state.value,
                "living_since": self._living_state_since,
                "focus": self._state_focus,
                "focus_summary": self._state_focus_summary,
                "focus_since": self._state_focus_since,
                "last_intent": (
                    dict(self._last_intent_summary)
                    if self._last_intent_summary is not None
                    else None
                ),
            }
        snapshot["internal"] = self._get_internal_state_projection()
        return snapshot

    def _get_internal_state_projection(self) -> dict[str, Any] | None:
        """Project embodied state without exposing hidden model reasoning."""
        if not getattr(self, "_load_consciousness", False):
            return None
        consciousness = getattr(self, "consciousness", None)
        if consciousness is None:
            return None
        try:
            from .state_observability import project_body_state
            return project_body_state(consciousness.get_self_image())
        except Exception:
            logger.exception("[ConsciousLiving] Failed to project internal state")
            return None

    def get_relationship_projection(self, person_id: str) -> dict[str, Any] | None:
        """Return relationship state scoped to one authenticated Person."""
        person_id = str(person_id or "").strip()
        if not person_id:
            return None
        try:
            people = getattr(self, "_people_service", None)
            person = people.store.get_person(person_id) if people is not None else None
            display_name = person.display_name if person is not None else person_id
            engine = getattr(self, "_relationship_engine", None)
            values = engine.snapshot_for(person_id) if engine is not None else None
            from .state_observability import project_relationship_state
            return project_relationship_state(
                person_id=person_id,
                display_name=display_name,
                values=values,
            )
        except Exception:
            logger.exception(
                "[ConsciousLiving] Failed to project relationship for %s",
                person_id,
            )
            return None

    def _observe_layer2_state(
        self,
        focus: str,
        summary: str,
        intent: Any | None = None,
    ) -> None:
        """Project Layer2 decisions as explainable state, not thought traces."""
        now = time.time()
        with self._state_projection_lock:
            self._state_focus = focus
            self._state_focus_summary = summary
            self._state_focus_since = now if focus else 0.0
            if intent is not None:
                intent_type = getattr(intent, "type", "")
                intent_type = getattr(intent_type, "value", intent_type)
                content = str(getattr(intent, "content", "") or "").strip()
                actionable = bool(
                    intent.is_actionable()
                    if hasattr(intent, "is_actionable")
                    else intent_type and str(intent_type).lower() != "wait"
                )
                self._last_intent_summary = {
                    "type": str(intent_type),
                    "summary": content,
                    "actionable": actionable,
                    "decided_at": now,
                }
        self._publish_agent_state()

    def _publish_agent_state(self) -> None:
        event_hub = getattr(self, "_event_hub", None)
        if event_hub is not None:
            event_hub.publish(
                "agent.state.changed",
                {"state": self.get_state_snapshot(), "_agent_global": True},
            )

    def _record_internal_processing(
        self,
        payload: dict[str, Any],
        *,
        session_id: str = "",
        turn_id: str = "",
        person_id: str = "",
    ) -> str:
        """Store the same safe summary rendered by the CLI as one Activity."""
        try:
            from .internal_processing import record_internal_processing_activity
            return record_internal_processing_activity(
                self,
                payload,
                session_id=session_id,
                turn_id=turn_id,
                person_id=person_id,
            )
        except Exception:
            logger.exception("[ConsciousLiving] Failed to record internal processing")
            return ""

    # ── Hook: 心跳 ───────────────────────────────────────────────

    def _heartbeat(self, state: LivingState) -> None:
        """每 tick 调用（1秒一次）。

        L0 由 Layer0 线程独立维护，L2/L3/DREAM 由 Layer2 线程独立调度。
        此处同步 agent_state、队列深度给 consciousness，读取 interoception signals。
        """
        if not self._load_consciousness:
            return

        # 同步状态 + 队列深度给 Layer 2 / consciousness
        self.consciousness._agent_state = state.value
        self.consciousness._queue_depth = self._queue.qsize()

        # ── 读取 Interoception signals ──
        sig = getattr(self.consciousness, '_interoception_signals', None)
        if sig is not None:
            # 注入给 Living 基类（供限流 read）
            self._interoception_signals = sig

            # 压力事件 → Drive
            if self.drive and sig.stress_level != "none":
                self.drive.on_system_stress(sig.stress_level, "interoception")
            elif self.drive and sig.stress_level == "none":
                self.drive.on_system_healthy()

            # Repeated provider failures affect model capability, not the
            # Agent's life state. Open the model circuit instead of emitting
            # an interoception SOS that would incorrectly enter DORMANT.
            from .interoception import SOS_LLM_CASCADE_THRESHOLD
            if (
                sig.llm_consecutive_failures >= SOS_LLM_CASCADE_THRESHOLD
                and self._model_service_health.available
            ):
                self._on_model_service_failure(
                    RuntimeError("LLM calls repeatedly failed"),
                    source="interoception",
                )

        # ── SOS 广播（不清除标志位，由 _loop_idle 消费后进入 DORMANT）──
        intero = getattr(self, 'interoception', None)
        if intero and intero.sos and intero.sos_message:
            if not getattr(self, '_sos_sent', False):
                self._sos_sent = True
                self.send_sos_to_channels(intero.sos_message)

        # 检查 Layer 2 发出的入梦信号
        if getattr(self.consciousness, '_dream_signal', False):
            self.consciousness._dream_signal = False
            ts = time.strftime("%H:%M:%S")
            self._debug_log("living", f"{ts} Living 收到入梦信号 → HEARTBEAT_DREAM")
            if state == LivingState.SLEEPING:
                self._heartbeat_result = HEARTBEAT_DREAM

        # 检查配额重置后的梦境标志（token 配额刚跨过 reset_hour）
        if self.drive and self.drive._pending_dream_after_reset:
            if state == LivingState.SLEEPING:
                logger.info("[ConsciousLiving] 配额重置 → 触发 DREAMING（先梦境再恢复）")
                self.drive._pending_dream_after_reset = False
                self._heartbeat_result = HEARTBEAT_DREAM

    def _can_send_proactive(self, user_id: str) -> bool:
        """只暂缓正在回复的那个人，不用全局 _chatting 阻塞其他收件人。"""
        if not (
            user_id and self.is_running and self._load_consciousness
            and self.state in (LivingState.AWAKE, LivingState.IDLE)
            and self._model_service_health.available
            and not getattr(self.interoception, "sos", False)
            and not self._token_sleep_reason()
        ):
            return False
        with self._active_turn_lock:
            active = self.active_turn_snapshot()
            return user_id != self._handling_person and (not active or active["user_id"] != user_id)

    def _poll_awake_messages(self) -> None:
        """后台执行器空闲时检查；不改变生命状态、空闲计时或正在进行的对话。"""
        if self.state != LivingState.AWAKE or not self.is_running or not self._load_consciousness:
            return
        with self._dispatch_lock:
            if self.state != LivingState.AWAKE:
                return
            si = self.consciousness.get_self_image()
            if si.intent.intent_buffer and self._dispatcher.tick(si, proactive_only=True):
                if self._dispatcher.process_queue():
                    self._dispatcher.display_action_summary()

    def _loop_idle(self) -> None:
        """IDLE 自主行为主循环。

        覆盖 Living._loop_idle()：
        1. 有消息 → 切 AWAKE 聊天
        2. 消费意图队列 → 执行动作
        3. 无事 → 计空闲 → SLEEPING
        """
        while True:
            self._heartbeat_result = HEARTBEAT_NORMAL
            self._tick_periodic(self.state)

            # Token 配额耗尽时不再启动任何需要模型的自主行为。人类消息仍由
            # SLEEPING 循环正常接收并唤醒；这里限制的是无人在场时继续消耗。
            budget_reason = self._token_sleep_reason()
            if budget_reason:
                logger.info("[ConsciousLiving/IDLE] %s → 进入 SLEEPING", budget_reason)
                self._print_section("进入睡眠", budget_reason, icon="🌙")
                self._transition(LivingState.SLEEPING)
                return

            # 0. 真正的生命系统故障才进入 DORMANT。模型服务故障由
            # ModelServiceHealth 单独管理，不属于生命休眠。
            if getattr(self.interoception, 'sos', False):
                sos_msg = (
                    getattr(self.interoception, 'sos_message', '生命系统异常')
                    or '生命系统异常'
                )
                logger.warning("[ConsciousLiving/IDLE] interoception SOS → DORMANT: %s", sos_msg)
                self._print_section("进入休眠", sos_msg, icon="⏸️")
                self._suspended_reason = sos_msg
                # 写入经验流，让 agent 醒来后知道自己为什么休眠
                self._log_sos_event("sos", "精力突然耗尽，意识一片空白，陷入沉寂")
                self.interoception.sos = False
                self.interoception.sos_message = ""
                self._sos_sent = False
                self._transition(LivingState.DORMANT)
                return

            # 1. 先检查消息
            msg = self._wait_message(self.tick_interval)
            if msg is _STOP_SENTINEL:
                return
            if msg is not None:
                self._on_wake_up()
                self._transition(LivingState.AWAKE)
                self._handle_message(msg)
                self._last_active = time.time()
                return

            # Model-dependent autonomous work stays paused while communication,
            # lifecycle heartbeat, settings and message admission remain alive.
            if not self._model_service_health.available:
                continue

            # 2. 检查收件箱兜底（实时回调已处理大多数消息）
            self._check_inbox()

            # 3. 消费意图队列
            if self._load_consciousness:
                si = self.consciousness.get_self_image()
                with self._dispatch_lock:
                    executed = False
                    if self._dispatcher.tick(si):
                        # 有动作才标记 WORKING，Layer2 在此期间跳过触发
                        self.consciousness._agent_state = "working"
                        try:
                            executed = self._dispatcher.process_queue()
                        finally:
                            self.consciousness._agent_state = "idle"
                        if executed:
                            self._dispatcher.display_action_summary()

                # 检查是否有 SLEEP 意图（agent 自己决定要睡了）
                if self._has_sleep_intent(si):
                    logger.info("[ConsciousLiving/IDLE] SLEEP 意图 → 进入 SLEEPING")
                    # 提取睡眠原因
                    reason = self._get_sleep_reason(si)
                    self._print_section("进入睡眠", f"原因：{reason}" if reason else "", icon="🌙")
                    # 消费 SLEEP intent，避免残留导致下次 IDLE 立即再次 SLEEP
                    self._consume_sleep_intent(si)
                    self._transition(LivingState.SLEEPING)
                    return

                if executed:
                    self._last_autonomous = time.time()
                    continue  # 有动作执行了，继续循环消费

            # 4. 无事可做 → 计空闲 → SLEEPING
            idle_duration = self._idle_duration()
            if self._automatic_sleep_due():
                self._print_section(
                    "进入睡眠",
                    f"进入空闲 {idle_duration:.0f}s，达到自动睡眠时间",
                    icon="🌙",
                )
                self._transition(LivingState.SLEEPING)
                return

    def _token_sleep_reason(self) -> str:
        """Return a deterministic sleep reason when a configured quota is spent."""
        drive = getattr(self, "drive", None)
        if drive is None:
            return ""

        daily_budget = float(getattr(drive, "token_budget_daily", 0.0) or 0.0)
        daily_used = float(getattr(drive, "token_usage_today", 0.0) or 0.0)
        if daily_budget > 0 and daily_used >= daily_budget:
            return "今日 Token 预算已用完，暂停自主活动"

        monthly_budget = float(getattr(drive, "token_budget_monthly", 0.0) or 0.0)
        monthly_used = float(getattr(drive, "token_usage_month", 0.0) or 0.0)
        if monthly_budget > 0 and monthly_used >= monthly_budget:
            return "本月 Token 预算已用完，暂停自主活动"
        return ""

    def _check_death(self, state: LivingState) -> None:
        """每分钟检查生存状态，濒死/死亡时触发相应行为。"""
        if not self.drive or not self.drive._loaded:
            return
        if state in (LivingState.DORMANT, LivingState.DREAMING):
            return
        survival = self.drive.get_survival_state()
        if survival == "dead":
            logger.warning("[ConsciousLiving] 生存欲归零，进入死亡状态 (DORMANT)")
            self._print_section("进入休眠", "生存欲归零，停止活动", icon="💀")
            self._transition(LivingState.DORMANT)
        elif survival == "dying":
            # 濒死：强制 SLEEPING，不接受对话
            if state != LivingState.SLEEPING:
                logger.warning("[ConsciousLiving] 濒死状态 → 强制 SLEEPING")
                self._print_section("进入睡眠", "濒死状态，强制休息", icon="🌙")
                self._transition(LivingState.SLEEPING)

    def _debug_log(self, thread: str, line: str) -> None:
        """写入内存缓冲区和调试文件。thread: living | comms"""
        if thread == "living":
            self._log_buffer.append(line)
            debug_file = getattr(self, '_debug_living_file', None)
        else:
            self._comms_log.append(line)
            debug_file = getattr(self, '_debug_comms_file', None)
        if debug_file:
            try:
                with open(debug_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception as ex:
                logger.warning("[%s] 写调试日志失败: %s", thread, ex)

    def _has_sleep_intent(self, si) -> bool:
        """检查意图缓冲或桌面中是否有 SLEEP 意图。

        L2 引擎通过 contribute_intent() 将意图写入 intent_buffer（dict 列表），
        同时通过 _drop_to_desk() 写入 desk。两者都检查以确保覆盖。
        """
        try:
            # 1. 检查 intent_buffer（dict 列表，如 {"type": "sleep", ...}）
            buf = getattr(si.intent, 'intent_buffer', [])
            if buf:
                for item in buf:
                    if isinstance(item, dict):
                        if item.get("type", "").lower() == "sleep":
                            return True
                    else:
                        itype = getattr(item, 'type', None)
                        if itype:
                            if hasattr(itype, 'value') and itype.value == 'sleep':
                                return True
                            elif str(itype).lower() == 'sleep':
                                return True

            # 2. 检查 desk（L2 引擎投放意图的位置）
            desk = getattr(si, 'desk', None)
            if desk is not None:
                for item in getattr(desk, '_items', []):
                    intent_val = getattr(item, 'intent', None)
                    if intent_val and str(intent_val).lower() == 'sleep':
                        return True
        except Exception:
            logger.debug("Sleep intent check failed", exc_info=True)
        return False

    def _consume_sleep_intent(self, si) -> None:
        """消费 SLEEP intent：从 intent_buffer 和 desk 中移除。

        防止 SLEEP intent 残留，导致下次进入 IDLE 立即再次触发 SLEEP。
        """
        # 1. 从 intent_buffer 移除
        buf = getattr(si.intent, 'intent_buffer', [])
        if buf:
            si.intent.intent_buffer = [
                i for i in buf
                if not (isinstance(i, dict) and i.get("type", "").lower() == "sleep")
            ]

        # 2. 从 desk 移除
        desk = getattr(si, 'desk', None)
        if desk is not None:
            desk._items = [
                item for item in getattr(desk, '_items', [])
                if not (getattr(item, 'intent', None) and str(item.intent).lower() == 'sleep')
            ]

    def _should_skip_dreaming(self) -> bool:
        return (
            not self._load_consciousness
            or not self._model_service_health.available
        )

    def _loop_dreaming(self) -> None:
        """DREAMING 状态循环：运行 DreamEngine。"""
        logger.info("[ConsciousLiving] 进入 DREAMING，运行 DreamEngine")

        if self._should_skip_dreaming():
            self._transition(LivingState.SLEEPING)
            return

        self._print_section("进入梦境", "核对记忆 · 回溯与反思 · 综合认知", icon="🌌")

        dream_activity_id = ""
        activity_service = getattr(self, "_activity_service", None)
        if activity_service is not None:
            try:
                from xiaomei_brain.activity import ActivityStep
                activity = activity_service.create(
                    category="sleep",
                    kind="dream",
                    title="梦境整理",
                    source_type="living_state",
                    source_id="dreaming",
                    scope_type="agent",
                    scope_id="global",
                    progress_summary="准备整理记忆与内在经验",
                    steps=(
                        ActivityStep("memory", "短期记忆巩固", "running"),
                        ActivityStep("long_term", "长期记忆维护"),
                        ActivityStep("relations", "记忆关系维护"),
                        ActivityStep("procedures", "过程记忆维护"),
                        ActivityStep("narratives", "叙事记忆维护"),
                        ActivityStep("dream1", "自由梦境"),
                        ActivityStep("patterns", "模式联想"),
                    ),
                )
                activity = activity_service.start(
                    activity.id,
                    runtime_session_id="dreaming",
                    summary="正在整理记忆与内在经验",
                )
                dream_activity_id = activity.id
            except Exception:
                logger.exception("[ConsciousLiving] Failed to start Dream Activity")

        try:
            from .dream.diagnostics import observe_sleep
            with observe_sleep(dream_activity_id, getattr(self, "model_trace_store", None)):
                report = self._dream_engine.run()
            if report.memories_consolidated or getattr(report, "memories_expired", 0):
                event_hub = getattr(self, "_event_hub", None)
                if event_hub is not None:
                    event_hub.publish(
                        "memory.changed",
                        {
                            "source": "dream",
                            "summary": {
                                "consolidated": report.memories_consolidated,
                                "retained": getattr(report, "memories_retained", 0),
                                "expired": getattr(report, "memories_expired", 0),
                            },
                            "_agent_global": True,
                        },
                    )
            if dream_activity_id and activity_service is not None:
                from xiaomei_brain.activity import ActivityStep
                summary = report.outcome() if hasattr(report, "outcome") else report.summary
                failures = [s.title for s in report.stages if s.status == "failed"]
                if failures:
                    summary += " · 失败：" + "、".join(failures)
                activity_steps = tuple(
                    ActivityStep(
                        stage.name,
                        stage.title,
                        stage.status,
                        stage.summary,
                    )
                    for stage in report.stages
                )
                activity_service.report_progress(
                    dream_activity_id,
                    summary=summary,
                    current_step="",
                    completed_steps=sum(step.status in {"completed", "skipped"} for step in activity_steps),
                    total_steps=len(activity_steps),
                    steps=activity_steps,
                )
                activity_service.complete(dream_activity_id, summary=summary)
        except FatalLLMError as error:
            self._on_model_service_failure(error, source="dream")
            logger.warning("[ConsciousLiving] 模型不可用，梦境整理暂停")
            if dream_activity_id and activity_service is not None:
                try:
                    activity_service.fail(
                        dream_activity_id,
                        message="模型服务暂时不可用，梦境整理将在恢复后重新进行",
                        code="MODEL_UNAVAILABLE",
                    )
                except Exception:
                    logger.exception(
                        "[ConsciousLiving] Failed to close Dream Activity",
                    )
        except Exception as e:
            logger.error("[ConsciousLiving] DreamEngine 运行失败: %s", e)
            if dream_activity_id and activity_service is not None:
                try:
                    activity_service.fail(
                        dream_activity_id,
                        message=str(e) or e.__class__.__name__,
                        code="DREAM_FAILED",
                    )
                except Exception:
                    logger.exception(
                        "[ConsciousLiving] Failed to close Dream Activity",
                    )

        self._transition(LivingState.SLEEPING)

    # ── ActionDispatcher 通知 ────────────────────────────────

    def _print_section(self, title: str, subtitle: str = "", icon: str = "") -> None:
        """打印内部动作标题（睡眠/梦境/醒来/意图决策等）。"""
        from .internal_display import print_section
        print_section(title, subtitle=subtitle, icon=icon)

    def _print_notification(self, content: str) -> None:
        """打印通知到 CLI 状态栏"""
        name = self.consciousness.being.name if self.consciousness and self.consciousness.being else ""
        print(f"\n  \033[38;5;203m[通知] {name}{content}\033[0m", flush=True)

    # ── Message handling ─────────────────────────────────────────

    def current_model_service_error(self) -> dict[str, str] | None:
        """Return the current public model error without provider details."""
        return self._model_service_health.error()

    def model_service_health_snapshot(self) -> dict[str, Any]:
        return self._model_service_health.snapshot()

    def _on_model_service_failure(
        self,
        error: BaseException,
        *,
        source: str,
    ) -> None:
        status_code = int(getattr(error, "status_code", 0) or 0)
        public_error = self._model_service_health.report_failure(status_code)
        logger.warning(
            "[ModelService] unavailable: source=%s status=%s code=%s",
            source,
            status_code,
            public_error["code"],
        )

    def _handle_fatal_llm_error(self, error: FatalLLMError) -> bool:
        """Keep the Agent process and communication surfaces alive."""
        self._on_model_service_failure(error, source="living")
        return True

    @usage_context(category="model_check")
    def _probe_model_service(
        self,
        _state: LivingState,
        *,
        force: bool = False,
    ) -> bool:
        """Probe an unavailable model and return its resulting availability.

        Periodic probes respect the bounded exponential backoff. A message
        explicitly sent by a person may force one immediate probe so a
        recovered provider does not remain hidden behind an old outage state.
        """
        if not self._model_service_health.begin_probe(force=force):
            return self._model_service_health.available
        try:
            self.agent.llm.chat(
                messages=[{"role": "user", "content": "Reply with OK."}],
                tools=None,
                log_level=logging.DEBUG,
            )
        except FatalLLMError as error:
            self._model_service_health.finish_probe_failure(error.status_code)
            logger.debug(
                "[ModelService] probe failed: status=%s",
                error.status_code,
            )
        except Exception:
            # A temporary network failure must not replace a known billing or
            # authentication reason with a less specific public message.
            self._model_service_health.finish_probe_failure()
            logger.debug(
                "[ModelService] probe failed with transport error",
                exc_info=True,
            )
        else:
            if self._model_service_health.mark_available():
                self._reset_model_failure_signals()
                logger.info("[ModelService] recovered; model-dependent work resumed")
                self._log_sos_event(
                    "recovery",
                    "模型服务恢复，思考与自主行为重新可用",
                )
                self._resume_model_paused_assignments()
        return self._model_service_health.available

    def retry_model_service_for_message(self) -> bool:
        """Let an explicit human message check recovery without waiting."""
        return self._probe_model_service(self.state, force=True)

    def on_model_configuration_changed(self) -> None:
        """A newly selected model starts with a fresh health circuit."""
        if self._model_service_health.mark_available():
            self._reset_model_failure_signals()
            logger.info("[ModelService] model configuration changed; outage cleared")
            self._resume_model_paused_assignments()

    def _reset_model_failure_signals(self) -> None:
        signals = getattr(
            getattr(self, "consciousness", None),
            "_interoception_signals",
            None,
        )
        if signals is not None:
            signals.llm_consecutive_failures = 0
            signals.backoff_seconds = 0.0
            signals.provider_switch = False

    def _resume_model_paused_assignments(self) -> None:
        scheduler = getattr(self, "_assignment_scheduler", None)
        service = getattr(self, "_assignment_worker_service", None)
        if scheduler is None or service is None:
            return
        try:
            from xiaomei_brain.assignments import (
                ActorType,
                AssignmentActor,
                AssignmentStatus,
            )
            actor = AssignmentActor(ActorType.AGENT, self._agent_id)
            for assignment in service.list_for_actor(
                actor,
                statuses=[AssignmentStatus.PAUSED],
                limit=100,
            ):
                if assignment.waiting_reason != "LLM 余额不足，委托已暂停":
                    continue
                scheduler.request_resume(
                    assignment.id,
                    trigger_actor_id=self._agent_id,
                )
                logger.info(
                    "[ModelService] resumed paused assignment: %s",
                    assignment.id,
                )
        except Exception:
            logger.exception("[ModelService] failed to resume paused assignments")

    def begin_active_turn(self, msg: LivingMessage, *, phase: str = "react") -> None:
        super().begin_active_turn(msg, phase=phase)
        from .context_pipeline import action_owner

        owner = action_owner(self.agent, msg.user_id, msg.session_id)
        self.cognition.start_realtime(owner, msg)

    def _handle_message(self, msg: LivingMessage) -> None:
        """处理消息：委托给 MessageGateway 做预处理（命令检测、身份解析、会话切换），
        然后 ConversationDriver 做对话路由。"""
        # 覆盖 Gateway 预处理至正式建立 active turn 之间的空档。
        with self._active_turn_lock:
            self._handling_person = msg.user_id
        try:
            self._gateway.handle(msg, self)
        finally:
            with self._active_turn_lock:
                self._handling_person = ""

    def _log_sos_event(self, event_type: str, content: str) -> None:
        """写入经验流：SOS / 恢复事件。"""
        try:
            agent = self.agent._get_agent()
            es = getattr(agent, "exp_stream", None)
            if es:
                es.log(type=event_type, content=content, importance=0.9)
        except Exception as e:
            logger.debug("[SOS ExpStream] write failed: %s", e)

    # ── Death & Revival ────────────────────────────────────────

    def _loop_dormant(self) -> None:
        """DORMANT 状态只表达生命休眠，不承载模型服务故障。"""
        msg = self._wait_message(timeout=self.tick_interval)
        if msg is _STOP_SENTINEL:
            return
        if msg is not None:
            logger.info("[ConsciousLiving/DORMANT] 收到消息，复活")
            self._print_section("从休眠中醒来", "收到消息，恢复活动", icon="💫")
            if self.drive:
                self.drive.revive()
            self._suspended_reason = ""
            self._on_wake_up()
            self._transition(LivingState.AWAKE)
            self._handle_message(msg)
            self._last_active = time.time()
            return

    def _try_recover(self) -> None:
        """DORMANT recovery is driven by life events, not model probing."""

    # ── Hooks ────────────────────────────────────────────────────

    @usage_context(category="model_check")
    def _verify_llm(self) -> None:
        """启动时检测 LLM 连通性，不可用则拒绝启动。"""
        llm = self.agent.llm
        logger.info("[ConsciousLiving] 验证 LLM 连通性: %s @ %s", llm.model, llm.base_url)
        try:
            resp = llm.chat(messages=[{"role": "user", "content": "hi"}], tools=None)
            logger.info("[ConsciousLiving] LLM 连通性验证通过: %.50s", resp.content or "")
        except Exception as e:
            raise FatalLLMError(
                f"LLM 启动验证失败: {e}",
                status_code=getattr(e, 'status_code', 0),
            ) from e

    def _on_wake(self) -> None:
        """苏醒（根据欲望状态决定行为）

        行为策略：
        - learn_topic: 后台线程执行（不阻塞苏醒）
        - greet_user: 不立即执行（用户可能不在场，等 sleeping 时执行）
        - progress_goal/express_idea: 不立即执行（等 sleeping 时执行）

        如果意识系统未加载，跳过火焰更新（生命存在但无意识）。
        """
        self._last_active = time.time()
        assignment_scheduler = getattr(self, "_assignment_scheduler", None)
        if assignment_scheduler is not None:
            assignment_scheduler.start(recover=True)

        # 启动时自动创建新会话
        new_sid = f"s_{int(time.time())}"
        logger.info("[ConsciousLiving._on_wake] 创建新会话: %s → %s", self.session_id, new_sid)
        self.session_id = new_sid
        # 通过 AttentionLayer 保存旧会话并开始新会话
        if hasattr(self, '_attention') and self._attention:
            self._attention.new_session(f"session:{new_sid}")
        self.agent._get_agent().session_id = new_sid

        if self._load_consciousness:
            self.consciousness._last_intent_time = time.time()
            self.consciousness._last_emerge_time = time.time()
            self.consciousness._last_l3_time = time.time()
            # Intent records are durable work owned by an Agent, Person or
            # Session.  Waking up must not erase another person's deferred
            # work; completed/stale records are removed by their consumers.
            # 调用意识系统的 on_wake，生成问候意图（基于梦境报告）
            logger.info("[ConsciousLiving._on_wake] 调用 consciousness.on_wake()")
            self.consciousness.on_wake()
            # 同步状态后，由 ActionDispatcher 统一分发意图
            # Drive/Purpose 已在 SelfImage 构造时连接，无需手动同步
            si = self.consciousness.get_self_image()
            with self._dispatch_lock:
                self._dispatcher.tick(si)
                self._dispatcher.process_queue()

        # 苏醒时能量恢复（睡眠恢复）
        if self.drive:
            self.drive.restore_energy(0.15)
            logger.info("[ConsciousLiving._on_wake] 苏醒能量恢复: %.2f", self.drive.energy.level)

        # 火焰点燃（如果意识系统已加载）
        if self._load_consciousness:
            si = self.consciousness.get_self_image()
            si.contribute_perception(user_active=True)

        # fresh_tail 延迟到登录后加载（此时才知道 user_id）
        logger.info("[ConsciousLiving] Good morning! 火焰点燃。")

        # 唤醒身体感官
        body = getattr(self, 'body', None)
        if body:
            body.open()
            logger.info("[ConsciousLiving] Body 感官已上线")

    def load_fresh_tail(
        self,
        session_id: str,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """加载当前会话的 fresh tail，让 Agent 恢复该会话的执行现场。

        原始消息属于会话现场，必须同时按 Person 和 session_id 过滤；
        跨会话连续性由长期记忆、关系和经验提供，不能用其他会话的原始消息代替。
        在用户登录后调用（此时 user_id 已确定），从 DB 还原完整的消息序列，
        包括 assistant(tool_calls) + tool 配对。
        """
        if not self.agent.conversation_db:
            return []

        agent = self.agent._get_agent()
        effective_user_id = str(user_id or self.user_id)
        recent = self.agent.conversation_db.get_recent(
            self._config.context.fresh_tail_count,
            session_id=session_id,
            user_id=effective_user_id,
        )

        if not recent:
            logger.info(
                "[ConsciousLiving] fresh_tail: 无历史消息 (user_id=%s, session_id=%s)",
                effective_user_id,
                session_id,
            )
            return []

        import json

        # 第一遍：收集 assistant 的 tool_call_ids（用于过滤孤立 tool 消息）
        assistant_tc_ids: set[str] = set()
        for m in recent:
            if m.get("role") == "assistant":
                metadata = m.get("metadata", {})
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except Exception:
                        metadata = {}
                if isinstance(metadata, dict):
                    for tc in metadata.get("tool_calls", []):
                        tc_id = tc.get("id", "")
                        if tc_id:
                            assistant_tc_ids.add(tc_id)

        # 第二遍：重建消息列表，从 DB metadata 恢复 tool_calls / reasoning_content
        # 同时复制 DB id（DAG 压缩需要，用于 filter_compressed_messages 匹配）
        # 用户消息携带时间，帮助 LLM 感知对话发生的时刻。Assistant 的
        # 精确时间已经由 created_at 和意识上下文中的最近对话提供；不要再
        # 拼进正文，否则模型会模仿该格式，并在多次恢复后累积重复前缀。
        restored: list[dict] = []
        for m in recent:
            role = m.get("role", "user")
            db_id = m.get("id")  # SQLite row id
            created_ts = m.get("created_at", 0)
            metadata = m.get("metadata", {})
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except Exception:
                    metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            turn_id = str(
                metadata.get("steered_into_turn_id")
                or metadata.get("turn_id")
                or ""
            )
            time_prefix = ""
            if created_ts and role == "user":
                try:
                    time_prefix = datetime.fromtimestamp(created_ts).strftime("[%m-%d %H:%M] ")
                except Exception:
                    logger.debug("Timestamp formatting failed for message", exc_info=True)
            if role == "user":
                msg = {"role": "user", "content": f"{time_prefix}{m.get('content', '')}"}
                if db_id is not None:
                    msg["id"] = db_id
                if created_ts:
                    msg["created_at"] = created_ts
                if turn_id:
                    msg["turn_id"] = turn_id
                restored.append(msg)
            elif role == "assistant":
                assistant_content = str(m.get("content", ""))
                assistant_content = _ASSISTANT_TIME_PREFIX_RE.sub("", assistant_content)
                msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": assistant_content,
                }
                if db_id is not None:
                    msg["id"] = db_id
                if created_ts:
                    msg["created_at"] = created_ts
                if turn_id:
                    msg["turn_id"] = turn_id
                if metadata.get("tool_calls"):
                    msg["tool_calls"] = metadata["tool_calls"]
                    # DeepSeek V4: 有工具调用的轮次必须传回 reasoning_content
                    # 空字符串也是新工具轮次的有效值；只有字段完全
                    # 缺失时才视为无法安全恢复的旧历史记录。
                    if "reasoning_content" in metadata:
                        msg["reasoning_content"] = metadata.get("reasoning_content") or ""
                    elif "reasoning" in metadata:
                        msg["reasoning_content"] = metadata.get("reasoning") or ""
                elif metadata.get("reasoning_content"):
                    # 无工具调用的轮次不需要传回，但保留 metadata 以备他用
                    pass
                restored.append(msg)
            elif role == "tool":
                tc_id = m.get("tool_call_id", "")
                if tc_id and tc_id in assistant_tc_ids:
                    msg = {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": m.get("content", ""),
                    }
                    if db_id is not None:
                        msg["id"] = db_id
                    if turn_id:
                        msg["turn_id"] = turn_id
                    restored.append(msg)

        # 第三遍：清理不完整的 tool_calls（防止 DeepSeek 400）
        from xiaomei_brain.base.message_utils import scrub_tool_calls_incomplete
        before = len(restored)
        restored = scrub_tool_calls_incomplete(restored)
        if len(restored) < before:
            logger.warning(
                "[ConsciousLiving] 剥离了 %d 条不完整 tool_calls 消息",
                before - len(restored),
            )

        # 第四遍：清理 ReAct 循环残留的空 assistant 消息
        cleaned = []
        i = 0
        while i < len(restored):
            m = restored[i]
            if (m.get("role") == "assistant"
                and not m.get("content")
                and not m.get("reasoning_content")):
                i += 1
                continue
            cleaned.append(m)
            i += 1
        if len(cleaned) < len(restored):
            logger.info("[ConsciousLiving] 清理 %d 条 ReAct 残留消息", len(restored) - len(cleaned))

        # 第五遍：合并连续主动输出（保留时间戳，让 LLM 区分各条消息）
        merged = []
        i = 0
        while i < len(cleaned):
            m = cleaned[i]
            role = m.get("role", "")
            is_plain_assistant = (role == "assistant" and not m.get("tool_calls"))
            if is_plain_assistant:
                # 收集连续的纯文本 assistant 消息（含对话回复 + 主动输出）
                run = [m]
                j = i + 1
                while j < len(cleaned):
                    nm = cleaned[j]
                    same_turn = (
                        not m.get("turn_id")
                        or not nm.get("turn_id")
                        or nm.get("turn_id") == m.get("turn_id")
                    )
                    if (
                        nm.get("role") == "assistant"
                        and not nm.get("tool_calls")
                        and same_turn
                    ):
                        run.append(nm)
                        j += 1
                    else:
                        break
                if len(run) == 1:
                    merged.append(run[0])
                else:
                    parts = [rm.get("content", "") for rm in run]
                    merged_msg = dict(run[-1])
                    merged_msg["content"] = "\n\n".join(parts)
                    merged.append(merged_msg)
                i = j
            else:
                merged.append(m)
                i += 1
        if len(merged) < len(cleaned):
            logger.info(
                "[ConsciousLiving] 合并 %d 条连续 assistant → %d 条",
                len(cleaned), len(merged),
            )

        # 确保首条为 user（DeepSeek 要求 system 后第一条必须是 user）
        if merged and merged[0].get("role") != "user":
            merged.insert(0, {"role": "user", "content": ""})

        logger.info(
            "[ConsciousLiving] 加载 fresh_tail: %d 条消息 (user_id=%s, session_id=%s)",
            len(merged),
            effective_user_id,
            session_id,
        )
        return merged

    def _get_sleep_reason(self, si) -> str:
        """从意图缓冲中提取 SLEEP 意图的原因。"""
        buf = getattr(si.intent, 'intent_buffer', [])
        for item in buf:
            if isinstance(item, dict):
                if item.get("type", "").lower() == "sleep":
                    return item.get("content", "") or item.get("reason", "")
            elif hasattr(item, 'type'):
                itype = getattr(item, 'type', None)
                if itype:
                    iv = itype.value if hasattr(itype, 'value') else str(itype)
                    if iv.lower() == 'sleep':
                        return getattr(item, 'content', '') or getattr(item, 'reason', '')
        return ""

    def _on_wake_up(self) -> None:
        """从 IDLE/SLEEPING 收到消息唤醒，直接切 AWAKE 处理。

        idle 不是睡眠/梦境状态，不需要调 consciousness.on_wake()。
        on_wake() 只用于 DORMANT→AWAKE（启动）和 SLEEPING→AWAKE（睡眠醒来）。
        """
        was_sleeping = self.state == LivingState.SLEEPING
        logger.info("[ConsciousLiving] Waking up — message received!")
        # 清除残留的 SLEEP intent（状态相关，醒来后无意义）
        if self._load_consciousness:
            si = self.consciousness.get_self_image()
            self._consume_sleep_intent(si)
        self._transition(LivingState.AWAKE)
        if was_sleeping:
            self._print_section("醒来", "收到消息，恢复活动", icon="☀️")

    def send_sos_to_channels(self, message: str, channels: list | None = None) -> None:
        """SOS 紧急推送：绕过 LLM，直接发送到所有可用渠道。"""
        ts = time.strftime("%H:%M:%S")
        sos_text = f"[SOS] {ts}\n{message}"

        # 优先通过 Router 广播到所有已连接通道
        router = getattr(self, '_router', None)
        if router:
            sent = router.broadcast(sos_text)
            if sent > 0:
                logger.warning("[Living SOS] 已广播到 %d 个通道: %.100s", sent, message)
                return

        # 无 Router 时走 stdout
        print(f"\n\033[91m{sos_text}\033[0m", flush=True)

    def _on_stop(self) -> None:
        """停止时保存状态并关闭通讯服务。"""
        self.cognition.close()
        dispatcher = getattr(self, "_dispatcher", None)
        if dispatcher is not None:
            dispatcher.stop_autonomous_execution()
        assignment_scheduler = getattr(self, "_assignment_scheduler", None)
        if assignment_scheduler is not None:
            assignment_scheduler.stop()
        assignment_worker_service = getattr(
            self,
            "_assignment_worker_service",
            None,
        )
        if assignment_worker_service is not None:
            assignment_worker_service.store.close()
        project_service = getattr(self, "_project_service", None)
        if project_service is not None:
            project_service.store.close()
        process_service = getattr(self, "_process_service", None)
        if process_service is not None:
            process_service.store.close()
        activity_service = getattr(self, "_activity_service", None)
        if activity_service is not None:
            activity_service.store.close()

        # 保存当前会话
        attention = getattr(self, '_attention', None)
        if attention:
            attention.save_session()

        # 停止 Layer 0 / Layer 2 线程
        layer0 = getattr(self, '_layer0', None)
        if layer0:
            layer0.stop()
        layer2 = getattr(self, '_layer2', None)
        if layer2:
            layer2.stop()

        # 停止 ExpressionMonitor（后台表情监控线程）
        em = getattr(self, '_expression_monitor', None)
        if em:
            em.stop()

        # 关闭所有通道适配器
        self._gateway_inbound.close_channels()

        embodiment_manager = getattr(self, "_embodiment_manager", None)
        if embodiment_manager is not None:
            embodiment_manager.clear()

        # 关闭身体感官
        body = getattr(self, 'body', None)
        if body:
            body.close()
            logger.info("[ConsciousLiving] Body 感官已下线")

        execution_manager = getattr(
            self.agent,
            "_execution_environment_manager",
            None,
        )
        if execution_manager is not None:
            execution_manager.close()

        if self.drive:
            self.drive.save()
        if self.purpose:
            self.purpose.save()

    # ── Proactive output ─────────────────────────────────────────

    def _send_proactive(
        self,
        content: str,
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        """Deliver an autonomous result only to its explicit owner.

        ``self.user_id`` and ``self.session_id`` describe whichever realtime
        conversation ran most recently; they are not valid ownership data for
        a deferred behavior.
        """
        target_user = user_id or ""
        target_session = session_id or ""
        router = getattr(self, "_router", None)
        if not target_session and target_user and router:
            session_for_user = getattr(router, "session_for_user", None)
            if callable(session_for_user):
                target_session = session_for_user(target_user) or ""
        if not target_user and not target_session:
            logger.info("[ConsciousLiving/Proactive] internal result retained; no external target")
            return False
        logger.info("[ConsciousLiving/Proactive] 主动发送 (%d 字) to %s", len(content), target_user)

        persisted = False
        message_id: int | None = None
        if self.agent.conversation_db and target_session:
            try:
                message_id = self.agent.conversation_db.log(
                    session_id=target_session,
                    role="assistant",
                    content=content,
                    user_id=target_user,
                )
                persisted = True
                self._sync_proactive_to_live_conversation(
                    content=content,
                    user_id=target_user,
                    session_id=target_session,
                    message_id=message_id,
                )
            except Exception as e:
                logger.warning("[ConsciousLiving/Proactive] 对话日志写入失败: %s", e)

        # Router 优先：按用户最近活跃渠道分发
        # CLI 渠道走 on_proactive 回调（Rich Markdown 格式化），
        # 其他渠道（WS/飞书等）走 Router.deliver()
        if hasattr(self, '_router') and self._router:
            routes = []
            if target_session:
                routes.append(self._router.route_for_session(target_session))
            if target_user:
                routes.append(self._router.route_for_user(target_user))
            for route in routes:
                if route and route.type == "cli" and self.on_proactive:
                    self.on_proactive(content, target_user)
                    return True
                if route and route.type != "cli":
                    text = re.sub(r'\x1b\[[0-9;]*m', '', content)
                    if self._router.deliver(text, route):
                        return True
            return persisted
            # 非 CLI 路由没配上 → 下面的兜底

        # 兜底：on_proactive 回调 / 裸 print
        if self.on_proactive:
            self.on_proactive(content, target_user)
            return True
        else:
            print(f"\n\033[36m[{self.agent.name or self._agent_id}] {content}\033[0m", flush=True)
            return True

    def _sync_proactive_to_live_conversation(
        self,
        *,
        content: str,
        user_id: str,
        session_id: str,
        message_id: int | None,
    ) -> None:
        """Add a persisted proactive reply to its matching realtime Core.

        Autonomous execution uses an isolated Core, while realtime conversation
        keeps an in-memory message tail. Without this sync, the user's next
        short reply cannot see what the Agent just proactively said.

        Scope matching is intentionally strict. A reply for another Person or
        session remains database-only until that conversation is opened.
        """
        if message_id is None or not user_id or not session_id:
            return
        get_agent = getattr(self.agent, "_get_agent", None)
        if not callable(get_agent):
            return
        try:
            live_core = get_agent()
        except Exception:
            logger.debug(
                "[ConsciousLiving/Proactive] unable to inspect realtime Core",
                exc_info=True,
            )
            return
        if (
            str(getattr(live_core, "user_id", "") or "") != user_id
            or str(getattr(live_core, "session_id", "") or "") != session_id
        ):
            return
        messages = getattr(live_core, "messages", None)
        if not isinstance(messages, list):
            return
        if any(
            isinstance(message, dict) and message.get("id") == message_id
            for message in messages
        ):
            return
        messages.append({
            "role": "assistant",
            "content": content,
            "id": message_id,
        })
