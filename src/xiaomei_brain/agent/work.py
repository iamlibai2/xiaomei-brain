"""One autonomous WORK run. No foreground messages, steering or conversation writes."""

from __future__ import annotations

from collections import Counter
import json
import logging
import time
from typing import Callable

from ..cognition import CognitiveWork
from ..cognition.reply import public_reply
from ..llm.client import LLMCancelled
from ..llm.usage import execution_trace_context
from ..tools.registry import split_tool_control
from . import cli_display
from .core import (
    Agent, MAX_BLOCKED_TOOL_RETRIES_PER_RUN, REPEATED_TOOL_FAILURE_MESSAGE,
    REPEATED_TOOL_LOOP_MESSAGE, _RepeatedToolResultGuard, _include_published_artifacts,
    _parse_tool_arguments, _tool_result_failed,
)
from .message_utils import clean_messages, strip_orphaned_assistant_tool_calls, strip_orphaned_tool_messages
from .render_execution_context import (
    _WORK_REVIEW_PROMPT, _section_enabled, append_system_context, current_execution_selection,
    prepare_execution_selection, render_step_selection_context,
)

logger = logging.getLogger(__name__)


class WorkRun:
    """Keep the task, its read authority and the ReAct history local to one invocation."""

    def __init__(self, agent: Agent, origin: str, cancel: Callable[[], bool] | None,
                 cognition: CognitiveWork | None):
        self.agent = agent
        self.origin = origin
        self.cancel = cancel or (lambda: False)
        self.cognition = cognition
        self.calls = Counter()
        self.failures = Counter()
        self.guard = _RepeatedToolResultGuard()
        self.blocked_repeats = self.blocked_failures = 0
        self.pending: dict[str, str] = {}
        self.presented: set[str] = set()

    def _select(self, query, step):
        agent = self.agent
        if agent._dynamic_loader:
            context = render_step_selection_context(agent, query, [])
            with agent._vector_trace_scope():
                tools, selection = agent._dynamic_loader.select_openai_tools_with_selection(context, step=step)
        else:
            tools = agent.tools.to_openai_tools() if agent.tools else []
            selection = {"step": step, "core": [], "required": [], "discovered": [], "semantic": []}
        available = []
        for spec in tools or ():
            name = spec["function"]["name"]
            definition = agent.tools.get(name)
            if definition and (definition.max_calls_per_run is None
                               or self.calls[name] < definition.max_calls_per_run):
                available.append(spec)
        return available or None, selection

    def _invoke(self, tc, args, error, observation):
        agent = self.agent
        key = (tc.name, "invalid" if error else json.dumps(args, sort_keys=True))
        definition = agent.tools.get(tc.name) if agent.tools else None
        limit = definition.max_calls_per_run if definition else None
        over_limit = limit is not None and self.calls[tc.name] >= limit
        if over_limit or self.guard.should_block(key):
            self.blocked_repeats += 1
            reason = f"reached its per-run limit of {limit}" if over_limit else "returned the same result twice"
            return f"Blocked repeated call: {tc.name} {reason}. Use existing results or change approach.", {}
        self.blocked_repeats = 0
        if self.failures[key] >= 3:
            self.blocked_failures += 1
            return f"Blocked retry: {tc.name} failed three times. Change approach or report the problem.", {}

        control = {}
        if error:
            result = error
        else:
            self.calls[tc.name] += 1
            with agent._llm_usage_scope("autonomous"):
                raw = agent._execute_tool_call(
                    tc.id, tc.name, args, cancel_check=self.cancel,
                    observation=observation, origin_session_id=self.origin,
                )
            result, control = split_tool_control(raw)
        if (observation.get("status") == "completed" and not self.cancel()
                and not _tool_result_failed(result)):
            published = None
            if agent.on_artifact:
                try:
                    published = agent.on_artifact(tc.id, tc.name, args, result)
                    result = _include_published_artifacts(tc.name, result, published)
                except Exception:
                    logger.exception("[WORK] 产物发布失败")
            if tc.name == "present_artifacts" and not published:
                result = "Error: 未收到产物发布回执，尚未确认交付。"
            else:
                agent._track_artifact_delivery(tc.name, result, self.pending, self.presented)
        if _tool_result_failed(result) or observation.get("status") != "completed":
            self.failures[key] += 1
            self.guard.reset()
            return result, control

        self.failures.pop(key, None)
        self.guard.record_success(key, result)
        if self.cognition is not None:
            try:
                self.cognition.observations.tool(tc.name, result, None, subject_ref=args.get("subject_ref"))
            except Exception:
                logger.exception("[WORK] 查阅记录失败: %s", tc.name)
        return result, control

    def _tool_step(self, tc):
        agent = self.agent
        args, error = _parse_tool_arguments(tc.arguments)
        index = agent.tool_call_buffer.add(tc.name, args, "")
        observation = {"started_at": time.time(), "status": "blocked"}
        print(cli_display.get_hint(tc.name), flush=True)
        cli_display.print_tool_call(index, tc.name, args)
        if agent.on_tool_start:
            agent.on_tool_start(index, tc.id, tc.name, args)
        result, control = self._invoke(tc, args, error, observation)
        record = agent.tool_call_buffer.get(index)
        if record:
            record.result = result
        if tc.name in {"edit", "edit_file"}:
            cli_display.print_edit_diff(index, tc.name, args, result)
        elif tc.name in {"write", "write_file", "write_visualization"}:
            cli_display.print_write_result(index, tc.name, args, result)
        else:
            cli_display.print_tool_result(index, result)
        if agent.on_tool_complete:
            agent.on_tool_complete(index, tc.id, tc.name, args, result)
        if agent.exp_stream:
            try:
                agent.exp_stream.log(
                    type="tool_exec", content=f"{tc.name}: {result}", user_id=agent.memory_scope_id,
                    session_id=agent.session_id, metadata={"tool_name": tc.name, "observation": observation},
                )
            except Exception:
                logger.debug("[WORK] 工具经历记录失败", exc_info=True)
        return result, control

    def _finish(self, messages, text):
        agent = self.agent
        if self.cancel():
            return ""
        if text:
            summary = agent._summarize_react_trace(messages, text, self.cognition)
            if self.cancel():
                return ""
            if agent.exp_stream and summary:
                try:
                    agent.exp_stream.log(type="react_summary", content=summary[:120], metadata={"label": "work"})
                except Exception:
                    logger.debug("[WORK] 工作摘要记录失败", exc_info=True)
            cli_display.print_react_result(public_reply(text), "work")
        if not self.cancel():
            agent._auto_present_artifact_outputs(self.pending, self.presented)
        return text

    def run(self, messages):
        agent = self.agent
        if self.cancel():
            return ""
        with agent._vector_trace_scope():
            messages, query = prepare_execution_selection(agent, messages)
        if _section_enabled(agent, "work_review"):
            messages = append_system_context(messages, _WORK_REVIEW_PROMPT)
        history = clean_messages(strip_orphaned_tool_messages(strip_orphaned_assistant_tool_calls(messages)))
        retries = Counter()
        # Match the existing WORK budget: one tool-free conclusion if the run exhausts its steps.
        for step in range(agent.max_steps + 1):
            if self.cancel():
                return ""
            closing = step == agent.max_steps
            if closing:
                tools, selection = None, {}
                history.append({"role": "user", "content": "请基于以上探索，直接输出你的最终结论。不要调用工具。"})
            else:
                tools, selection = self._select(query, step)
            request = clean_messages(history)
            agent._last_all_messages = request
            print("💭 思考中...", flush=True)
            with execution_trace_context(current_execution_selection(agent, step, selection)), \
                    agent._llm_usage_scope("autonomous"):
                try:
                    response = agent.llm.chat(messages=request, tools=tools, cancel_check=self.cancel)
                except LLMCancelled:
                    return ""
            if self.cancel():
                return ""
            if not response.tool_calls:
                # Provider reasoning is never a public answer.
                text = response.content or ""
                guard = agent._completion_guard_result(public_reply(text)) if text else None
                if guard:
                    if closing or retries[guard.key] >= guard.max_retries:
                        return guard.failure_message
                    retries[guard.key] += 1
                    history.extend([
                        {"role": "assistant", "content": public_reply(text)},
                        {"role": "user", "content": f"[Completion guard] {guard.reason} 请立即调用所需工具。"},
                    ])
                    continue
                return self._finish(request, text)
            if closing:
                return "本次工作已达到步数上限，未能完成。"
            history.append({
                "role": "assistant", "content": public_reply(response.content or ""),
                "reasoning_content": response.reasoning or "",
                "tool_calls": [{"id": tc.id, "type": "function",
                                "function": {"name": tc.name, "arguments": tc.arguments}}
                               for tc in response.tool_calls],
            })
            for tc in response.tool_calls:
                if self.cancel():
                    return ""
                result, control = self._tool_step(tc)
                if self.cancel():
                    return ""
                if control.get("type") == "handoff":
                    return str(control.get("message") or "").strip()
                history.append({"role": "tool", "tool_call_id": tc.id, "content": result})
                if self.blocked_failures >= MAX_BLOCKED_TOOL_RETRIES_PER_RUN:
                    return REPEATED_TOOL_FAILURE_MESSAGE
                if self.blocked_repeats >= MAX_BLOCKED_TOOL_RETRIES_PER_RUN:
                    return REPEATED_TOOL_LOOP_MESSAGE
