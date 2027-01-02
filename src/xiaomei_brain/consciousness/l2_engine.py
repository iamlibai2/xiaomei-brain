"""L2Engine: L2 轻度加柴引擎（DMN — 内心独白）。

从 Consciousness 中抽取，独立管理 L2 的两次 LLM 调用流程：
- 调用 1：意图决策（ReAct + 工具）
- 调用 2：意识涌现（内心独白 + DOUBT）

Social cognition（EVENTS/PERCEPTION/SIGNAL）已拆到 metacognition/social_cognition.py。
Narrative Memory（NARR）已拆到 RoundScheduler._invoke_narrative_learn()。

输入：SelfImage 状态 + 触发 context
输出：Intent + 内心独白
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .intent import Intent, IntentType, create_wait_intent, normalize_intent_record
from .context_pipeline import action_owner, build_simple_context
from xiaomei_brain.prompts import L2_EMERGENCE_PROMPT, L2_EMERGENCE_FORMAT_APPENDIX

if TYPE_CHECKING:
    from .core import Consciousness, ConsciousnessReport

logger = logging.getLogger(__name__)


class L2Engine:
    """L2 轻度加柴引擎（DMN — 内心独白）。

    持有 Consciousness 引用，负责 L2 的完整生命周期：
    intent_react → parse → emergence_react → split_doubt → store

    Social cognition（EVENTS/PERCEPTION/SIGNAL → Drive）已拆到 SocialCognition。

    拥有独立的 Agent 实例（_l2_agent），与 Layer 1 的 Agent 隔离：
    - 独立的 messages / session_id / tool_call_buffer
    - 只注册探索类工具（dag_expand / dag_search / web_search / thought_search / being）
    - 不写 ConversationDB，不触发记忆提取
    """

    # 探索类工具白名单
    EXPLORE_TOOL_NAMES: set[str] = {"dag_expand", "dag_search", "web_search", "thought_search", "being", "check_inbox"}
    MAX_DECISION_SCOPES = 10
    MESSAGES_PER_DECISION_SCOPE = 8

    # These intents eventually send a message to a concrete Person.  An
    # Agent-scoped version has no valid delivery target and must not enter the
    # executable intent buffer.
    _PERSON_DIRECTED_INTENTS = {
        IntentType.GREET,
        IntentType.CARE,
        IntentType.EXPRESS,
        IntentType.TALK,
    }

    # Reserved vocabulary whose execution semantics have not been implemented.
    # Keep the enum/API stable, but do not let these records accumulate in the
    # live action queue until a real consumer exists.
    _INACTIVE_INTENTS = {
        IntentType.REMIND,
        IntentType.RECALL,
        IntentType.ACT,
        IntentType.DREAM,
        # Temporarily disabled: autonomous learning is expensive and long
        # running, and currently causes the behavior executor to back up.
        IntentType.LEARN,
    }

    def __init__(self, consciousness: Consciousness) -> None:
        self._c = consciousness
        self._l2_agent: Any = None  # 独立 Agent 实例（懒加载）
        self._learn_queue = None  # LearningQueue（由 ConsciousLiving 注入）
        self._wild_observer: Any = None  # WildObserver（懒加载）
        self._mission_service: Any = None  # MissionService（由 ConsciousLiving 注入）
        self.cognition = None

    # ── WildObserver ──────────────────────────────────────

    def _observe(
        self, context: str, drive_snapshot: dict, intent: Any,
        emergence_text: str, doubts: list[dict],
    ) -> None:
        """被动记录一次 L2 观测数据。不改变任何逻辑。"""
        try:
            if self._wild_observer is None:
                from .wild_observer import WildObserver
                self._wild_observer = WildObserver(self._c._agent_id)

            agent_core = self._c.agent._get_agent()
            user_name = getattr(agent_core, 'user_display_name', '')

            self._wild_observer.observe_l2(
                context=context,
                drive_snapshot=drive_snapshot,
                intent=intent,
                emergence_text=emergence_text,
                doubts=doubts,
                user_name=user_name,
            )
        except Exception as e:
            logger.debug("[L2Engine] WildObserver failed: %s", e)

    # ── L2 独立 Agent ───────────────────────────────────────

    def _get_l2_agent(self) -> Any:
        """懒加载 L2 专用 Agent 实例。

        与 Layer 1 的 Agent 完全隔离：
        - 独立的 messages / session_id / tool_call_buffer
        - 只注册探索类工具
        - 共享 LLM 客户端（线程安全，只做 HTTP 请求）
        """
        from ..agent.core import Agent
        from ..tools.registry import ToolRegistry

        c = self._c
        if self._l2_agent is not None and not hasattr(c, "agent"):
            return self._l2_agent

        agent_instance = c.agent  # AgentInstance
        main_agent = agent_instance._get_agent()  # core Agent
        if self._l2_agent is not None:
            self._sync_execution_context(self._l2_agent, main_agent)
            return self._l2_agent

        # 创建探索类工具专用 ToolRegistry
        l2_tools = ToolRegistry()
        agent_tools = getattr(agent_instance, "tools", None)
        if agent_tools:
            for name in self.EXPLORE_TOOL_NAMES:
                tool = agent_tools.get(name)
                if tool:
                    l2_tools.register(tool)
                    logger.debug("[L2Engine] 注册工具: %s", name)

        # 创建独立 Agent
        self._l2_agent = Agent(
            llm=main_agent.llm,
            tools=l2_tools,
            system_prompt="",
            max_steps=12,
        )
        self._l2_agent.session_id = "l2-internal"
        self._l2_agent.user_id = c._agent_id
        self._sync_execution_context(self._l2_agent, main_agent)

        logger.info(
            "[L2Engine] 独立 Agent 已创建: session=%s, tools=%d",
            self._l2_agent.session_id,
            len(l2_tools.list_tools()),
        )
        return self._l2_agent

    @staticmethod
    def _sync_execution_context(runtime: Any, main_agent: Any) -> None:
        """Keep the isolated L2 Core inside this Agent's execution boundary."""
        for attribute in (
            "tool_execution_environment",
            "tool_workspace_root",
            "tool_working_directory",
            "tool_output_root",
            "tool_writable_roots",
            "tool_read_only_roots",
        ):
            setattr(runtime, attribute, getattr(main_agent, attribute, None))

    # ── 公共入口 ─────────────────────────────────────────────

    def tick(self, context: str) -> ConsciousnessReport:
        """[已废弃] 执行一次 L2 tick（意图决策 + 内心独白合体）。

        全代码库零调用。实际流程中 Layer2 拆分调用：
        - tick_intent(): 只做意图决策
        - tick_emergence(): 只做内心独白

        调用 1：意图决策 — inject_consciousness() + 意图指令
        调用 2：意识涌现 — inject_consciousness() + 内心独白 + DOUBT
        """
        c = self._c
        c._last_intent_time = time.time()
        c._last_emerge_time = time.time()

        # 刷新意识记忆窗口
        c._refresh_memory_window()

        # ── 观测：捕获 L2 前的 Drive 快照（不干预，只记录）──
        drive_snapshot = {}
        if c.self_image:
            bo = c.self_image.body
            drive_snapshot = {
                "energy": bo.energy,
                "emotion": bo.mood,
                "emotion_intensity": bo.emotion_intensity,
                "belonging": bo.desire_belonging,
                "cognition": bo.desire_cognition,
                "achievement": bo.desire_achievement,
                "expression": bo.desire_expression,
            }

        llm = getattr(c.agent, "llm", None)
        emergence_text = ""
        intent = None
        doubts: list[dict] = []
        decision_scopes = self._decision_scopes()

        if llm:
            try:
                # ── 调用 1：意图决策（ReAct + 工具）──────────────
                intent_response = self._call_intent_react(
                    context,
                    decision_scopes=decision_scopes,
                )
                intent = self._parse_intent_response(intent_response, require_action=True)
                logger.debug("[Consciousness L2] 意图决策: %s", intent_response[:200])

                if c.drive:
                    c.drive.consume_energy(0.01)

                # Desire starvation makes the model's chosen intent urgent.
                # It must not rewrite the intent type: doing so leaves the
                # original parameters attached to a different executor (for
                # example LEARN + learn_topic becoming PROGRESS).
                if intent and context.startswith("desire_starvation_"):
                    self._mark_desire_intent_urgent(context, intent)

                # ── 调用 2：意识涌现（带探索工具）────────────
                agent_core = self._c.agent._get_agent()
                user_name = getattr(agent_core, 'user_display_name', '这位用户')

                # ── 欲望冲突检测：多欲望高 + 能量低 → 内在张力 ──
                conflict_desc = ""
                if c.self_image:
                    bo = c.self_image.body
                    desires = [
                        ("归属欲", bo.desire_belonging),
                        ("认知欲", bo.desire_cognition),
                        ("成就欲", bo.desire_achievement),
                        ("表达欲", bo.desire_expression),
                    ]
                    high = [(n, v) for n, v in desires if v > 0.65]
                    if len(high) >= 2 and bo.energy < 0.4:
                        names = "、".join(f"{n}({v:.0%})" for n, v in high)
                        conflict_desc = (
                            f"你的{names}都很高，但能量只有{bo.energy:.0%}。"
                            f"这种矛盾让你感到内在的拉扯——想要多个方向同时前进，但力不从心。"
                        )

                emergence_prompt = self._build_l2_prompt(
                    context, user_name=user_name, conflict=conflict_desc,
                )
                emergence_text, reasoning_list = self._call_emergence_react(llm, emergence_prompt)

                if c.drive:
                    c.drive.consume_energy(0.02)

                # 分离时间感知
                emergence_text, temporal_sense = self._split_temporal(emergence_text)
                if temporal_sense and c.self_image:
                    c.self_image.mind.temporal_sense = temporal_sense
                    logger.info("[Consciousness L2] 时间感知: %s", temporal_sense)

                # 分离自我不确定感
                emergence_text, doubts = self._split_doubt(emergence_text)
                if doubts:
                    c.self_image.contribute_self_doubts(doubts)
                    logger.info("[Consciousness L2] 自我不确定: %d 条", len(doubts))

                # 终端展示内心独白（推理 dim + 正文 Rich Markdown 灰绿）
                if reasoning_list or emergence_text:
                    from .internal_display import C_DIM, RESET, print_section, print_markdown
                    print_section("内心独白", icon="✨")
                    for r in reasoning_list:
                        print(f"\033[2m{r}{RESET}", flush=True)
                    if emergence_text:
                        display_text = self._strip_narr(emergence_text)
                        print_markdown(display_text, style="color(144)")

                # 清空累积变化
                c.history.last_llm_fuel_time = time.time()

                # 清空 PACE 反射缓冲
                if c.self_image.mind.pace_reflections:
                    consumed = len(c.self_image.mind.pace_reflections)
                    c.self_image.mind.pace_reflections = []
                    logger.info("[Consciousness L2] 已消费 %d 条 PACE 反射", consumed)
            except Exception as e:
                logger.warning("[Consciousness L2] LLM调用失败: %s", e)

        intent = self._prepare_intent_for_buffer(
            intent,
            decision_scopes=decision_scopes,
        )
        self._finalize_decision_scopes(intent, decision_scopes)

        # 存入意图缓冲
        if intent and intent.is_actionable():
            if c.self_image is not None:
                c.self_image.contribute_intent(intent.to_dict())
            # LEARN 意图的 TOPIC 也加入学习队列（持久化，不依赖立即触发）
            if intent.type == IntentType.LEARN:
                learn_topic = (intent.params or {}).get("learn_topic", "")
                if learn_topic and self._learn_queue is not None:
                    ok = self._learn_queue.add(
                        topic=learn_topic,
                        reason=intent.content or "L2 意图决策",
                        priority=0.7,
                        source="user_need",
                    )
                    if ok:
                        logger.info("[Consciousness L2] LEARN TOPIC 入队: %s", learn_topic)

        # 生成报告
        report = self._build_report(context, emergence_text, intent)
        c._last_report = report

        # 存储
        if c._storage:
            c._storage.save(report)

        # 写入意识涌现 → inner_thought + consciousness_stream
        self._store_emergence(emergence_text)

        # Narrative Memory 已拆到 RoundScheduler._invoke_narrative_learn()
        # via ConversationDriver，不再从 L2 emergence 生成 NARR 块

        # ── Desk: 把 L2 的分析扔上桌面 ─────────────────
        self._drop_to_desk(context, intent, emergence_text)

        # ── Experience Stream: 记录内部思考 ───────────
        self._log_to_experience_stream(context, intent, emergence_text)

        # ── WildObserver: 被动记录，不干预 ─────────────
        self._observe(context, drive_snapshot, intent, emergence_text, doubts)

        return report

    def tick_intent(self, context: str) -> Intent | None:
        """只做意图决策，不跑内心独白。用于 anomaly 等只需决策的场景。"""
        c = self._c
        c._last_intent_time = time.time()

        # 观测快照
        drive_snapshot = {}
        if c.self_image:
            bo = c.self_image.body
            drive_snapshot = {
                "energy": bo.energy,
                "emotion": bo.mood,
                "emotion_intensity": bo.emotion_intensity,
                "belonging": bo.desire_belonging,
                "cognition": bo.desire_cognition,
                "achievement": bo.desire_achievement,
                "expression": bo.desire_expression,
            }

        llm = getattr(c.agent, "llm", None)
        intent = None
        decision_scopes = self._decision_scopes()

        if llm:
            try:
                intent_response = self._call_intent_react(
                    context,
                    decision_scopes=decision_scopes,
                )
                intent = self._parse_intent_response(intent_response, require_action=True)
                logger.debug("[Consciousness L2] 意图决策: %s", intent_response[:200])

                if c.drive:
                    c.drive.consume_energy(0.01)

                # Desire starvation only makes the chosen intent urgent; it
                # never changes the intent's execution semantics.
                if intent and context.startswith("desire_starvation_"):
                    self._mark_desire_intent_urgent(context, intent)
            except Exception as e:
                logger.warning("[Consciousness L2] 意图决策失败: %s", e)

        # A failed decision isn't WAIT. Leave its pending conversations intact.
        intent = self._prepare_intent_for_buffer(
            intent,
            decision_scopes=decision_scopes,
        )
        self._finalize_decision_scopes(intent, decision_scopes)

        # 存入意图缓冲
        if intent and intent.is_actionable():
            if c.self_image is not None:
                c.self_image.contribute_intent(intent.to_dict())
            if intent.type == IntentType.LEARN:
                learn_topic = (intent.params or {}).get("learn_topic", "")
                if learn_topic and self._learn_queue is not None:
                    self._learn_queue.add(
                        topic=learn_topic,
                        reason=intent.content or "L2 意图决策",
                        priority=0.7,
                        source="user_need",
                    )

        # 后处理
        self._drop_to_desk(context, intent, "")
        self._log_to_experience_stream(context, intent, "")

        report = self._build_report(context, "", intent)
        c._last_report = report
        if c._storage:
            c._storage.save(report)

        self._observe(context, drive_snapshot, intent, "", [])

        return intent

    def tick_emergence(self, context: str) -> str:
        """只做内心独白，不跑意图决策。用于 periodic 等需要自我表达的场景。"""
        c = self._c
        c._refresh_memory_window()

        drive_snapshot = {}
        if c.self_image:
            bo = c.self_image.body
            drive_snapshot = {
                "energy": bo.energy,
                "emotion": bo.mood,
                "emotion_intensity": bo.emotion_intensity,
                "belonging": bo.desire_belonging,
                "cognition": bo.desire_cognition,
                "achievement": bo.desire_achievement,
                "expression": bo.desire_expression,
            }

        llm = getattr(c.agent, "llm", None)
        emergence_text = ""
        doubts: list[dict] = []

        if llm:
            try:
                agent_core = c.agent._get_agent()
                user_name = getattr(agent_core, 'user_display_name', '这位用户')

                conflict_desc = ""
                if c.self_image:
                    bo = c.self_image.body
                    desires = [
                        ("归属欲", bo.desire_belonging),
                        ("认知欲", bo.desire_cognition),
                        ("成就欲", bo.desire_achievement),
                        ("表达欲", bo.desire_expression),
                    ]
                    high = [(n, v) for n, v in desires if v > 0.65]
                    if len(high) >= 2 and bo.energy < 0.4:
                        names = "、".join(f"{n}({v:.0%})" for n, v in high)
                        conflict_desc = (
                            f"你的{names}都很高，但能量只有{bo.energy:.0%}。"
                            f"这种矛盾让你感到内在的拉扯——想要多个方向同时前进，但力不从心。"
                        )

                emergence_prompt = self._build_l2_prompt(context, user_name=user_name, conflict=conflict_desc)
                emergence_text, reasoning_list = self._call_emergence_react(llm, emergence_prompt)

                if c.drive:
                    c.drive.consume_energy(0.02)

                # 分离时间感知
                emergence_text, temporal_sense = self._split_temporal(emergence_text)
                if temporal_sense and c.self_image:
                    c.self_image.mind.temporal_sense = temporal_sense
                    logger.info("[Consciousness L2] 时间感知: %s", temporal_sense)

                # 分离自我不确定感
                emergence_text, doubts = self._split_doubt(emergence_text)
                if doubts:
                    c.self_image.contribute_self_doubts(doubts)
                    logger.info("[Consciousness L2] 自我不确定: %d 条", len(doubts))

                # 终端展示内心独白（推理 dim + 正文 Rich Markdown 灰绿）
                if reasoning_list or emergence_text:
                    from .internal_display import C_DIM, RESET, print_section, print_markdown
                    print_section("内心独白", icon="✨")
                    for r in reasoning_list:
                        print(f"\033[2m{r}{RESET}", flush=True)
                    if emergence_text:
                        display_text = self._strip_narr(emergence_text)
                        print_markdown(display_text, style="color(144)")

                c._state_buffer.clear()
                c.history.last_llm_fuel_time = time.time()

                if c.self_image.mind.pace_reflections:
                    consumed = len(c.self_image.mind.pace_reflections)
                    c.self_image.mind.pace_reflections = []
                    logger.info("[Consciousness L2] 已消费 %d 条 PACE 反射", consumed)
            except Exception as e:
                logger.warning("[Consciousness L2] 内心独白失败: %s", e)
            finally:
                # 一次 LLM 调用就是一次完整的涌现尝试。无论正文为空还是调用
                # 失败，都消费本轮素材，不用相同状态在下个 cooldown 后重试。
                c._state_buffer.clear()

        # 后处理
        self._store_emergence(emergence_text)
        narr_count = self._store_narr_blocks(emergence_text)
        c._last_emergence_stored = 1 if emergence_text else 0
        c._last_emergence_narr = narr_count
        c._last_emergence_doubt = len(doubts)

        self._drop_to_desk(context, None, emergence_text)
        self._log_to_experience_stream(context, None, emergence_text)

        report = self._build_report(context, emergence_text, None)
        c._last_report = report
        if c._storage:
            c._storage.save(report)

        self._observe(context, drive_snapshot, None, emergence_text, doubts)

        return emergence_text

    # ── 调用 1：意图决策 ─────────────────────────────────────

    def _decision_scopes(self) -> list[dict[str, Any]]:
        """Include live work even before the first completed exchange."""
        getter = getattr(self._c, "pending_intent_scopes", None)
        if callable(getter):
            scopes = list(getter() or [])
        else:
            user_id = str(getattr(self._c, "_last_interaction_user_id", "") or "")
            session_id = str(getattr(self._c, "_last_interaction_session_id", "") or "")
            scopes = [{"user_id": user_id, "session_id": session_id}] if user_id and session_id else []
        candidates = [
            dict(scope) for scope in scopes
            if scope.get("user_id") and scope.get("session_id")
            and action_owner(self._c.agent, scope["user_id"], scope["session_id"])
        ][:self.MAX_DECISION_SCOPES]
        if self.cognition is None:
            return candidates
        live = self.cognition.realtime_key()
        # A quiet scene is not a second inbox. In particular a shared memory
        # owner is not an addressable Person; never guess a spokesperson.
        if not candidates:
            people = {person.person_id for person in self._person_candidates()}
            for owner, session in self.cognition.decision_keys():
                if (owner, session) == live or owner not in people:
                    continue
                if action_owner(self._c.agent, owner, session) != owner:
                    continue
                candidates.append({"user_id": owner, "session_id": session, "focus_only": True})
                if len(candidates) >= self.MAX_DECISION_SCOPES:
                    break
        if live and not any((s["user_id"], s["session_id"]) == live for s in candidates):
            if action_owner(self._c.agent, *live):
                candidates.insert(0, {"user_id": live[0], "session_id": live[1], "live_only": True})
        return candidates[:self.MAX_DECISION_SCOPES]

    def _pending_decisions(self, scopes: list[dict[str, Any]]) -> str:
        """Queue entries are not completion or delivery receipts."""
        slot = getattr(getattr(self._c, "self_image", None), "intent", None)
        sessions = {(s["user_id"], s["session_id"]) for s in scopes}
        people = {person for person, session in sessions
                  if action_owner(self._c.agent, person, session) == person}
        lines = []
        for raw in list(getattr(slot, "intent_buffer", ()) or ()):
            row = normalize_intent_record(raw)
            person, session = row["user_id"], row["session_id"]
            kind = row["scope_type"]
            if kind == "session" and (person, session) not in sessions:
                continue
            if kind == "person" and person not in people:
                continue
            params = row["params"]
            label = params.get("action") or params.get("mission_id") or row.get("content") or ""
            lines.append(f"- {person or '自身'} / {session or '-'} | {row.get('type')} | {str(label)[:200]}")
        if not lines:
            return ""
        return "\n已决定、仍在队列中（可能正在执行，不代表已完成）：\n" + "\n".join(lines[:12]) + "\n"

    def _call_intent_react(
        self,
        context: str,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        decision_scopes: list[dict[str, Any]] | None = None,
    ) -> str:
        """通过 L2 独立 Agent 的 ReAct 循环进行意图决策（探索类工具，静默）。"""
        c = self._c
        l2_agent = self._get_l2_agent()

        scopes = list(decision_scopes or [])
        if not scopes and user_id and session_id:
            scopes = [{"user_id": user_id, "session_id": session_id}]

        # The common frame is neutral when several scenes compete. Their
        # memories and activity receipts are rendered inside each scene.
        only = scopes[0] if len(scopes) == 1 else {}
        scoped_user_id = only.get("user_id")
        scoped_session_id = only.get("session_id")
        system_prompt = build_simple_context(
            c, mode="intent", user_id=scoped_user_id, session_id=scoped_session_id,
            cognitive_space=self.cognition, user_input=only.get("last_user_message") or "",
        )
        logger.info(
            "[Consciousness] 意图决策上下文: scopes=%d person=%s session=%s",
            len(scopes),
            scoped_user_id or "agent",
            scoped_session_id or "multi/none",
        )
        question = self._build_intent_prompt(
            context,
            has_goal=bool(c.purpose and c.purpose.get_current() is not None),
            context_user_id=scoped_user_id or "",
            context_session_id=scoped_session_id or "",
            decision_scopes=scopes,
            dream_signal=dict(getattr(c, "_dream_followup_signal", {}) or {}),
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": question},
        ]

        logger.info("[Consciousness] ReAct 意图决策开始, sys_len=%d, q_len=%d",
                    len(system_prompt), len(question))

        # 提示用户意图决策开始（silent 模式下 react_nodb 不打印 header）
        from .internal_display import print_section
        print_section("意图决策", icon="🧠")

        t0 = time.time()
        try:
            result = l2_agent.react_nodb(
                messages=messages, max_steps=12, label="intent", silent=True,
                cancel_check=self._c._cancel_check,
                final_instruction=(
                    "请根据已有信息，按原格式先写决策说明，再用 ---INTENT--- 单独一行分隔，"
                    "下一行从 INTENT: 开始填写决定。不要再调用工具。"
                ),
            )
            elapsed = time.time() - t0
            logger.info("[Consciousness] ReAct 意图决策完成, elapsed=%.1fs, result_len=%d",
                        elapsed, len(result))
            # CLI 展示决策说明，结构化结论由 Layer2 统一展示。
            self._print_intent_display(result)
            return result
        except Exception as e:
            from xiaomei_brain.llm.client import LLMError
            if isinstance(e, LLMError) and e.retryable:
                logger.warning("[Consciousness] ReAct 意图决策: 网络异常，跳过本次")
            else:
                logger.error("[Consciousness] ReAct 意图决策失败: %s", e, exc_info=True)
            return ""
        finally:
            # A dream observation participates in one decision only.  The
            # decision may choose WAIT; Dream1 itself never retries or acts.
            c._dream_followup_signal = {}

    def _build_intent_prompt(
        self,
        context: str,
        has_goal: bool = False,
        goal_memories: list[dict] | None = None,
        context_user_id: str = "",
        context_session_id: str = "",
        decision_scopes: list[dict[str, Any]] | None = None,
        dream_signal: dict[str, Any] | None = None,
    ) -> str:
        """Read the current projection; legacy goal_memories are never evidence."""
        scopes = list(decision_scopes or [])
        if not scopes and context_user_id and context_session_id:
            scopes.append({"user_id": context_user_id, "session_id": context_session_id})

        # LEARN is intentionally absent while autonomous learning is paused.
        intents = "wait / greet / care / express / work / talk / create_mission"
        mission_signals = (
            self._mission_service.due_signals(limit=10)
            if self._mission_service is not None
            else []
        )
        mission_candidates = self._mission_decision_candidates(
            context_user_id=context_user_id,
            context_session_id=context_session_id,
            decision_scopes=decision_scopes,
        )
        if mission_candidates or mission_signals:
            intents += " / advance_mission"
        if has_goal:
            intents += " / progress"
        intents += " / reflect / sleep"
        prompt = (
            "现在由你决定要不要行动。结合仍在关注的事、对方实际说过的话、自己的状态、"
            "已经承担的责任和做过的事，选此刻最合适的一项。没有必要行动时可以等待。\n"
            f"本次审视的触发信号：{context or '无'}。信号和身体数值只供参考，不指定行动。\n"
            "关注说明为什么会想到它，并不证明事实成立、对方有要求或已授权。"
            "记忆索引中提到的查阅方式供执行时参考，此刻只可使用已提供的工具。"
            "分清不同人物与会话；不要把一个现场的内容用于另一个现场。"
            "对照队列、执行结果和交付回执，留意事情是否已经做过、正在做、仍缺条件，或有了新变化。"
            "实时对话也可能正在做这件事。判断还需要什么，不必重复安排；工具执行过不代表整件事完成。"
            "完成不等于送达；没有记录也不证明没有做过。\n"
            "wait 等待；greet 问候；care 关心；express 表达；talk 交流；reflect 反思；sleep 睡眠。\n"
            "work 是一次性自主工作，可为自己或特定人物做。把能直接交给执行者的一件事写在 ACTION，"
            "说明对象、要做什么和期望成果，不要把理由当任务。\n"
            "create_mission 是提出一项新的长期责任，先进入准备和讨论，不自动获得发布、付费或不可逆操作权限。\n"
            f"可选意图：{intents}\n"
        )
        if dream_signal:
            signal_reason = str(dream_signal.get("reason") or "").strip()
            signal_kind = str(dream_signal.get("kind") or "").strip()
            signal_user = str(dream_signal.get("user_id") or "").strip()
            prompt += (
                "\n醒后观察信号（仅供判断，不代表已经决定行动）：\n"
                f"- 类型：{signal_kind or '未分类'}\n"
                f"- 原因：{signal_reason or '无'}\n"
                f"- 可能相关人物：{signal_user or '未确定'}\n"
            )
        if has_goal:
            purpose = getattr(self._c, "purpose", None)
            goal = purpose.get_current() if purpose else None
            prompt += f"\n当前目标：{getattr(goal, 'description', '') or '已有目标'}。progress 表示推进该目标。\n"
        if mission_candidates:
            due_ids = {
                str(signal.get("mission_id") or "")
                for signal in mission_signals
            }
            prompt += "\n<相关长期Mission>\n"
            prompt += (
                "这些是当前真实存在的长期责任，不是执行命令。结合当前对话、进展、等待条件和"
                "你自己的判断，决定本次行动是否属于其中一项。\n"
            )
            for mission in mission_candidates:
                status = getattr(mission.status, "value", str(mission.status))
                due = mission.id in due_ids
                next_run = self._format_mission_time(mission.next_run_at)
                waiting_for = "; ".join(
                    str(item.get("description") or item.get("key") or "").strip()
                    for item in mission.waiting_for
                    if str(item.get("description") or item.get("key") or "").strip()
                ) or "-"
                prompt += (
                    f"\nMISSION_ID: {mission.id}\n"
                    f"  标题: {mission.title}\n"
                    f"  状态: {status} | 到期信号: {'有' if due else '无'} | "
                    f"优先级: {mission.priority:.2f}\n"
                    f"  责任人物: {mission.accountable_person_id or 'Agent自身'} | "
                    f"来源会话: {mission.origin_session_id or '-'}\n"
                    f"  长期目标: {mission.objective[:300]}\n"
                    f"  最近进展: {(mission.progress_summary or '尚未推进')[:500]}\n"
                    f"  等待原因: {(mission.waiting_reason or '-')[:300]}\n"
                    f"  等待条件: {waiting_for[:500]}\n"
                    f"  建议下次时间: {next_run}\n"
                )
            prompt += (
                "\n如果当前行动是在延续其中一项长期责任，选择 advance_mission 并填写准确的 "
                "MISSION_ID；即使行动由刚收到的对话触发、尚未出现定时到期信号，也可以根据现场"
                "自主选择。只有确实与现有 Mission 无关的一次性工作才选择 work。"
                "状态为 waiting 时，先判断新对话或新事实是否值得重新进入一次 Run；若条件仍不满足，"
                "可以不推进。你可以在输出结构化结论前修正自己的初步选择。\n"
                "</相关长期Mission>\n"
            )
        elif mission_signals:
            # Compatibility fallback for lightweight MissionService test doubles.
            prompt += "\n可推进的长期 Mission（候选信号，不代表必须执行）：\n"
            for signal in mission_signals:
                prompt += (
                    f"  - {signal['mission_id']} | {signal['title']} | "
                    f"priority={signal['priority']:.2f} | "
                    f"最近进展：{signal['progress_summary'] or '尚未推进'}\n"
                )
        people = self._person_candidates()
        if people:
            prompt += "\n可联系人物：\n" + "\n".join(
                f"- {person.person_id} | {person.display_name}" for person in people
            ) + "\n"
        if len(scopes) == 1 and self.cognition is not None:
            own = self.cognition.for_action("global", "")
            if own:
                prompt += "\n自身关注（不属于下列人物）：" + own.prompt(integrated=True) + "\n"
        if scopes:
            prompt += self._render_decision_scope_candidates(scopes)
        prompt += self._pending_decisions(scopes)
        prompt += (
            "\n先用第一人称自由写一段决策说明，让读者了解你此刻注意到了什么，"
            "哪些经历、当前进展、对方的处境或自身状态影响了选择，为什么现在适合行动或等待。"
            "只谈实际有关的因素，即使决定等待也请说明原因。这段说明不是发给对方的消息。\n"
            "然后在 ---INTENT--- 分隔符后输出一项结构化决定。分隔符独占一行，"
            "下一行必须保留 INTENT: 字段名。各字段独占一行，不适用填 -；MESSAGE 放在最后，可多行。\n"
            "---INTENT---\n"
            "INTENT: <意图类型>\n"
            "REASON: <理由，一句话>\n"
            "ACTION: <仅 work 必填，具体行动和完成目标>\n"
            "TARGET_USER: <主动消息或人物工作填 person_id，自身工作填 ->\n"
            "TARGET_SESSION: <源于某个现场时，填与人物配对的会话 ID>\n"
            "MISSION_ID: <推进已有责任时填对应 ID>\n"
            "MISSION_TITLE: <创建时填标题>\n"
            "MISSION_OBJECTIVE: <创建时填长期目标>\n"
            "MESSAGE: <仅 greet、care、express、talk 填可直接发给对方的完整正文>\n"
        )
        return prompt

    def _mission_decision_candidates(
        self,
        *,
        context_user_id: str = "",
        context_session_id: str = "",
        decision_scopes: list[dict[str, Any]] | None = None,
        limit: int = 50,
    ) -> list[Any]:
        """Expose the Agent's whole actionable Mission desk to L2.

        Person and Session identify the isolated execution site after a
        Mission is selected.  They influence ranking here, but must never hide
        responsibilities owned by the same Agent.
        """
        service = self._mission_service
        list_missions = getattr(service, "list", None) if service is not None else None
        if not callable(list_missions):
            return []
        try:
            missions = list_missions(limit=50)
        except Exception as exc:
            logger.debug("[Consciousness L2] 读取 Mission 候选失败: %s", exc)
            return []

        people = {str(context_user_id or "").strip()}
        sessions = {str(context_session_id or "").strip()}
        for scope in decision_scopes or []:
            people.add(str(scope.get("user_id") or "").strip())
            sessions.add(str(scope.get("session_id") or "").strip())
        people.discard("")
        sessions.discard("")

        candidates = []
        for mission in missions:
            status = getattr(mission.status, "value", str(mission.status))
            if status not in {"active", "waiting"}:
                continue
            candidates.append(mission)

        now = time.time()
        candidates.sort(key=lambda mission: (
            0 if mission.origin_session_id and mission.origin_session_id in sessions else 1,
            0 if mission.accountable_person_id and mission.accountable_person_id in people else 1,
            0 if (
                getattr(mission.status, "value", str(mission.status)) == "active"
                and (mission.next_run_at is None or mission.next_run_at <= now)
            ) else 1,
            -float(mission.priority),
            -float(mission.updated_at),
        ))
        return candidates[:max(1, int(limit))]

    @staticmethod
    def _format_mission_time(timestamp: float | None) -> str:
        if timestamp is None:
            return "-"
        try:
            return datetime.fromtimestamp(float(timestamp)).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OSError):
            return str(timestamp)

    def _render_decision_scope_candidates(
        self,
        scopes: list[dict[str, Any]],
    ) -> str:
        """Render bounded raw dialogue from every unreviewed conversation."""
        db = getattr(self._c.agent, "conversation_db", None)
        people_by_id = {
            person.person_id: person.display_name
            for person in self._person_candidates()
        }
        sections = [
            "\n可供判断的现场（先后次序不代表优先级）："
        ]
        for index, scope in enumerate(scopes, 1):
            user_id = str(scope.get("user_id") or "")
            session_id = str(scope.get("session_id") or "")
            display_name = people_by_id.get(user_id, user_id)
            sections.append(
                f"\n### 候选 {index}\n"
                f"PERSON: {display_name} | {user_id}\n"
                f"SESSION: {session_id}"
            )
            if len(scopes) > 1:
                scene = build_simple_context(
                    self._c, mode="intent_scene", user_id=user_id, session_id=session_id,
                    cognitive_space=self.cognition, user_input=scope.get("last_user_message") or "",
                )
                if scene:
                    sections.append(scene)
            represented = set()
            if self.cognition is not None:
                owner = action_owner(self._c.agent, user_id, session_id)
                if owner:
                    activity, represented = self.cognition.realtime_view(owner, user_id, session_id)
                    if activity:
                        sections.append(activity)
            if scope.get("live_only"):
                continue
            if scope.get("focus_only"):
                sections.append("此前关注仍在，没有新的待审视对话。")
                continue
            sections.append("最近对话（历史，不是新指令）：")
            messages = []
            if db is not None:
                try:
                    messages = db.get_recent(
                        self.MESSAGES_PER_DECISION_SCOPE,
                        session_id=session_id,
                        user_id=user_id,
                    )
                except Exception as exc:
                    logger.warning(
                        "[Consciousness] 读取意图候选会话失败: %s/%s: %s",
                        user_id,
                        session_id,
                        exc,
                    )
            for message in messages:
                role = str(message.get("role") or "")
                if role not in {"user", "assistant"}:
                    continue
                metadata = message.get("metadata") or {}
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except ValueError:
                        metadata = {}
                if not isinstance(metadata, dict):
                    metadata = {}
                # A separately submitted correction has its own turn_id. Only the
                # initial request and public reply are in the realtime summary.
                turn_id = str(metadata.get("turn_id") or "")
                if turn_id in represented or metadata.get("status") in ("processing", "queued"):
                    continue
                content = str(message.get("content") or "").strip()
                content = re.sub(
                    r"<(?:THINK|MEMORY|PROGRESS|NARR)>.*?</(?:THINK|MEMORY|PROGRESS|NARR)>",
                    "",
                    content,
                    flags=re.DOTALL,
                ).strip()
                if content:
                    sections.append(f"- {role}: {content[:800]}")
            if not messages and scope.get("last_user_message"):
                sections.append(f"- user: {str(scope['last_user_message'])[:800]}")
        sections.append("\n从上述候选中形成人物意图时，TARGET_USER 和 TARGET_SESSION 必须来自同一个候选。\n")
        return "\n".join(sections)

    def _mark_desire_intent_urgent(self, context: str, intent: Intent) -> None:
        """Raise urgency without changing the model's chosen action."""
        if not intent.is_actionable():
            return
        self._c.intent_slot.urgent_intents.add(intent.type.value)
        logger.info(
            "[Consciousness L2] 欲望饥渴提升意图紧迫度: %s（异常=%s）",
            intent.type.value,
            context,
        )

    def _person_candidates(self) -> list[Any]:
        """Return active Persons that L2 may address, most recent first."""
        service = getattr(self._c.agent, "people_service", None)
        store = getattr(service, "store", None)
        if store is None:
            return []
        try:
            return list(store.list_people(status="active"))[:20]
        except Exception:
            logger.exception("[Consciousness L2] 读取可联系人物失败")
            return []

    def _finalize_decision_scopes(
        self,
        intent: Intent | None,
        scopes: list[dict[str, Any]],
    ) -> None:
        """Consume only conversation candidates actually reviewed by L2."""
        scopes = [scope for scope in scopes if not scope.get("focus_only") and not scope.get("live_only")]
        if not scopes or intent is None:
            return
        params = intent.params or {}
        target = (str(params.get("user_id") or ""), str(params.get("session_id") or ""))
        if intent.type != IntentType.WAIT:
            scopes = [s for s in scopes if (s["user_id"], s["session_id"]) == target]
            if not scopes:
                return
        consume = getattr(self._c, "consume_intent_scopes", None)
        if callable(consume):
            consume(scopes)
        elif intent.type != IntentType.WAIT:
            consume_one = getattr(self._c, "consume_intent_scope", None)
            if callable(consume_one):
                consume_one(*target)

    def _prepare_intent_for_buffer(
        self,
        intent: Intent | None,
        *,
        context_user_id: str = "",
        context_session_id: str = "",
        decision_scopes: list[dict[str, Any]] | None = None,
    ) -> Intent | None:
        """Resolve a Person-directed intent before it becomes executable."""
        if intent is None:
            return None
        if intent.type in self._INACTIVE_INTENTS:
            logger.info(
                "[Consciousness L2] 保留但暂不入队的意图: %s",
                intent.type.value,
            )
            self._c.intent_slot.urgent_intents.discard(intent.type.value)
            return None
        if intent.type == IntentType.ADVANCE_MISSION:
            mission_id = str((intent.params or {}).get("mission_id") or "").strip()
            if not mission_id or self._mission_service is None:
                logger.warning("[Consciousness L2] 放弃无 Mission ID 的 ADVANCE_MISSION")
                return None
            try:
                mission = self._mission_service.require(mission_id)
            except KeyError:
                logger.warning("[Consciousness L2] 放弃不存在的 Mission: %s", mission_id)
                return None
            if mission.status.value not in {"active", "waiting"}:
                logger.info("[Consciousness L2] Mission 当前不可进入工作现场: %s (%s)", mission_id, mission.status.value)
                return None
            params = dict(intent.params or {})
            params.update({
                "mission_id": mission.id,
                "user_id": mission.accountable_person_id,
                "session_id": mission.origin_session_id,
                "scope_type": (
                    "session" if mission.accountable_person_id and mission.origin_session_id
                    else "person" if mission.accountable_person_id
                    else "agent"
                ),
            })
            return Intent(
                type=intent.type,
                priority=intent.priority,
                content=intent.content,
                trigger_time=intent.trigger_time,
                source=intent.source,
                params=params,
            )
        if intent.type == IntentType.CREATE_MISSION:
            params = intent.params or {}
            if not str(params.get("mission_objective") or intent.content or "").strip():
                logger.warning("[Consciousness L2] 放弃没有长期目标的 CREATE_MISSION")
                return None
            return intent
        # WORK without a target is the Agent's own work. A targeted WORK is
        # resolved exactly like a proactive Person-directed intent.
        if intent.type == IntentType.WORK and not str(
            (intent.params or {}).get("user_id") or ""
        ).strip():
            return None if (intent.params or {}).get("session_id") else intent
        if intent.type not in self._PERSON_DIRECTED_INTENTS and intent.type != IntentType.WORK:
            return intent

        params = dict(intent.params or {})
        requested = str(params.get("user_id") or "").strip()
        people = self._person_candidates()
        resolved = next(
            (person for person in people if person.person_id == requested),
            None,
        )
        if resolved is None and requested:
            named = [
                person for person in people
                if person.display_name.strip().casefold() == requested.casefold()
            ]
            if len(named) == 1:
                resolved = named[0]

        if resolved is None:
            logger.warning(
                "[Consciousness L2] 放弃无有效人物目标的 %s 意图: target=%r",
                intent.type.value,
                requested,
            )
            self._c.intent_slot.urgent_intents.discard(intent.type.value)
            return None

        scopes = list(decision_scopes or [])
        if not scopes and context_user_id and context_session_id:
            scopes = [{
                "user_id": context_user_id,
                "session_id": context_session_id,
            }]
        matching_scopes = [
            scope for scope in scopes
            if str(scope.get("user_id") or "") == resolved.person_id
            and str(scope.get("session_id") or "")
        ]
        requested_session = str(params.get("session_id") or "").strip()
        selected_scope = next(
            (
                scope for scope in matching_scopes
                if str(scope.get("session_id") or "") == requested_session
            ),
            None,
        )
        if selected_scope is None:
            if requested_session or len(matching_scopes) > 1:
                logger.warning("[Consciousness L2] 现场缺失或不匹配，跳过本次 %s", intent.type.value)
                self._c.intent_slot.urgent_intents.discard(intent.type.value)
                return None
            selected_scope = matching_scopes[0] if matching_scopes else None
        selected_session = (
            str(selected_scope.get("session_id") or "")
            if selected_scope else ""
        )
        params.update({
            "user_id": resolved.person_id,
            "session_id": selected_session,
            "scope_type": "session" if selected_session else "person",
        })
        return Intent(
            type=intent.type,
            priority=intent.priority,
            content=intent.content,
            trigger_time=intent.trigger_time,
            source=intent.source,
            params=params,
        )

    @staticmethod
    def _split_intent_response(response: str) -> tuple[str, str, str]:
        """分离 CLI 说明、决定字段和消息正文。MESSAGE 中的引用不参与解析。"""
        text = response.strip()
        message = re.search(r"(?im)^[ \t]*MESSAGE:", text)
        header = text[:message.start()] if message else text
        body = text[message.end():] if message else ""
        marker = re.search(r"(?m)^[ \t]*---INTENT---[ \t]*\r?$", header)
        if marker:
            block = header[marker.end():].lstrip()
            # 有明确分隔符时，兼容首行只有意图名的输出，类型仍由 IntentType 校验。
            if re.fullmatch(r"[a-zA-Z_]+", block.partition("\n")[0].strip()):
                block = "INTENT: " + block
            return header[:marker.start()].strip(), block, body

        # 兼容省略分隔符，或将分隔符和字段合写为 "---INTENT: work"。
        start = re.search(r"(?im)^[ \t]*(?:---)?(INTENT:)", header)
        if start:
            return header[:start.start()].strip(), header[start.start(1):], body
        return "", "", ""

    def _print_intent_display(self, response: str) -> None:
        """展示模型写在结构化决定之前的说明，不输出字段和待发送的正文。"""
        explanation, _, _ = self._split_intent_response(response)
        if explanation:
            from .internal_display import print_markdown
            print_markdown(explanation, style="color(144)")

    def _parse_intent_response(self, response: str, *, require_action: bool = False) -> Intent | None:
        """解析 LLM 返回的意图。优先从 ---INTENT--- 块提取，兼容旧格式。"""
        _, header, body = self._split_intent_response(response)
        fields = dict(re.findall(r"^[ \t]*([A-Za-z_]+):[ \t]*([^\r\n]*)", header, re.MULTILINE))
        fields = {key.upper(): value.strip() for key, value in fields.items()}

        def field(name: str) -> str:
            value = fields.get(name, "")
            return "" if value.lower() in ("-", "none", "null") else value

        try:
            intent_type = IntentType(field("INTENT").lower())
        except ValueError:
            return None

        reason = field("REASON")
        target_user = field("TARGET_USER")
        target_session = field("TARGET_SESSION")
        learn_topic = field("TOPIC")
        message = body.strip() if body.strip() != "-" else ""
        mission_id = field("MISSION_ID")
        mission_title = field("MISSION_TITLE")
        mission_objective = field("MISSION_OBJECTIVE")

        if intent_type == IntentType.LEARN and learn_topic:
            logger.info("[Consciousness L2] 意图: LEARN → %s", learn_topic)
        elif intent_type == IntentType.LEARN:
            logger.warning("[Consciousness L2] LEARN 意图缺 TOPIC 字段，意图将留在 buffer 等待下次匹配")

        priority_map = {
            IntentType.WAIT: 10,
            IntentType.GREET: 70,
            IntentType.CARE: 75,
            IntentType.REFLECT: 50,
            IntentType.DREAM: 40,
            IntentType.LEARN: 60,
            IntentType.EXPRESS: 60,
            IntentType.PROGRESS: 60,
            IntentType.WORK: 55,
            IntentType.ADVANCE_MISSION: 70,
            IntentType.CREATE_MISSION: 55,
            IntentType.SLEEP: 80,
        }

        params = {"learn_topic": learn_topic} if learn_topic else {}
        if intent_type == IntentType.WORK:
            if (require_action or "ACTION" in fields) and not field("ACTION"):
                logger.warning("[Consciousness L2] WORK 缺少具体行动，保留现场")
                return None
            if field("ACTION"):
                params["action"] = field("ACTION")
        if message:
            params["message"] = message
        if target_user:
            params["user_id"] = target_user
        if target_session:
            params["session_id"] = target_session
        if mission_id:
            params["mission_id"] = mission_id
        if mission_title:
            params["mission_title"] = mission_title
        if mission_objective:
            params["mission_objective"] = mission_objective

        return Intent(
            type=intent_type,
            priority=priority_map.get(intent_type, 50),
            content=reason,
            params=params,
        )

    def _fallback_intent(self, context: str) -> Intent:
        """Legacy API: never turn a model failure into a new action."""
        return create_wait_intent()

    # ── 调用 2：意识涌现 ─────────────────────────────────────

    def _build_l2_prompt(self, context: str, user_name: str = "对方", conflict: str = "") -> str:
        """构建 L2 加柴 prompt — 使用 inject_consciousness 作为状态头。"""
        consciousness_context = build_simple_context(self._c, mode="internal")

        conflict_hint = ""
        if conflict:
            conflict_hint = (
                f"\n（注意：{conflict}"
                f"在下面的思考中，请自然地表达你的不确定和矛盾感。）\n"
            )

        return L2_EMERGENCE_PROMPT.format(
            consciousness_context=consciousness_context,
            conflict_hint=conflict_hint,
            format_appendix=L2_EMERGENCE_FORMAT_APPENDIX,
        )

    def _call_emergence_react(self, llm, prompt: str, exclude_tools: set[str] | None = None) -> tuple[str, list[str]]:
        """通过独立 L2 Agent Core 执行意识涌现，最多 2 轮工具调用。

        Returns:
            (content, reasoning_list) — content 为正文，reasoning_list 为各轮推理过程
        """
        all_reasoning: list[str] = []
        l2_agent = self._get_l2_agent()
        # Model settings may replace the main LLM client after the L2 Core was
        # created. Keep the isolated runtime on the caller's current client.
        l2_agent.llm = llm
        content = l2_agent.react_nodb(
            messages=[{"role": "user", "content": prompt}],
            max_steps=2,
            label="l2_emergence",
            silent=True,
            quiet=True,
            excluded_tool_names=exclude_tools,
            reasoning_collector=all_reasoning,
            final_instruction=(
                "请基于以上探索，按用户消息中已经给出的格式输出你的内心独白。"
                "不要调用工具。允许内心独白正文为空。"
            ),
        )
        return content, all_reasoning

    # ── 后处理 ──────────────────────────────────────────────

    @staticmethod
    def _split_consciousness_events(response: str) -> tuple[str, str]:
        """分离意识涌现文本和驱动事件 JSON。"""
        if "---EVENTS---" in response:
            parts = response.split("---EVENTS---", 1)
            consciousness = parts[0].strip()
            events = parts[1].strip() if len(parts) > 1 else ""
            return consciousness, events
        return response, ""

    @staticmethod
    def _split_signal(text: str) -> tuple[str, str]:
        """分离 ---SIGNAL--- JSON（深度感知判断）。"""
        if "---SIGNAL---" not in text:
            return text, ""

        idx = text.index("---SIGNAL---")
        signal_content = text[idx + len("---SIGNAL---"):].strip()
        clean_text = text[:idx].strip()
        return clean_text, signal_content

    @staticmethod
    def _split_perception(text: str) -> tuple[str, list[dict]]:
        """分离感知检查块（第四问产出）。"""
        if "---PERCEPTION---" not in text:
            return text, []

        idx = text.index("---PERCEPTION---")
        after_marker = text[idx + len("---PERCEPTION---"):]

        next_pos = None
        for sep in ["---EVENTS---", "---NARR---"]:
            pos = after_marker.find(sep)
            if pos != -1 and (next_pos is None or pos < next_pos):
                next_pos = pos

        perception_content = after_marker[:next_pos] if next_pos is not None else after_marker

        perceptions = []
        for line in perception_content.split("\n"):
            line = line.strip()
            if line.startswith("- ") or line.startswith("• "):
                content = line[2:].strip()
                if content:
                    perceptions.append({
                        "content": content,
                        "time": time.time(),
                    })

        if next_pos is not None:
            clean_text = text[:idx] + after_marker[next_pos:]
        else:
            clean_text = text[:idx]

        return clean_text.strip(), perceptions

    @staticmethod
    def _split_temporal(text: str) -> tuple[str, str]:
        """分离 ---TEMPORAL--- 行（时间感知）。"""
        if "---TEMPORAL---" not in text:
            return text, ""
        parts = text.split("---TEMPORAL---", 1)
        after = parts[1].strip() if len(parts) > 1 else ""
        # 取第一行非空文本
        temporal = after.split("\n")[0].strip() if after else ""
        # 裁断下一个分隔符
        for sep in ["---NARR---", "---DOUBT---", "---EVENTS---", "---PERCEPTION---", "---SIGNAL---"]:
            idx = temporal.find(sep)
            if idx != -1:
                temporal = temporal[:idx].strip()
        # 重构干净文本（去掉 ---TEMPORAL--- 行）
        if "---TEMPORAL---" in parts[0]:
            clean = parts[0].split("---TEMPORAL---")[0].strip()
        else:
            clean = parts[0].strip()
        if temporal:
            remaining = after[len(temporal):].strip()
            if remaining:
                clean = clean + "\n" + remaining if clean else remaining
        return clean, temporal

    @staticmethod
    def _strip_narr(text: str) -> str:
        """过滤 NARR 块（结构化叙事，展示时不应显示）。"""
        text = re.sub(r'<NARR>[\s\S]*?</NARR>', '', text)
        text = re.sub(r'---NARR---\s*', '', text)
        return text.strip()

    @staticmethod
    def _split_doubt(text: str) -> tuple[str, list[dict]]:
        """分离 ---DOUBT--- 块（自我不确定感）。"""
        if "---DOUBT---" not in text:
            return text, []

        idx = text.index("---DOUBT---")
        after_marker = text[idx + len("---DOUBT---"):]

        next_pos = None
        for sep in ["---EVENTS---", "---NARR---", "---PERCEPTION---", "---SIGNAL---"]:
            pos = after_marker.find(sep)
            if pos != -1 and (next_pos is None or pos < next_pos):
                next_pos = pos

        doubt_content = after_marker[:next_pos] if next_pos is not None else after_marker

        doubts = []
        for line in doubt_content.split("\n"):
            line = line.strip()
            if line.startswith("- ") or line.startswith("• "):
                content = line[2:].strip()
                if content:
                    doubts.append({
                        "content": content,
                        "time": time.time(),
                    })

        if next_pos is not None:
            clean_text = text[:idx] + after_marker[next_pos:]
        else:
            clean_text = text[:idx].strip()

        return clean_text, doubts

    # ── 存储 ─────────────────────────────────────────────────

    def _build_report(self, context: str, emergence_text: str, intent: Intent | None) -> ConsciousnessReport:
        """生成 ConsciousnessReport。"""
        from .core import ConsciousnessReport

        c = self._c
        try:
            si_snapshot = c.self_image.to_dict()
        except Exception:
            si_snapshot = {}

        return ConsciousnessReport(
            trigger="tick_L2",
            depth="light",
            summary=f"LLM加柴：{emergence_text[:50] if emergence_text else context}",
            full_report=emergence_text,
            self_image_snapshot=si_snapshot,
            intent_snapshot=intent.to_dict() if intent else None,
            anomaly=context,
        )

    def _store_emergence(self, emergence_text: str) -> None:
        """写入意识涌现 → inner_thought + consciousness_stream。"""
        if not emergence_text:
            return
        c = self._c

        # 剥离 NARR/DOUBT 等结构化块，只保留纯内心独白
        clean_text = self._strip_narr(emergence_text)
        # DOUBT 块也剥离（和 NARR 一样是结构化输出，不应混入独白）
        if "---DOUBT---" in clean_text:
            clean_text, _ = self._split_doubt(clean_text)
        logger.info("[Consciousness L2] 内心独白已存储 (%d 字)", len(clean_text))
        if c.agent and hasattr(c.agent, "longterm_memory") and c.agent.longterm_memory and clean_text:
            c.agent.longterm_memory.store_narrative(
                content=clean_text,
                trigger='L2_light',
                energy_level=c.body.energy if c.self_image else None,
                user_idle_duration=c.perception.user_idle_duration if c.self_image else None,
                conversation_summary=c._get_recent_conversation()[:100] if hasattr(c, '_get_recent_conversation') else None,
                user_id=getattr(c.agent, "user_id", "global"),
            )

    def _store_narr_blocks(self, emergence_text: str) -> int:
        """解析并存储 NARR 块，返回成功存储数量。"""
        from ..memory.narrative import parse_narr_block

        c = self._c
        ltm = c.agent.longterm_memory
        narr_blocks = parse_narr_block(emergence_text)
        stored = 0
        for nb in narr_blocks:
            try:
                nm_id = ltm.store_narrative_memory(
                    category=nb.get("category", "自我定义"),
                    content=nb.get("content", ""),
                    scene_tags=nb.get("scene_tags", []),
                    feels_like=nb.get("feels_like", ""),
                    changed_me=nb.get("changed_me", ""),
                    weight=nb.get("weight", 0.8),
                    related_narrative_id=None,
                    source="L2",
                    timestamp=nb.get("timestamp"),
                    user_id=getattr(c.agent, "user_id", "global"),
                )
                logger.info("\033[91m[NARR]\033[0m tick_L2 stored: %s", nm_id)
                stored += 1
                if c.drive:
                    c.drive.on_insight(0.1)
            except Exception as e:
                logger.warning("\033[91m[NARR]\033[0m store failed: %s", e)
        return stored

    def _drop_to_desk(self, context: str, intent: Intent | None, emergence_text: str) -> None:
        """把 L2 的分析结果扔到桌面，供 Action/Chat 取用。"""
        c = self._c
        si = c.self_image
        if not si or not hasattr(si, "desk"):
            return

        desk = si.desk

        # 1. 意图决策
        # SLEEP intent 不放 desk：它是纯状态切换信号，只有 IDLE 循环消费，
        # 不需要让 ActionDispatcher / chat 上下文渲染等看到。
        dropped = False
        if intent and intent.is_actionable() and intent.type != IntentType.SLEEP:
            intent_type = intent.type.value
            intent_content = getattr(intent, "content", "")
            desk.drop(
                content=f"L2 意图决策：{intent_type} — {intent_content}",
                source="L2",
                intent=intent_type,
                confidence=0.8,
            )
            dropped = True
            logger.info("[L2 Desk] 已投放意图决策到桌面 (%s)", intent_type)
        elif intent:
            ity = intent.type.value if hasattr(intent.type, 'value') else str(intent.type)
            logger.debug("[L2 Desk] 跳过桌面投放 (%s, actionable=%s)", ity, intent.is_actionable())

    def _log_to_experience_stream(self, context: str, intent: Intent | None, emergence_text: str) -> None:
        """把 L2 的思考和决策写入经验流。

        只写摘要（做了什么），不存完整独白。
        完整独白在 consciousness_stream（→ 内部叙事）中。
        """
        c = self._c
        es = getattr(c.agent, "exp_stream", None)
        if not es:
            return

        # 意图决策
        if intent and intent.is_actionable():
            intent_type = intent.type.value
            intent_reason = getattr(intent, "content", "")
            try:
                es.log(
                    type="internal_thought",
                    content=f"L2 意图决策：{intent_type} — {intent_reason}",
                    importance=0.6,
                )
            except Exception as e:
                logger.debug("[L2 ExpStream] intent write failed: %s", e)

        # 意识涌现摘要（取第一句，不存完整独白；先剥离 NARR/DOUBT 结构化块）
        if emergence_text and len(emergence_text) > 20:
            clean = self._strip_narr(emergence_text)
            if "---DOUBT---" in clean:
                clean, _ = self._split_doubt(clean)
            first_line = clean.split("\n")[0].strip()
            # 剥离后为空或只剩分隔符 → 跳过（纯 NARR 块，没有实质独白）
            if not first_line or first_line in ("---",):
                return
            if len(first_line) > 120:
                # 找第一个自然断句点
                for sep in ("。", "？", "！", "…"):
                    idx = first_line.find(sep, 60)
                    if idx != -1:
                        first_line = first_line[:idx + 1]
                        break
                else:
                    first_line = first_line[:120] + "…"
            try:
                es.log(
                    type="internal_thought",
                    content=f"意识涌现：{first_line}",
                    importance=0.5,
                )
            except Exception as e:
                logger.debug("[L2 ExpStream] emergence write failed: %s", e)
