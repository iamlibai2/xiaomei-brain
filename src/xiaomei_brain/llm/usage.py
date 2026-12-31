"""Turn-local context and normalized records for LLM token accounting."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
import json
import re
from typing import Any, Iterator


@dataclass(frozen=True)
class UsageContext:
    person_id: str = ""
    session_id: str = ""
    turn_id: str = ""
    category: str = "other"


_CURRENT_EXECUTION_TRACE: ContextVar[dict[str, Any] | None] = ContextVar(
    "xiaomei_execution_trace",
    default=None,
)


@dataclass(frozen=True)
class LLMUsageRecord:
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    exact: bool = False
    latency_ms: float = 0.0
    person_id: str = ""
    session_id: str = ""
    turn_id: str = ""
    category: str = "other"
    raw_usage: dict[str, Any] | None = None
    input_breakdown: dict[str, int] | None = None

    @classmethod
    def from_usage(
        cls, provider: str, model: str, usage: dict[str, Any],
        latency_ms: float, total_tokens: int,
    ) -> LLMUsageRecord:
        context = current_usage_context()
        return cls(
            provider=provider, model=model, latency_ms=latency_ms,
            person_id=context.person_id, session_id=context.session_id,
            turn_id=context.turn_id, category=context.category,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cached_input_tokens=int(usage.get("cached_input_tokens") or 0),
            reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
            total_tokens=total_tokens, exact=bool(usage.get("exact")),
            raw_usage=dict(usage.get("raw") or {}),
            input_breakdown=dict(usage.get("input_breakdown") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_CURRENT_USAGE_CONTEXT: ContextVar[UsageContext] = ContextVar(
    "xiaomei_llm_usage_context",
    default=UsageContext(),
)


def current_usage_context() -> UsageContext:
    return _CURRENT_USAGE_CONTEXT.get()


def vision_usage_context():
    """Attribute a tool's vision call to the caller, never to the image's old session."""
    caller = current_usage_context()
    category = caller.category
    if category == "conversation":
        category = "conversation_vision"
    elif category == "other":
        category = "vision"
    return usage_context(
        person_id=caller.person_id, session_id=caller.session_id,
        turn_id=caller.turn_id, category=category,
    )


def current_execution_trace() -> dict[str, Any] | None:
    """Return selection evidence attached to the current LLM request."""
    value = _CURRENT_EXECUTION_TRACE.get()
    return dict(value) if isinstance(value, dict) else None


_TAG_PATTERNS = {
    "skills": (
        re.compile(r"<available_skills>[\s\S]*?</available_skills>", re.IGNORECASE),
    ),
    "workspace": (
        re.compile(r"<workspace_context>[\s\S]*?</workspace_context>", re.IGNORECASE),
        re.compile(r"<focused_workspace>[\s\S]*?</focused_workspace>", re.IGNORECASE),
    ),
}
_INVOCATION_PATTERN = re.compile(
    r"<用户明确选择的工作方式>[\s\S]*?</用户明确选择的工作方式>",
)


def estimate_input_breakdown(messages: list[dict], tools: list[dict] | None) -> dict[str, int]:
    """Estimate which prompt components occupy the input context.

    Providers expose only one input-token total. These component estimates are
    later scaled to that authoritative total; they are attribution, not an
    additional record of tool or Skill execution.
    """
    detailed = estimate_detailed_input_breakdown(messages, tools)
    return {
        "messages": detailed["user"] + detailed["assistant"] + detailed["other"],
        "system": detailed["system"],
        "tools": (
            detailed["tool_definitions"]
            + detailed["tool_calls"]
            + detailed["tool_results"]
        ),
        "skills": detailed["skills"],
        "workspace": detailed["workspace"],
    }


DETAILED_INPUT_KEYS = (
    "system",
    "user",
    "assistant",
    "tool_definitions",
    "tool_calls",
    "tool_results",
    "skills",
    "workspace",
    "other",
)


def estimate_detailed_input_breakdown(
    messages: list[dict],
    tools: list[dict] | None,
) -> dict[str, int]:
    """Estimate mutually exclusive model-input components in one pass."""
    from xiaomei_brain.base.message_utils import estimate_tokens

    result = {key: 0 for key in DETAILED_INPUT_KEYS}
    tool_names: dict[str, str] = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            call_id = str(call.get("id") or "")
            if call_id:
                tool_names[call_id] = str(function.get("name") or "")

    if tools:
        result["tool_definitions"] += estimate_tokens(
            json.dumps(tools, ensure_ascii=False, default=str)
        )

    for message in messages:
        role = str(message.get("role") or "")
        content = message.get("content", "")
        if isinstance(content, list):
            text = "\n".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("text")
            )
        else:
            text = str(content or "")

        if role == "tool":
            tool_name = tool_names.get(str(message.get("tool_call_id") or ""), "")
            target = "skills" if tool_name == "skill_view" else "tool_results"
            result[target] += estimate_tokens(text)
            continue

        remaining = text
        for target, patterns in _TAG_PATTERNS.items():
            for pattern in patterns:
                for match in pattern.findall(remaining):
                    result[target] += estimate_tokens(match)
                remaining = pattern.sub("", remaining)
        for match in _INVOCATION_PATTERN.findall(remaining):
            if "工作方法" in match or "Skill" in match:
                result["skills"] += estimate_tokens(match)
                remaining = remaining.replace(match, "", 1)

        if message.get("tool_calls"):
            result["tool_calls"] += estimate_tokens(json.dumps(
                message.get("tool_calls"), ensure_ascii=False, default=str,
            ))
        target = {
            "system": "system",
            "developer": "system",
            "user": "user",
            "assistant": "assistant",
        }.get(role, "other")
        result[target] += estimate_tokens(remaining)
    return result


def scale_input_breakdown(breakdown: dict[str, int], total: int) -> dict[str, int]:
    """Scale local component estimates so their sum equals provider input usage."""
    keys = ("messages", "system", "tools", "skills", "workspace")
    values = {key: max(0, int(breakdown.get(key, 0) or 0)) for key in keys}
    estimated = sum(values.values())
    target = max(0, int(total or 0))
    if target <= 0 or estimated <= 0:
        return values
    scaled = {key: int(values[key] * target / estimated) for key in keys}
    remainder = target - sum(scaled.values())
    if remainder:
        largest = max(keys, key=lambda key: values[key])
        scaled[largest] += remainder
    return scaled


def scale_detailed_input_breakdown(
    breakdown: dict[str, int],
    total: int,
) -> dict[str, int]:
    """Scale detailed estimates to the provider's authoritative input total."""
    values = {
        key: max(0, int(breakdown.get(key, 0) or 0))
        for key in DETAILED_INPUT_KEYS
    }
    estimated = sum(values.values())
    target = max(0, int(total or 0))
    if target <= 0 or estimated <= 0:
        return values
    scaled = {key: int(values[key] * target / estimated) for key in DETAILED_INPUT_KEYS}
    remainder = target - sum(scaled.values())
    if remainder:
        largest = max(DETAILED_INPUT_KEYS, key=lambda key: values[key])
        scaled[largest] += remainder
    return scaled


@contextmanager
def usage_context(
    *,
    person_id: str = "",
    session_id: str = "",
    turn_id: str = "",
    category: str = "other",
) -> Iterator[None]:
    token = _CURRENT_USAGE_CONTEXT.set(
        UsageContext(
            person_id=str(person_id or ""),
            session_id=str(session_id or ""),
            turn_id=str(turn_id or ""),
            category=str(category or "other"),
        )
    )
    try:
        yield
    finally:
        _CURRENT_USAGE_CONTEXT.reset(token)


@contextmanager
def execution_trace_context(value: dict[str, Any] | None) -> Iterator[None]:
    """Attach execution-selection evidence to exactly one model request."""
    token = _CURRENT_EXECUTION_TRACE.set(dict(value) if isinstance(value, dict) else None)
    try:
        yield
    finally:
        _CURRENT_EXECUTION_TRACE.reset(token)
