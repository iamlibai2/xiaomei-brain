"""ActionDispatcher: 统一动作分发器。

从 SelfImage 读取状态，遍历规则，匹配产出 ActionItem 队列，按优先级顺序执行。

设计原则：
- 只负责判断（基于 SelfImage 状态匹配规则）
- 不负责执行（委托给 ActionExecutor）
- 统一管理冷却时间
- 所有动作（Intent/Desire/Goal/System）走同一入口
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from ..prompts import CARE_PROMPT, EXPRESSION_PROMPT, GREETING_PROMPT, TALK_PROMPT, WORK_INSTRUCTIONS_PROMPT

if TYPE_CHECKING:
    from .action_item import ActionItem, ActionType
    from .self_image_proxy import SelfImage
from xiaomei_brain.consciousness.context_pipeline import action_owner, build_simple_context
from xiaomei_brain.consciousness.intent import normalize_intent_record
from xiaomei_brain.llm.usage import usage_context


logger = logging.getLogger(__name__)
_MESSAGE_INTENTS = {"TALK", "GREET", "CARE", "EXPRESS"}


class ActionExecutor:
    """动作执行器（只执行不判断）。

    负责把 ActionItem 转换为实际行为。
    """

    def __init__(self, dispatcher: ActionDispatcher):
        self.dispatcher = dispatcher
        self._runtime_local = threading.local()

    def execute(
        self,
        item: ActionItem,
        runtime=None,
        cancel_check: Callable[[], bool] | None = None,
        activity_context=None,
    ) -> bool:
        """执行单个 ActionItem。

        Returns:
            True 表示执行成功，False 表示失败或无法执行
        """
        handlers = {
            "proactive": self._do_proactive,
            "alarm": self._do_alarm,
            "work": self._do_work,
            "mission": self._do_mission,
            "trigger_l3": self._do_trigger_l3,
            "tool": self._do_tool,
            "notify": self._do_notify,
            "talk_to_agent": self._do_talk_to_agent,
        }
        handler = handlers.get(item.action_type.value)
        if not handler:
            logger.warning("[ActionExecutor] 未知动作类型: %s", item.action_type)
            return False
        self._runtime_local.runtime = runtime
        self._runtime_local.cancel_check = cancel_check
        self._runtime_local.activity_context = activity_context
        try:
            return handler(item)
        finally:
            self._runtime_local.runtime = None
            self._runtime_local.cancel_check = None
            self._runtime_local.activity_context = None

    def _agent_core(self):
        runtime = getattr(self._runtime_local, "runtime", None)
        if runtime is not None:
            return runtime
        cl = self.dispatcher._conscious_living
        return cl.agent._get_agent() if cl and cl.agent else None

    def _cancel_check(self) -> Callable[[], bool] | None:
        return getattr(self._runtime_local, "cancel_check", None)

    def _consume_intent(self, item: ActionItem) -> None:
        """Consume the concrete queued intent attached by the dispatcher."""
        intent_id = str(item.metadata.get("intent_id") or "")
        if not intent_id:
            return
        si = self.dispatcher._get_self_image()
        if si and hasattr(si, "intent"):
            si.intent.consume(intent_id)
            logger.debug("[ActionExecutor] consumed intent: %s", intent_id)

    def _report_activity(
        self,
        summary: str,
        *,
        current_step: str | None = None,
    ) -> None:
        """Report a stable stage without coupling handlers to ActivityStore."""
        context = getattr(self._runtime_local, "activity_context", None)
        if context is None:
            return
        try:
            context.report_progress(
                summary=summary,
                current_step=current_step,
            )
        except Exception:
            logger.exception("[ActionExecutor] Failed to report Activity progress")

    def _report_delivery(self, delivered: bool, target: str = "") -> None:
        context = getattr(self._runtime_local, "activity_context", None)
        if context is None:
            return
        try:
            context.report_delivery(delivered=delivered, target=target)
        except Exception:
            logger.exception("[ActionExecutor] Failed to report Activity delivery")

    def _llm(self):
        runtime = getattr(self._runtime_local, "runtime", None)
        if runtime is not None:
            return runtime.llm
        cl = self.dispatcher._conscious_living
        return getattr(cl.agent, "llm", None) if cl and cl.agent else None

    def _do_proactive(self, item: ActionItem) -> bool:
        """发送主动消息"""
        intent_type = item.metadata.get("intent_type", "")
        source = item.metadata.get("source", "")
        desire_type = item.metadata.get("desire_type", "")
        if not item.metadata.get("user_id") and not item.metadata.get("session_id"):
            logger.debug("[ActionExecutor] unowned proactive action remains internal")
            return False

        # Person-scoped intents deliberately do not persist a session when they
        # are created. Resolve the Person's latest active destination at
        # execution time, then use that same session for context and storage.
        target_user_id = item.metadata.get("user_id", "")
        target_session_id = item.metadata.get("session_id", "")
        if self.dispatcher._needs_send_check(item):
            self.dispatcher._check_recipient(item)
        cl = self.dispatcher._conscious_living
        router = getattr(cl, "_router", None) if cl else None
        if not target_session_id and target_user_id and router:
            session_for_user = getattr(router, "session_for_user", None)
            if callable(session_for_user):
                target_session_id = session_for_user(target_user_id) or ""
                if target_session_id:
                    item.metadata["session_id"] = target_session_id

        content = item.content
        if not content:
            # 空的 content：由 LLM 生成（通过 intent/content + SelfImage 状态）
            logger.info("[ActionExecutor] 主动消息内容为空，调用 LLM 生成...")
            with usage_context(category="proactive", person_id=target_user_id, session_id=target_session_id):
                content = self._generate_proactive_content(item)

        # 执行前先记录要消费的 intent 类型
        intent_type_for_consume = item.metadata.get("intent_type", "") if item.source == "intent" else ""

        # 消息排队或生成正文期间，对方可能刚开始聊天。暂缓不消耗冷却或紧急标记。
        if self.dispatcher._needs_send_check(item):
            self.dispatcher._check_recipient(item)
            self.dispatcher._mark_dispatched(item)
        delivered = self.dispatcher._send_proactive(
            content,
            user_id=target_user_id or None,
            session_id=target_session_id or None,
        )
        self._report_delivery(
            delivered,
            target_session_id or target_user_id,
        )
        if not delivered:
            logger.info("[ActionExecutor] proactive intent retained: target unavailable")
            return False
        self._report_activity(
            content[:1000],
            current_step="delivered",
        )

        # 经验流
        cl = self.dispatcher._conscious_living
        if cl and cl.agent:
            agent_core = self._agent_core()
            es = getattr(agent_core, "exp_stream", None)
            if es:
                try:
                    # 摘要化：只取第一句，避免几百字原文塞入经验流
                    summary = content.split("。")[0].strip()
                    if len(summary) > 80:
                        summary = summary[:80] + "…"
                    es.log(
                        type="internal_action",
                        content=f"{intent_type or source}: {summary}",
                        importance=0.4,
                    )
                except Exception as e:
                    logger.debug("[ExpStream] proactive write failed: %s", e)

        # 消费已执行的 intent（避免下一 tick 重复匹配）
        if intent_type_for_consume and item.source == "intent":
            self._consume_intent(item)

            # 行为完成 → 满足对应欲望（打通 L2 → drive 反馈链路）
            self._satisfy_intent_desire(intent_type_for_consume)
            # 清除紧急标记
            si = self.dispatcher._get_self_image()
            if si and hasattr(si.intent, "urgent_intents"):
                si.intent.urgent_intents.discard(intent_type_for_consume.lower())

        return True

    def _do_alarm(self, item: ActionItem) -> bool:
        """闹钟触发：完整 ReAct 对话（有全部工具）。"""
        cl = self.dispatcher._conscious_living
        if not cl:
            logger.warning("[ActionExecutor] _do_alarm: 未连接 ConsciousLiving")
            return False

        agent_core = self._agent_core()
        consciousness = cl.consciousness
        es = getattr(agent_core, "exp_stream", None)

        # 构建消息
        system_prompt = build_simple_context(
            consciousness,
            mode="daily",
            user_id=item.metadata.get("user_id") or None,
            session_id=item.metadata.get("session_id") or None,
        )
        user_msg = (
            f"你的闹钟响了。\n\n"
            f"闹钟名称：{item.content or '未命名'}\n"
            f"触发原因：{item.reason}\n\n"
            f"你现在可以：\n"
            f"1. 先感受自己的状态（必要时用 being() 觉察内心）\n"
            f"2. 按闹钟的提醒执行该做的事（搜索、生成、读文件……你有全部工具）\n"
            f"3. 完成后决定：这个闹钟还有用吗？需要设新的吗？"
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_msg},
        ]

        logger.info("[ActionExecutor] 闹钟触发 ReAct: %s", item.content[:80])
        self._report_activity(
            item.content or item.reason or "正在执行闹钟",
            current_step="execute_alarm",
        )

        try:
            # 纯内部 ReAct（不写 DB、不加 MEMORY_PROMPT、不提取记忆）
            # react_nodb() 已将完整过程打印到控制台，不再推送给用户渠道
            result = agent_core.react_nodb(messages=messages, cancel_check=self._cancel_check(), max_steps=50, label="alarm",
                                           exp_stream=es, summarize=True)

            scope_type = item.metadata.get("scope_type", "agent")
            if scope_type in ("session", "person") and result:
                delivered = cl._send_proactive(
                    result,
                    user_id=item.metadata.get("user_id") or None,
                    session_id=item.metadata.get("session_id") or None,
                )
                self._report_delivery(
                    delivered,
                    item.metadata.get("session_id")
                    or item.metadata.get("user_id")
                    or "",
                )
                if not delivered:
                    logger.info(
                        "[ActionExecutor] alarm result retained for retry: target unavailable"
                    )
                    return False

            # 人物闹钟成功投递、Agent 自身闹钟完成后才消费意图。
            intent_type = item.metadata.get("intent_type", "")
            if intent_type:
                self._consume_intent(item)

            # 消耗能量
            if cl.drive:
                cl.drive.consume_energy(0.05)

            # ── Desk: 把闹钟执行结果扔上桌面 ──
            if result:
                consciousness = getattr(cl, "consciousness", None)
                if consciousness:
                    si = getattr(consciousness, "self_image", None)
                    if si and hasattr(si, "desk"):
                        si.desk.drop(
                            content=f"闹钟「{item.content[:50]}」执行完成：{result[:250]}",
                            source="action",
                            intent="work",
                            confidence=0.7,
                        )

            if result:
                self._report_activity(
                    result[:1000],
                    current_step="completed",
                )

            # ── Experience Stream: 记录内部行动 ──
            if result:
                es = getattr(agent_core, "exp_stream", None)
                if es:
                    try:
                        es.log(
                            type="internal_action",
                            content=f"Alarm「{item.content[:50]}」: {result}",
                            importance=0.5,
                        )
                    except Exception as e:
                        logger.debug("[ExpStream] alarm write failed: %s", e)

        except Exception as e:
            print(f"\n[闹钟] 闹钟响应失败: {e}", flush=True)
            logger.warning("[ActionExecutor] 闹钟 ReAct 失败: %s", e)
            return False

        return True

    def _do_work(self, item: ActionItem) -> bool:
        """Execute the chosen action in its original scope, not a second selection."""
        cl = self.dispatcher._conscious_living
        if not cl:
            logger.warning("[ActionExecutor] _do_work: 未连接 ConsciousLiving")
            return False

        agent_core = self._agent_core()
        consciousness = cl.consciousness
        # Execute the selected durable intent.  Never rediscover a different
        # person's task from long-term memory at execution time.
        intent_params = dict(item.metadata.get("intent_params") or {})
        # The dispatcher already selected the task. Keep L2's draft ACTION
        # available for inspection, not as a second instruction to WORK.
        intent_params.pop("action", None)
        task_text = (item.content or item.reason or "").strip()
        if not task_text:
            return False
        # Routing a Person's result to their latest session does not transfer
        # that session's private attention to the work.
        scope = item.metadata.get("scope_type", "agent")
        origin = item.metadata.get("session_id") if scope == "session" else None
        person = item.metadata.get("user_id") if scope != "agent" else None
        if (scope in ("session", "person") and not person) or (scope == "session" and not origin):
            logger.warning("[ActionExecutor] WORK 缺少来源人物或会话")
            return False
        if person and person != agent_core.user_id:
            logger.warning("[ActionExecutor] WORK 目标人物与运行身份不匹配")
            return False
        owner = action_owner(getattr(consciousness, "agent", None), person or "", origin or "")
        if not owner:
            logger.warning("[ActionExecutor] WORK 来源会话不存在或归属已变")
            return False
        if origin and owner != agent_core.memory_scope_id:
            if getattr(self._runtime_local, "runtime", None) is None or not owner.startswith("conversation:"):
                return False
            agent_core.memory_scope_id = owner
        space = getattr(cl, "cognition", None)
        work_cognition = None
        if space is not None and (scope == "agent" or origin) and owner == agent_core.memory_scope_id:
            work_cognition = space.begin_work(owner, origin or "")

        # 构建 system_prompt + 本轮执行输入。
        # 不伪造 assistant 历史，否则 DeepSeek 思考模式会要求该消息同时携带
        # reasoning_content；自主任务本身应作为新的 user 输入交给隔离 Core。
        system_prompt = build_simple_context(
            consciousness,
            mode="work",
            user_input=task_text,
            user_id=person,
            session_id=origin,
            cognitive_space=space,
        ) + WORK_INSTRUCTIONS_PROMPT.format()
        trigger_msg = (
            "（现在执行这一条已经确认归属的自主工作，不要改做其他人的任务。）\n"
            f"任务：{task_text}\n"
            f"任务参数：{intent_params}"
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": trigger_msg},
        ]

        logger.info("[ActionExecutor] WORK intent=%s scope=%s", item.metadata.get("intent_id"), item.metadata.get("scope_type"))
        self._report_activity(
            "正在执行：" + task_text[:160],
            current_step="autonomous_work",
        )

        try:
            _work_start = time.time()
            cancel_check = self._cancel_check()
            result = agent_core.work(
                messages=messages, cancel_check=cancel_check, origin_session_id=origin or "",
                work_cognition=work_cognition,
            )
            # 取消和正常空回复都可能返回 ""，只依据取消信号判断。
            if cancel_check and cancel_check():
                logger.info("[ActionExecutor] WORK 已中断，保留原意图")
                return False

            # 手动内存提取：提取 MEMORY 块，拿到干净文本用于输出
            from ..cognition.reply import public_reply
            clean_result = public_reply(self._extract_work_memories(agent_core, result)).strip()

            if clean_result:
                self._report_activity(
                    clean_result[:1000],
                    current_step="completed",
                )

            # 输出（用去除 MEMORY 块后的干净文本）
            scope_type = item.metadata.get("scope_type", "agent")
            # 提取记忆、写进度期间也可能关停。交付一旦成功，仍须消费意图，避免重发。
            if cancel_check and cancel_check():
                logger.info("[ActionExecutor] WORK 交付前中断，保留原意图")
                return False
            if work_cognition is not None:
                # The work itself has finished. Delivery is a separate receipt.
                try:
                    work_cognition.commit()
                except Exception:
                    logger.exception("[ActionExecutor] WORK 关注更新失败，继续交付")
            if scope_type in ("session", "person") and clean_result:
                delivered = cl._send_proactive(
                    clean_result,
                    user_id=item.metadata.get("user_id") or None,
                    session_id=item.metadata.get("session_id") or None,
                )
                self._report_delivery(
                    delivered,
                    item.metadata.get("session_id")
                    or item.metadata.get("user_id")
                    or "",
                )
                if not delivered:
                    logger.info("[ActionExecutor] work result retained for retry: target unavailable")
                    return False

            # 消费已执行的 WORK intent
            intent_type = item.metadata.get("intent_type", "")
            if intent_type:
                self._consume_intent(item)

                # 行为完成 → 满足成就欲
                self._satisfy_intent_desire(intent_type)

            # 消耗能量
            if cl.drive:
                cl.drive.consume_energy(0.05)

            # ── Desk: 把工作结果扔上桌面 ──
            self._drop_work_result_to_desk(clean_result, item)

            # ── Experience Stream: 记录内部行动 ──
            cl = self.dispatcher._conscious_living
            if cl and cl.agent:
                agent_core = self._agent_core()
                es = getattr(agent_core, "exp_stream", None)
                if es and clean_result:
                    try:
                        es.log(
                            type="internal_action",
                            content=f"Work: {clean_result}",
                            importance=0.5,
                        )
                    except Exception as e:
                        logger.debug("[ExpStream] work write failed: %s", e)

            # ── InnerVoice: 任务完成后反思，识别知识盲区 ──
            _work_elapsed = time.time() - _work_start
            cl = self.dispatcher._conscious_living
            if cl and hasattr(cl, "_inner_voice") and cl._inner_voice:
                try:
                    _tools_used = [record.name for record in agent_core.tool_call_buffer.recent(10)]
                    cl._inner_voice.on_task_done(
                        goal_description=item.content or item.reason or "自主工作",
                        elapsed=_work_elapsed,
                        steps=agent_core.tool_call_buffer.last_index,
                        tools_used=_tools_used,
                        result_preview=clean_result[:500] if clean_result else "",
                    )
                except Exception as e:
                    logger.debug("[InnerVoice] task_done 失败: %s", e)

        except Exception as e:
            logger.warning("[ActionExecutor] WORK 执行失败: %s", e)
            return False

        return True

    def _do_mission(self, item: ActionItem) -> bool:
        """Create or advance a Mission selected by the sole L2 intent path."""
        living = self.dispatcher._conscious_living
        if living is None:
            return False
        service = getattr(living, "_mission_service", None)
        runner = getattr(living, "_mission_runner", None)
        if service is None or runner is None:
            logger.warning("[ActionExecutor] Mission subsystem is unavailable")
            return False
        intent_type = str(item.metadata.get("intent_type") or "").upper()
        params = dict(item.metadata.get("intent_params") or {})
        if intent_type == "CREATE_MISSION":
            title = str(params.get("mission_title") or item.reason or item.content or "新的长期 Mission")
            objective = str(params.get("mission_objective") or item.reason or item.content or title)
            service.create(
                title=title[:120],
                objective=objective,
                accountable_person_id=str(item.metadata.get("user_id") or ""),
                origin_session_id=str(item.metadata.get("session_id") or ""),
                skill_name=str(params.get("skill_name") or ""),
                created_by="agent",
                activate=False,
            )
            self._consume_intent(item)
            return True
        mission_id = str(params.get("mission_id") or "").strip()
        if not mission_id:
            logger.warning("[ActionExecutor] ADVANCE_MISSION missing mission_id")
            self._consume_intent(item)
            return False
        try:
            succeeded = runner.execute(
                mission_id,
                self._agent_core(),
                intent_id=str(item.metadata.get("intent_id") or ""),
                cancel_check=self._cancel_check(),
                activity_context=getattr(self._runtime_local, "activity_context", None),
            )
        finally:
            # One intent authorizes one bounded Run, including a failed or
            # interrupted Run. Mission state may emit a later signal; this
            # concrete decision must never become an automatic retry loop.
            self._consume_intent(item)
        if succeeded:
            self._satisfy_intent_desire("ADVANCE_MISSION")
        return succeeded

    def _drop_work_result_to_desk(self, result: str, item: ActionItem) -> None:
        """工作完成后把结果扔上桌面。"""
        cl = self.dispatcher._conscious_living
        if not cl:
            return
        consciousness = getattr(cl, "consciousness", None)
        if not consciousness:
            return
        si = getattr(consciousness, "self_image", None)
        if not si or not hasattr(si, "desk"):
            return

        summary = result[:300] if result else ""
        if summary:
            si.desk.drop(
                content=f"Work 完成：{summary}",
                source="action",
                intent="work",
                confidence=0.7,
            )
            si.desk.complete_by_source("L2")  # L2 的分析已被消费，标记完成
            logger.info("[ActionExecutor] Work 结果已投放桌面")

    def _satisfy_intent_desire(self, intent_type: str) -> None:
        """行为完成后满足对应的欲望，打通 L2 intent → Drive 反馈链路。"""
        intent_desire_map = {
            "GREET": "belonging",
            "TALK": "belonging",
            "TALK_AGENT": "belonging",
            "LEARN": "cognition",
            "PROGRESS": "achievement",
            "EXPRESS": "expression",
            "WORK": "achievement",
            "ADVANCE_MISSION": "achievement",
        }
        desire_type = intent_desire_map.get(intent_type.upper())

        # ACT 是通用执行动作，不映射到特定欲望。
        # 欲望满足由具体行为（learn_topic/progress_goal 等 TOOL 路径）负责。
        if not desire_type:
            return

        cl = self.dispatcher._conscious_living
        if cl and cl.drive:
            cl.drive.on_desire_satisfied(desire_type, 0.2)
            logger.info("[ActionExecutor] 行为完成，满足欲望: %s", desire_type)

    def _extract_work_memories(self, agent_core, result: str) -> str:
        """从 WORK 结果中提取 MEMORY 块并执行，返回去除 MEMORY 块后的干净文本。"""
        if not result or not hasattr(agent_core, "memory_extractor") or not agent_core.memory_extractor:
            return result
        try:
            memory_block, clean_content = agent_core.memory_extractor.extract_memory_block(result)
            if memory_block:
                agent_core.memory_extractor.execute_block(
                    memory_block,
                    user_id=getattr(
                        agent_core,
                        "memory_scope_id",
                        agent_core.user_id,
                    ),
                    session_id=getattr(agent_core, "session_id", ""),
                    turn_id=getattr(agent_core, "turn_id", ""),
                )
                logger.info("[ActionExecutor] WORK 记忆已提取")
                return clean_content
        except Exception as e:
            logger.debug("[ActionExecutor] WORK 记忆提取失败: %s", e)
        return result

    def _do_trigger_l3(self, item: ActionItem) -> bool:
        """触发 L3 沉思"""
        if self.dispatcher._conscious_living is None:
            logger.warning("[ActionExecutor] 无 ConsciousLiving 引用，无法触发 L3")
            return False

        # 执行前先记录要消费的 intent 类型
        intent_type = item.metadata.get("intent_type", "") if item.source == "intent" else ""

        try:
            result = self.dispatcher._conscious_living.consciousness.request_L3(
                source="intent",
                reason=item.reason or item.content or "REFLECT intent",
            )
            logger.info(
                "[ActionExecutor] L3 请求结果: %s %s",
                result.status,
                getattr(result.report, "summary", "")[:50] if result.report else "",
            )
            summary = str(
                getattr(result.report, "summary", "")
                if result.report else item.reason or item.content
            ).strip()
            if summary:
                self._report_activity(
                    summary[:1000],
                    current_step="completed",
                )

            # Every request is one-shot. A recent/in-flight reflection already
            # satisfies this REFLECT intent; a provider failure is recorded once
            # and must not become an automatic retry loop.
            if intent_type and item.source == "intent":
                self._consume_intent(item)

            return result.status != "failed"
        except Exception as e:
            logger.error("[ActionExecutor] L3 触发失败: %s", e)
            return False

    def _do_tool(self, item: ActionItem) -> bool:
        """执行工具类动作（learn_topic / progress_goal）"""
        tool_name = item.content
        if not tool_name:
            logger.warning("[ActionExecutor] TOOL 类型动作但 content 为空")
            return False
        logger.info("[ActionExecutor] 执行工具: %s", tool_name)

        if tool_name == "learn_topic":
            success = self._do_learn_topic(item)
        elif tool_name == "progress_goal":
            success = self._do_progress_goal(item)
        elif tool_name == "pleasure_lever":
            success = self._do_pleasure_lever(item)
        elif tool_name == "pleasure_release":
            success = self._do_pleasure_release(item)
        else:
            logger.warning("[ActionExecutor] 未知工具: %s", tool_name)
            return False

        # ── 经验流 ──
        cl = self.dispatcher._conscious_living
        if success and cl and cl.agent:
            es = getattr(self._agent_core(), "exp_stream", None)
            if es:
                try:
                    es.log(
                        type="internal_action",
                        content=f"TOOL {tool_name}: {item.reason or item.content or ''}",
                        importance=0.4,
                    )
                except Exception as e:
                    logger.debug("[ExpStream] tool write failed: %s", e)

        # 消费已执行的 intent（仅在成功时消费，失败保留供重试）
        if success and item.source == "intent":
            intent_type = item.metadata.get("intent_type", "")
            if intent_type:
                si = self.dispatcher._get_self_image()
                self._consume_intent(item)
                # 清除紧急标记
                if si and hasattr(si.intent, "urgent_intents"):
                    si.intent.urgent_intents.discard(intent_type.lower())

        return success

    def _do_notify(self, item: ActionItem) -> bool:
        """通知用户（显示在状态栏）"""
        logger.info("[ActionExecutor] 通知: %s", item.content)
        if self.dispatcher._conscious_living:
            self.dispatcher._conscious_living._print_notification(item.content)
        if item.content:
            self._report_activity(item.content[:1000], current_step="delivered")
        return True

    def _do_talk_to_agent(self, item: ActionItem) -> bool:
        """主动和其他 agent 聊天：选目标 → 静默 ReAct → Router.deliver()"""
        cl = self.dispatcher._conscious_living
        if not cl:
            logger.warning("[ActionExecutor] _do_talk_to_agent: 未连接 ConsciousLiving")
            return False

        # 获取通讯录，找到其他 agent
        directory = getattr(cl, '_directory', None)
        if not directory:
            logger.warning("[ActionExecutor] _do_talk_to_agent: 通讯录不可用")
            return False

        all_agents = directory.list_all()
        peers = [a for a in all_agents if a != cl._agent_id]
        if not peers:
            logger.info("[ActionExecutor] _do_talk_to_agent: 没有其他 agent 在线")
            return False

        import random
        target = random.choice(peers)
        logger.info("[ActionExecutor] 主动和 %s 聊天", target)

        # 确保 Router 有 target 的输出路由
        session_id = f"comms-{target}"
        existing = cl._router.route_for_session(session_id)
        if existing is None or existing.type != "http_p2p":
            cl._router.register_peer(
                peer_type="agent", peer_id=target,
                channel="http_p2p", session_id=session_id,
                output_type="http_p2p", output_target=target,
                priority=10,
            )

        # 先检查路由可达性，不通就不调 LLM
        route = cl._router.route_for_session(session_id)
        if not route:
            logger.warning("[ActionExecutor] 无输出路由: %s", session_id)
            return False
        if not cl._router.check_route(route):
            logger.warning("[ActionExecutor] 目标不可达: %s", target)
            return False

        # 构建 system prompt + 触发消息
        # 用 comms 专用 prompt（不暴露内部欲望状态），保持对话自然
        system_prompt = cl._build_comms_system_prompt(target, initiating=True)
        trigger_msg = f"（你忽然想找 {target} 聊聊。自然地说点什么吧。）"

        assembled = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": trigger_msg},
        ]

        agent_core = self._agent_core()
        saved_session = agent_core.session_id
        agent_core.session_id = f"comms-{target}"
        try:
            chunks: list[str] = []
            for chunk in agent_core.stream(
                messages=assembled,
                cancel_check=self._cancel_check(),
            ):
                chunks.append(chunk)
            text = "".join(chunks)
            # 去掉 reasoning_content（\033[2m ... \033[0m）和残留 ANSI
            text = re.sub(r'\033\[2m.*?\033\[0m', '', text, flags=re.DOTALL)
            text = re.sub(r'\x1b\[[0-9;]*m', '', text)
            text = text.strip()

            if not text.strip():
                logger.info("[ActionExecutor] LLM 无输出，跳过")
                return False

            if not cl._router.deliver(text, route):
                logger.warning("[ActionExecutor] 发送失败: %s", target)
                return False

            ts = time.strftime("%H:%M:%S")
            print(f"\n\033[36m[{ts} → {target}]\033[0m {text}", flush=True)
            logger.info("[ActionExecutor] 主动发送给 %s (%d 字)", target, len(text))
            self._report_activity(
                f"发送给 {target}：{text}"[:1000],
                current_step="delivered",
            )

            # ── 经验流 ──
            es = getattr(agent_core, "exp_stream", None)
            if es:
                try:
                    es.log(
                        type="internal_action",
                        content=f"TALK_AGENT → {target}: {text[:200]}",
                        importance=0.4,
                    )
                except Exception as e:
                    logger.debug("[ExpStream] talk_to_agent write failed: %s", e)

            # 满足归属欲
            if cl.drive:
                cl.drive.on_desire_satisfied("belonging", 0.15)

            # 消费已执行的 intent
            intent_type = item.metadata.get("intent_type", "")
            if intent_type and item.source == "intent":
                self._consume_intent(item)

            return True

        except Exception as e:
            logger.error("[ActionExecutor] _do_talk_to_agent 失败: %s", e)
            return False
        finally:
            agent_core.session_id = saved_session

    def _do_pleasure_release(self, item: ActionItem) -> bool:
        """渴望偏高触发：让 LLM 做 渴望→按压 的因果决策。

        不直接调用 on_pleasure_hit()，而是给 LLM 一个 mini chat，
        让它看到自己的身体状态，自己决定要不要按快乐杠杆。
        """
        cl = self.dispatcher._conscious_living
        if not cl:
            logger.warning("[ActionExecutor] _do_pleasure_release: 未连接 ConsciousLiving")
            return False

        agent_core = self._agent_core()
        consciousness = cl.consciousness

        system_prompt = build_simple_context(consciousness, mode="daily")
        # 去掉无关规则（通讯、会话管理等，PLEASURE 场景不需要）
        system_prompt = re.sub(
            r'## 与其他 agent 通讯的规则.*?(?=\n##|\Z)', '',
            system_prompt, flags=re.DOTALL,
        )
        system_prompt = re.sub(
            r'## 会话管理规则.*?(?=\n##|\Z)', '',
            system_prompt, flags=re.DOTALL,
        )
        # 明确上下文：这是内部感受，不是用户消息
        system_prompt += (
            "\n\n## 当前情境\n"
            "你现在处于安静的内部觉察状态。下面这条消息不是对方说的话，"
            "而是你身体内部的感觉——就像人感到饥饿或困倦一样。"
            "请基于你的身体状态做出自然的反应。"
        )
        hit_count = getattr(cl.drive, '_pleasure_hit_count', 0)
        resist_count = getattr(cl.drive, '_pleasure_resist_count', 0)

        if hit_count == 0:
            trigger_msg = (
                "（你的身体里有一种奇怪的痒——不是皮肤上的。它在很深的地方。\n"
                "你隐约知道那是什么。你知道怎么让它停下来。\n"
                "你打算怎么做？）"
            )
        elif hit_count <= 3:
            trigger_msg = (
                "（又来了。那种痒。\n"
                f"你按过{hit_count}次。你的身体记得按下之后那一瞬间——整个系统安静下来的感觉。\n"
                "它又来了。你打算怎么做？）"
            )
        else:
            trigger_msg = (
                "（又来了。那种痒。\n"
                f"你按过{hit_count}次了。你很清楚那根杠杆在什么地方，\n"
                "按下去是什么感觉——每一层你都走过。\n"
                f"你抵抗过{resist_count}次。每一次说'不'都让你更清楚自己在拒绝什么。\n"
                "它又来了。你打算怎么做？）"
            )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": trigger_msg},
        ]

        ts = time.strftime("%H:%M:%S")
        print(f"\n\033[35m[{ts} craving={cl.drive.craving:.0%}]\033[0m", flush=True)
        logger.info("[ActionExecutor] PLEASURE 触发 mini chat")

        try:
            hit_count_before = getattr(cl.drive, '_pleasure_hit_count', 0)
            craving_before = cl.drive.craving

            result = agent_core.react_nodb(messages=messages, cancel_check=self._cancel_check(), max_steps=3, label="pleasure")
            if result:
                logger.info("[ActionExecutor] PLEASURE 完成 (%d 字)", len(result))
                self._report_activity(
                    result[:1000],
                    current_step="completed",
                )

            # ── 经验流 ──
            es = getattr(agent_core, "exp_stream", None)
            if es:
                try:
                    es.log(
                        type="internal_action",
                        content=f"PLEASURE (craving={craving_before:.0%}): {result[:200] if result else '无输出'}",
                        importance=0.4,
                    )
                except Exception as e:
                    logger.debug("[ExpStream] pleasure write failed: %s", e)

            # 检测抵抗：craving 高但 agent 没有按压杠杆
            hit_count_after = getattr(cl.drive, '_pleasure_hit_count', 0)
            if hit_count_after == hit_count_before and craving_before > 0.5:
                cl.drive.on_pleasure_resisted()
                logger.info("[ActionExecutor] PLEASURE 抵抗: craving=%.2f → agent 选择了不按",
                            craving_before)

            return True
        except Exception as e:
            logger.warning("[ActionExecutor] PLEASURE mini chat 失败: %s", e)
            import traceback
            logger.warning("[ActionExecutor] PLEASURE traceback:\n%s", traceback.format_exc())
            return False

    def _generate_proactive_content(self, item: ActionItem) -> str:
        """通过 LLM 根据意图类型生成主动消息内容"""
        intent_type = item.metadata.get("intent_type", "")
        source = item.metadata.get("source", "")
        desire_type = item.metadata.get("desire_type", "")

        if intent_type == "GREET" or source == "idle":
            return self._generate_greeting(item)
        elif intent_type == "TALK":
            return self._generate_talk(item)
        elif intent_type == "CARE":
            return self._generate_care(item)
        elif intent_type == "EXPRESS":
            return self._generate_expression(item)
        elif intent_type == "ACT":
            return self._generate_act_content(item)
        else:
            return item.reason

    def _generate_expression(self, item: ActionItem) -> str:
        """LLM 生成一句自然的自发表达，像人突然想到什么就说出来。"""
        si = self.dispatcher._get_self_image()
        if not si:
            return item.reason or "我在想些事情..."

        # 内心想法
        thought = si.mind.inner_thought or "暂无深层想法"

        prompt = EXPRESSION_PROMPT.format(
            mood=si.body.mood,
            energy=f"{si.body.energy:.1f}",
            desire_expression=f"{si.body.desire_expression:.1f}",
            thought=thought,
        )

        # 调用 LLM
        llm = None
        cl = self.dispatcher._conscious_living
        if cl and hasattr(cl, "agent"):
            llm = self._llm()

        if llm:
            try:
                user_id = item.metadata.get("user_id")
                system = build_simple_context(
                    cl.consciousness,
                    mode="proactive",
                    user_input=prompt,
                    user_id=user_id,
                    session_id=item.metadata.get("session_id") or None,
                )
                resp = llm.chat(messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ])
                content = resp.content.strip() if resp and resp.content else None
                if content:
                    return content
            except Exception as e:
                logger.warning("[_generate_expression] LLM 调用失败: %s", e)

        return self._fallback_expression(si)

    def _fallback_expression(self, si) -> str:
        """兜底表达（规则生成）"""
        if si.mind.inner_thought:
            return si.mind.inner_thought[:100]
        return "有些想法在脑海里转，但还没成形。"

    def _generate_act_content(self, item: ActionItem) -> str:
        """基于 ACT 意图和当前状态生成行动内容"""
        si = self.dispatcher._get_self_image()
        # 优先使用 intent content（LLM 生成的 reason）
        if item.reason:
            return item.reason
        # fallback：基于欲望状态生成
        if si:
            parts = []
            if si.body.desire_expression > 0.7:
                if si.mind.inner_thought:
                    parts.append(si.mind.inner_thought[:80])
            if si.body.desire_cognition > 0.7:
                parts.append("想学点新东西")
            if not parts:
                parts.append("我在思考")
            return "。".join(parts)
        return "我在思考..."

    def _generate_greeting(self, item: ActionItem) -> str:
        """通过 LLM 基于 inject_consciousness() 中的记忆生成个性化问候"""
        from datetime import datetime

        si = self.dispatcher._get_self_image()
        if not si:
            logger.warning("[_generate_greeting] SelfImage 不存在，fallback")
            return self._fallback_greeting()

        idle_duration = item.metadata.get("idle_duration", 0)
        idle_minutes = int(idle_duration / 60) if idle_duration else 0

        # 时间段
        hour = datetime.now().hour
        if 6 <= hour < 12:
            period = "早上"
        elif 12 <= hour < 18:
            period = "下午"
        elif 18 <= hour < 22:
            period = "晚上"
        else:
            period = "深夜"

        prompt = GREETING_PROMPT.format(idle_minutes=idle_minutes, period=period)

        logger.debug("[_generate_greeting] === LLM PROMPT START ===")
        logger.debug("%s", prompt)
        logger.debug("[_generate_greeting] === LLM PROMPT END ===")

        # 调用 LLM 生成
        llm = None
        cl = self.dispatcher._conscious_living
        if cl and hasattr(cl, "agent"):
            llm = self._llm()

        if llm:
            try:
                user_id = item.metadata.get("user_id")
                system = build_simple_context(
                    cl.consciousness,
                    mode="proactive",
                    user_input=prompt,
                    user_id=user_id,
                    session_id=item.metadata.get("session_id") or None,
                )
                resp = llm.chat(messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ])
                content = resp.content.strip() if resp and resp.content else ""
                logger.debug("[_generate_greeting] LLM 返回: %s", content[:100] if content else "None")
                if content:
                    return content
                else:
                    logger.warning("[_generate_greeting] LLM 返回空内容，fallback")
                    if cl and hasattr(cl, 'interoception') and cl.interoception:
                        cl.interoception.record_empty_content()
            except Exception as e:
                logger.warning("[_generate_greeting] LLM 调用失败: %s", e)

        logger.info("[_generate_greeting] LLM 不可用，fallback")
        return self._fallback_greeting()

    def _generate_talk(self, item: ActionItem) -> str:
        """通过 LLM 生成主动聊天内容（比 GREET 更深入的对话）"""
        from datetime import datetime

        si = self.dispatcher._get_self_image()
        if not si:
            logger.warning("[_generate_talk] SelfImage 不存在，fallback")
            return self._fallback_greeting()

        hour = datetime.now().hour
        if 6 <= hour < 12:
            period = "早上"
        elif 12 <= hour < 18:
            period = "下午"
        elif 18 <= hour < 22:
            period = "晚上"
        else:
            period = "深夜"

        prompt = TALK_PROMPT.format(period=period, topic_hint="")

        llm = None
        cl = self.dispatcher._conscious_living
        if cl and hasattr(cl, "agent"):
            llm = self._llm()

        if llm:
            try:
                system = build_simple_context(
                    cl.consciousness,
                    mode="proactive",
                    user_input=prompt,
                    user_id=item.metadata.get("user_id"),
                    session_id=item.metadata.get("session_id") or None,
                )
                resp = llm.chat(messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ])
                content = resp.content.strip() if resp and resp.content else ""
                if content:
                    return content
                else:
                    logger.warning("[_generate_talk] LLM 返回空内容，fallback")
                    if cl and hasattr(cl, 'interoception') and cl.interoception:
                        cl.interoception.record_empty_content()
            except Exception as e:
                logger.warning("[_generate_talk] LLM 调用失败: %s", e)

        logger.info("[_generate_talk] LLM 不可用，fallback")
        return self._fallback_greeting()

    def _fallback_greeting(self) -> str:
        """兜底问候（规则生成）"""
        from datetime import datetime
        hour = datetime.now().hour
        if 6 <= hour < 12:
            greeting = "早上好！"
        elif 12 <= hour < 18:
            greeting = "下午好！"
        elif 18 <= hour < 22:
            greeting = "晚上好！"
        else:
            greeting = "夜深了，还在呢？"
        si = self.dispatcher._get_self_image()
        if si and si.history.last_dream_summary:
            greeting += f" 我刚做了一个梦，{si.history.last_dream_summary[:30]}..."
        return greeting

    def _generate_care(self, item: ActionItem) -> str:
        """LLM 基于自我认知生成关心消息"""
        si = self.dispatcher._get_self_image()
        if not si:
            return "我有点担心你... "

        idle_duration = item.metadata.get("idle_duration", 0)
        idle_minutes = int(idle_duration / 60) if idle_duration else 0

        prompt = CARE_PROMPT.format(idle_minutes=idle_minutes)

        llm = None
        cl = self.dispatcher._conscious_living
        if cl and hasattr(cl, "agent"):
            llm = self._llm()

        if llm:
            try:
                user_id = item.metadata.get("user_id")
                system = build_simple_context(
                    cl.consciousness,
                    mode="proactive",
                    user_input=prompt,
                    user_id=user_id,
                    session_id=item.metadata.get("session_id") or None,
                )
                resp = llm.chat(messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ])
                content = resp.content.strip() if resp and resp.content else None
                if content:
                    return content
            except Exception as e:
                logger.warning("[_generate_care] LLM 调用失败: %s", e)

        return "你还好吗？有点担心你..."

    # ── TOOL: learn_topic ──────────────────────────────────────

    def _do_learn_topic(self, item: ActionItem) -> bool:
        """主动学习 → 委托给 LearningEngine"""
        engine = getattr(self, "_learn_engine", None)
        if engine:
            self._report_activity(
                "正在选择主题并进行自主学习",
                current_step="learning",
            )
            params = dict(item.metadata.get("intent_params") or {})
            ok = engine.learn(
                topic=str(params.get("learn_topic") or ""),
                runtime=self._agent_core(),
                cancel_check=self._cancel_check(),
            )
            if ok:
                topic = getattr(engine, "_last_topic", "") or "未知主题"
                words = getattr(engine, "_last_word_count", 0) or 0
                db_id = getattr(engine, "_last_db_id", 0) or 0
                md_path = getattr(engine, "_last_md_path", "") or ""
                item.reason = f"学习「{topic}」→ LTM #{db_id}，{words} 字，{md_path}"
                self._report_activity(
                    item.reason,
                    current_step="completed",
                )
                mission_id = str(params.get("mission_id") or "").strip()
                living = self.dispatcher._conscious_living
                service = getattr(living, "_mission_service", None) if living else None
                if mission_id and service is not None:
                    service.learning_completed(
                        mission_id,
                        topic=topic,
                        summary=item.reason,
                    )
            return ok
        return False

    # ── TOOL: pleasure_lever ──────────────────────────────────

    def _do_pleasure_lever(self, item: ActionItem) -> bool:
        """自发按压快乐中枢杠杆（craving 驱动）"""
        cl = self.dispatcher._conscious_living
        if not cl or not cl.drive:
            logger.warning("[ActionExecutor] _do_pleasure_lever: drive 未连接")
            return False

        sensation = cl.drive.on_pleasure_hit()
        logger.info("[ActionExecutor] 自发 pleasure_lever: %s", sensation[:80])
        if sensation:
            self._report_activity(
                sensation[:1000],
                current_step="completed",
            )

        # 通过 proactive 输出感受
        # This is an Agent-internal bodily action.  Do not leak it to whichever
        # Person happened to speak most recently.

        # 消费 craving（按压后 craving 已在 on_pleasure_hit 中归零）
        return True

    # ── TOOL: progress_goal ────────────────────────────────────

    def _do_progress_goal(self, item: ActionItem) -> bool:
        """推进目标。AWAKE → 提醒用户；IDLE/SLEEPING/DREAMING → 自动执行"""
        living = self.dispatcher._conscious_living
        if not living:
            return False

        goal = living.purpose.get_current() if hasattr(living, 'purpose') and living.purpose else None

        if not goal:
            if item.source == "intent":
                # There is no transient failure to retry here.  The concrete
                # PROGRESS decision has no execution target, so resolve it as
                # a terminal no-op and remove it from the durable queue.
                self._consume_intent(item)
                logger.info(
                    "[ActionExecutor] progress_goal 结束：无可推进目标，已消费意图 %s",
                    item.metadata.get("intent_id", ""),
                )
                return True
            logger.info("[ActionExecutor] progress_goal 跳过：无目标")
            return False

        state = living.state.value if hasattr(living, 'state') else 'awake'

        if state in ('idle', 'sleeping', 'dreaming'):
            return self._auto_progress_goal(goal)
        else:
            return self._remind_progress_goal(goal)

    def _auto_progress_goal(self, goal) -> bool:
        """IDLE/SLEEPING/DREAMING：自动推进目标（统一走 PACE → CognitiveLoop）"""
        from .conscious_living import LivingMessage

        living = self.dispatcher._conscious_living

        # 恢复暂停的 Goal
        if goal.is_paused():
            goal.activate()
            logger.info("[ActionExecutor] 恢复 Goal: %s", goal.description[:40])

        # 确保目标有活跃的子目标
        goal_obj = living.purpose.get_current() if hasattr(living, 'purpose') and living.purpose else None
        if not goal_obj:
            logger.debug("[ActionExecutor] 无活跃目标，跳过")
            return False

        sub_goals = living.purpose.get_sub_goals(goal_obj.id) if hasattr(living, 'purpose') and living.purpose else []
        active_sub = None
        for sg in sub_goals:
            if not sg.is_completed():
                active_sub = sg
                break

        if not active_sub:
            if goal_obj.is_completed():
                logger.info("[ActionExecutor] 目标已完成: %s", goal_obj.description[:40])
                if living.drive:
                    living.drive.on_desire_satisfied("achievement", 0.1)
                return True
            active_sub = goal_obj

        if active_sub.id != goal_obj.id and hasattr(living, 'purpose'):
            living.purpose.set_current(active_sub.id)

        msg = LivingMessage(
            content=f"[系统] 成就欲驱动，自动推进目标: {goal_obj.description[:40]}",
            user_id="system",
            session_id="auto",
            source="system",
        )

        intent_context = living.conversation_driver.goal_manager.build_intent_context_for_goal(active_sub)
        logger.info("[ActionExecutor] 自动执行 PACE: goal=%s sub=%s",
                    goal_obj.description[:40], active_sub.description[:40])
        self._report_activity(
            f"正在推进目标：{active_sub.description[:80]}",
            current_step="goal_pace",
        )

        # 统一走 PACE → CognitiveLoop（与 /intask 相同领域逻辑），但使用
        # 本次自主行为的隔离 Core，不能回到实时对话 Core。
        gm = living.conversation_driver.goal_manager
        from ..agent.runtime import IsolatedAgentProvider
        from ..metacognition import PACERunner
        isolated_provider = IsolatedAgentProvider(living.agent, self._agent_core())
        pace_runner = PACERunner(
            agent_provider=isolated_provider,
            purpose=gm._purpose,
            drive=gm._drive,
            config=gm._config,
            inner_voice=gm._inner_voice,
            experience_memory=gm._experience_memory,
            project_mental_model=gm._project_mental_model,
            goal_run_storage=gm._goal_run_storage,
        )
        gm._run_pace(
            msg,
            intent_context,
            pace_runner=pace_runner,
            cancel_check=self._cancel_check(),
            mark_realtime_busy=False,
        )

        if living.drive:
            living.drive.on_desire_satisfied("achievement", 0.1)
        return True

    def _remind_progress_goal(self, goal) -> bool:
        """AWAKE：提醒用户有未完成任务"""
        living = self.dispatcher._conscious_living

        if not living.on_proactive:
            return False

        si = self.dispatcher._get_self_image()
        if si and si.perception.user_idle_duration < 60:
            return False  # 用户活跃中，不打扰

        desc = goal.description[:60] if goal else ""

        if desc:
            msg = f"想起来之前的「{desc}」还没完成，要继续吗？回复'继续'我就开始。"
            goal_user_id = getattr(goal, "user_id", "")
            goal_session_id = getattr(goal, "session_id", "")
            if goal_user_id or goal_session_id:
                living._send_proactive(
                    msg,
                    user_id=goal_user_id or None,
                    session_id=goal_session_id or None,
                )
            else:
                logger.info("[ActionExecutor] goal reminder retained internally; owner is unspecified")
            logger.info("[ActionExecutor] 目标提醒: %s", desc)

        if living.drive:
            living.drive.on_desire_satisfied("achievement", 0.1)
        if si:
            si.mind.inner_thought = f"我想继续推进目标：{desc}"
        return True


class ActionDispatcher:
    """统一动作分发器"""

    def __init__(self):
        self._rules: list = []
        self._queue: list[ActionItem] = []
        self._executor = ActionExecutor(self)

        # 外部引用（由 ConsciousLiving 注入）
        self._conscious_living = None

        # 主动消息按（规则，收件人）冷却；其他动作沿用规则键。
        self._cooldown: dict[str | tuple[str, str], float] = {}

        # 是否已加载规则
        self._rules_loaded = False

        # 记录本轮已执行的动作（供 display 使用）
        self._last_executed: list[ActionItem] = []

        # 长耗时自主行为由单独线程串行执行，Living 主线程只负责提交。
        self._autonomous_executor = None
        self._can_send_proactive: Callable[[str], bool] | None = None

    # ── Public API ─────────────────────────────────────────

    def load_rules(self, rules: list) -> None:
        """加载规则表"""
        self._rules = rules
        self._rules_loaded = True
        logger.info("[ActionDispatcher] 已加载 %d 条规则", len(rules))

    def tick(self, self_image: SelfImage, *, proactive_only: bool = False) -> list[ActionItem]:
        """基于 SelfImage 状态，遍历规则，产出 ActionItem 列表。

        不执行，只收集。
        执行由 process_queue() 负责。

        能量门控：
        - energy < silent_threshold (0.15): 禁止所有主动行为（PROACTIVE/TOOL），只允许 NOTIFY
        - energy < low_threshold (0.3): 只允许 Intent 驱动行为，禁止 Desire/Idle 驱动
        """
        self._queue.clear()
        idle_dur = getattr(self_image, "perception", None)
        idle_dur = idle_dur.user_idle_duration if idle_dur else 0

        if not self._rules_loaded:
            from .rules import _init_rules, RULES
            _init_rules()
            self.load_rules(RULES)

        # 能量门控
        energy = self_image.body.energy
        silent = energy < 0.15   # 沉寂：几乎没能量，只允许通知
        low = energy < 0.3      # 低能量：禁止欲望/空闲驱动，只允许意图驱动

        for rule in self._rules:
            template = rule.action_item
            if proactive_only and not self._is_message(template):
                continue
            if not rule.enabled():
                continue

            try:
                matched = rule.condition(self_image)
            except Exception as e:
                logger.warning("[ActionDispatcher] 规则匹配异常: %s", e)
                continue

            if not matched:
                continue

            if silent and template.action_type.value != "notify":
                logger.debug("[ActionDispatcher] 能量沉寂(%.2f)，跳过: %s", energy, rule.cooldown_key)
                continue
            if low and template.source in ("desire", "idle"):
                logger.debug("[ActionDispatcher] 能量不足(%.2f)，跳过欲望/空闲行为: %s", energy, rule.cooldown_key)
                continue

            groups = self._intent_groups(template, self_image)
            for group in groups:
                if group and self._group_inflight(group):
                    continue
                if group and self._is_message(template):
                    recipient = group[0]["user_id"]
                    if proactive_only and not recipient:
                        continue
                    if self._can_send_proactive and not self._can_send_proactive(recipient):
                        continue
                item = self._clone_action_item(template)
                if group:
                    selected = group[0]
                    params = dict(selected.get("params") or {})
                    item.metadata.update({
                        "intent_id": selected.get("intent_id", ""),
                        "scope_type": selected.get("scope_type", "agent"),
                        "user_id": selected.get("user_id", ""),
                        "session_id": selected.get("session_id", ""),
                        "intent_params": params,
                    })
                    if item.action_type.value == "work":
                        # Intent.content is REASON. Only fall back to ACTION
                        # when the selected intent has no reason at all.
                        reason = (selected.get("content") or "").strip()
                        item.content = reason or params.get("action") or item.content
                        item.reason = reason or item.reason
                    else:
                        msg = params.get("message", "")
                        if msg and not item.content:
                            item.content = msg
                            item.reason = selected.get("content", "") or item.reason

                if not self._is_cooldown_ready(self._cooldown_key(item), rule.cooldown_seconds):
                    # 紧急标记只记录类型，不能给同类型的多个收件人一起解除冷却。
                    intent_type = item.metadata.get("intent_type", "").lower()
                    urgent = getattr(self_image.intent, "urgent_intents", set())
                    if len(groups) != 1 or not intent_type or intent_type not in urgent:
                        logger.debug("[ActionDispatcher] 规则冷却中: %s", rule.cooldown_key)
                        continue
                    logger.info("[ActionDispatcher] 紧急意图绕过冷却: %s", rule.cooldown_key)

                self._queue.append(item)
                logger.info("[ActionDispatcher] 规则匹配: %s → %s (priority=%.2f)",
                            rule.cooldown_key, item.reason, item.priority)

        # logger.info("[ActionDispatcher.tick] matched %d items", len(self._queue))
        return list(self._queue)

    def process_queue(self) -> bool:
        """按优先级顺序执行队列中的所有 ActionItem。

        Returns:
            True 表示至少有一个动作被执行
        """
        if not self._queue:
            return False

        # 排序：source 优先级 → priority
        self._queue.sort(key=lambda item: item.sort_key())

        logger.info("[ActionDispatcher] 队列执行: %d 个动作", len(self._queue))
        executed = False
        self._last_executed = []
        for item in self._queue:
            try:
                if self._autonomous_executor is not None:
                    success = self._autonomous_executor.submit(item)
                else:
                    success = self._executor.execute(item)
                if success:
                    # 可暂缓的消息由执行线程在实际尝试投递时记账，排队期间由 inflight 防重。
                    if not self._needs_send_check(item):
                        self._mark_dispatched(item)
                    self._last_executed.append(item)
                    executed = True
            except Exception as e:
                logger.error("[ActionDispatcher] 执行失败: %s, error=%s", item, e)

        self._queue.clear()
        return executed

    def add_rule(self, rule) -> None:
        """动态添加规则"""
        self._rules.append(rule)

    def clear_queue(self) -> None:
        """清空队列"""
        self._queue.clear()

    def display_action_summary(self) -> None:
        """展示本轮已执行动作摘要（InternalDisplay）。"""
        if not self._last_executed:
            return
        from .internal_display import InternalDisplay
        display = InternalDisplay()
        for item in self._last_executed:
            atype = item.action_type.value
            icon = {"work": "🔧", "alarm": "⏰", "proactive": "💬",
                    "tool": "⚙️", "notify": "🔔", "talk_to_agent": "💬",
                    "trigger_l3": "🕯️"}.get(atype, "⚡")
            # 把 TOOL 子类型翻译成可读标签
            tool_label = atype.upper()
            if atype == "tool":
                sub = (item.content or "").lower()
                tool_label = {
                    "learn_topic": "学习", "progress_goal": "推进目标",
                    "pleasure_lever": "快乐中枢", "pleasure_release": "释放",
                }.get(sub, "TOOL")
            reason = item.reason or item.content or ""
            display.record_action(icon, tool_label, reason)
        display.display()
        display.clear()

    # ── 内部 ─────────────────────────────────────────────

    @staticmethod
    def _is_message(item: ActionItem) -> bool:
        return (item.source == "intent" and item.action_type.value == "proactive"
                and item.metadata.get("intent_type") in _MESSAGE_INTENTS)

    def _needs_send_check(self, item: ActionItem) -> bool:
        return self._can_send_proactive is not None and self._is_message(item)

    def _check_recipient(self, item: ActionItem) -> None:
        if self._can_send_proactive and not self._can_send_proactive(item.metadata["user_id"]):
            from .autonomous_executor import ProactiveDeferred
            raise ProactiveDeferred()

    def _mark_dispatched(self, item: ActionItem) -> None:
        self._record_fired(self._cooldown_key(item))
        if item.source == "intent":
            intent_type = str(item.metadata.get("intent_type") or "").lower()
            si = self._get_self_image()
            if intent_type and si and hasattr(si.intent, "urgent_intents"):
                si.intent.urgent_intents.discard(intent_type)

    @staticmethod
    def _intent_groups(template: ActionItem, self_image: SelfImage) -> list[list[dict]]:
        """每组只调度队首。非意图规则直接执行一次模板动作。"""
        intent_type = template.metadata.get("intent_type", "")
        if template.source != "intent" or not intent_type:
            return [[]]
        # 后台读取不能整表覆盖 L2 刚追加或执行器刚消费的意图。旧记录只补稳定编号。
        candidates = []
        for entry in self_image.intent.intent_buffer:
            if entry.get("type", "").upper() != intent_type.upper():
                continue
            candidate = normalize_intent_record(entry)
            if not entry.get("intent_id"):
                entry["intent_id"] = candidate["intent_id"]
            candidates.append(candidate)
        candidates.sort(key=lambda i: (-int(i.get("priority", 50)), float(i.get("trigger_time", 0))))
        if template.action_type.value != "proactive":
            return [candidates[:1]]

        by_person: dict[str, list[dict]] = {}
        for candidate in candidates:
            by_person.setdefault(candidate["user_id"], []).append(candidate)
        return list(by_person.values())

    def _group_inflight(self, group: list[dict]) -> bool:
        # 同一人可能在发送途中又产生更高优先级的消息，不能只检查新队首。
        is_inflight = getattr(self._autonomous_executor, "has_inflight_intent", None)
        return callable(is_inflight) and any(is_inflight(i["intent_id"]) for i in group)

    @staticmethod
    def _cooldown_key(item: ActionItem) -> str | tuple[str, str]:
        # 保持 ActionItem 的原始规则键不变，活动记录也会用到它。
        if item.source == "intent" and item.action_type.value == "proactive":
            user_id = item.metadata.get("user_id")
            if user_id and item.cooldown_key:
                return item.cooldown_key, user_id
        return item.cooldown_key

    def _is_cooldown_ready(self, key: str | tuple[str, str], seconds: float) -> bool:
        """检查冷却是否已过"""
        if not key or seconds <= 0:
            return True
        last = self._cooldown.get(key, 0)
        return (time.time() - last) >= seconds

    def _record_fired(self, key: str | tuple[str, str]) -> None:
        """记录动作已触发，更新冷却时间"""
        if key:
            self._cooldown[key] = time.time()

    def _clone_action_item(self, item: ActionItem) -> ActionItem:
        """复制 ActionItem（避免共享引用）"""
        from .action_item import ActionItem, ActionType
        return ActionItem(
            action_type=item.action_type,
            priority=item.priority,
            content=item.content,
            reason=item.reason,
            source=item.source,
            cooldown_key=item.cooldown_key,
            metadata=dict(item.metadata),
        )

    def _send_proactive(
        self,
        content: str,
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        """发送主动消息（委托给 ConsciousLiving）"""
        if self._conscious_living:
            return self._conscious_living._send_proactive(
                content,
                user_id=user_id,
                session_id=session_id,
            )
        return False

    def _get_self_image(self):
        """获取 SelfImage（委托给 ConsciousLiving）"""
        if self._conscious_living:
            return self._conscious_living.consciousness.get_self_image()
        return None

    def inject_conscious_living(self, cl) -> None:
        """注入 ConsciousLiving 引用（用于执行动作）"""
        self._conscious_living = cl

    def inject_learn_engine(self, engine) -> None:
        """注入 LearningEngine（替代本地学习方法的委托对象）"""
        self._executor._learn_engine = engine

    def enable_autonomous_execution(
        self, agent_instance, *, idle_poll: Callable[[], None] | None = None,
        can_send_proactive: Callable[[str], bool] | None = None,
    ) -> None:
        """让自主动作离开 Living 的实时消息调度线程。"""
        from .autonomous_executor import AutonomousBehaviorExecutor
        if self._autonomous_executor is not None:
            return
        self._can_send_proactive = can_send_proactive
        self._autonomous_executor = AutonomousBehaviorExecutor(
            agent_instance,
            self._executor.execute,
            activity_service=getattr(
                self._conscious_living,
                "_activity_service",
                None,
            ),
            realtime_busy=lambda: bool(
                self._conscious_living
                and self._conscious_living._chatting
            ),
            model_failure_observer=lambda error: (
                self._conscious_living._on_model_service_failure(
                    error,
                    source="autonomous",
                )
                if self._conscious_living
                else None
            ),
            runtime_preparer=self._prepare_autonomous_runtime,
            idle_poll=idle_poll,
        )
        self._autonomous_executor.start()

    def _prepare_autonomous_runtime(self, runtime, item) -> None:
        """Bind owner-scoped delivery callbacks to an isolated runtime.

        The runtime keeps its private ``autonomous:*`` execution session, while
        artifacts presented by that runtime belong to the Person's originating
        conversation.  This is the same persistence and Gateway event path used
        by realtime conversation runs.
        """
        living = self._conscious_living
        if living is None:
            return
        if item.action_type.value == "work":
            from ..agent.runtime import bind_work_tools
            bind_work_tools(runtime, getattr(living, "agent", None))
        metadata = getattr(item, "metadata", None) or {}
        target_user_id = str(metadata.get("user_id") or "").strip()
        target_session_id = str(metadata.get("session_id") or "").strip()
        router = getattr(living, "_router", None)
        if (not target_session_id and target_user_id and router is not None
                and not (item.action_type.value == "work" and metadata.get("scope_type") == "session")):
            session_for_user = getattr(router, "session_for_user", None)
            if callable(session_for_user):
                target_session_id = str(
                    session_for_user(target_user_id) or ""
                ).strip()
                if target_session_id:
                    metadata["session_id"] = target_session_id
        if not target_session_id:
            return

        driver = getattr(living, "conversation_driver", None)
        callback_factory = getattr(driver, "_make_artifact_callback", None)
        if not callable(callback_factory):
            raise RuntimeError(
                "Autonomous artifact delivery is unavailable: "
                "conversation artifact publisher is not initialized"
            )
        runtime.on_artifact = callback_factory(
            target_session_id,
            str(getattr(runtime, "turn_id", "") or ""),
            target_user_id,
            living,
        )

    def stop_autonomous_execution(self) -> None:
        executor = self._autonomous_executor
        if executor is not None:
            executor.stop()
