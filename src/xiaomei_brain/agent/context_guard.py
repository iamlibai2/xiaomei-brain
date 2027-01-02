"""ContextGuard: LLM 客户端包装器，自动裁剪超长上下文。

只处理发送给模型的副本，不改执行记录。流式和非流式请求共用同一预算。
"""

from __future__ import annotations

import logging
from typing import Any

from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.llm.usage import current_usage_context

logger = logging.getLogger(__name__)

# A tool step can return multiple results. Limit both an individual result
# (characters) and the whole batch (estimated tokens).
_NEW_RESULT_CHARS, _NEW_BATCH_TOKENS = 12_000, 12_000
_OLD_RESULT_CHARS, _OLD_BATCH_TOKENS = 2_000, 2_400


def _count_msg_tokens(msg: dict) -> int:
    """估算单条消息的 token 数（支持 str 和数组 content）。"""
    tokens = 0
    content = msg.get("content", "")
    if isinstance(content, str):
        tokens += estimate_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                tokens += estimate_tokens(part.get("text", ""))
            elif isinstance(part, dict) and part.get("type") == "image_url":
                # 图片按 85 tokens 估算（OpenAI 经验值）
                tokens += 85
    for tc in msg.get("tool_calls") or ():
        args = str(tc.get("function", {}).get("arguments", ""))
        tokens += estimate_tokens(args)
    return tokens


def _count_total(messages: list[dict]) -> int:
    """估算消息列表的总 token 数。"""
    return sum(_count_msg_tokens(m) for m in messages)


def _group_protocol_units(messages: list[dict]) -> list[list[dict]]:
    """Build protocol-valid atomic units from non-system messages.

    One assistant message may request several tools.  The assistant request and
    all of its consecutive tool results must therefore be retained or removed
    together.  Orphan tool results are never safe to send to an OpenAI-style
    provider and are discarded here.
    """
    units: list[list[dict]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        role = message.get("role")
        tool_calls = message.get("tool_calls") or []

        if role == "assistant" and tool_calls:
            expected_ids = {
                str(call.get("id") or "")
                for call in tool_calls
                if call.get("id")
            }
            unit = [message]
            found_ids: set[str] = set()
            cursor = index + 1
            while cursor < len(messages) and messages[cursor].get("role") == "tool":
                tool_message = messages[cursor]
                tool_call_id = str(tool_message.get("tool_call_id") or "")
                if tool_call_id in expected_ids:
                    unit.append(tool_message)
                    found_ids.add(tool_call_id)
                cursor += 1

            if expected_ids and found_ids == expected_ids:
                units.append(unit)
            else:
                # Preserve any visible assistant text, but never send an
                # incomplete tool request or its now-orphaned results.
                clean_message = dict(message)
                clean_message.pop("tool_calls", None)
                units.append([clean_message])
            index = cursor
            continue

        if role == "tool":
            logger.warning(
                "[ContextGuard] Dropped orphan tool result: %s",
                message.get("tool_call_id") or "unknown",
            )
            index += 1
            continue

        units.append([message])
        index += 1

    return units


def _preview(text: str, chars: int, budget: int) -> str:
    """Keep both ends (e.g. column names and final errors), never a silent cut."""
    if len(text) <= chars and estimate_tokens(text) <= budget:
        return text
    note = f"\n【仅预览首尾，原结果共 {len(text)} 字符，中间已省略。需要细节请缩小查询范围或分段读取。】\n"
    if estimate_tokens(note) > budget:
        note = "【中间已省略】"
    room = min(chars - len(note), max(0, budget - estimate_tokens(note)) * 4)
    while room > 0:
        tail = room // 4
        excerpt = text[:room - tail] + note + text[len(text) - tail:]
        if estimate_tokens(excerpt) <= budget:
            return excerpt
        room //= 2
    return note


def _project_batch(unit: list[dict], *, latest: bool, available: int) -> list[dict]:
    """Share the budget within one atomic call group, keeping small results first."""
    chars, remaining = ((_NEW_RESULT_CHARS, _NEW_BATCH_TOKENS) if latest
                        else (_OLD_RESULT_CHARS, _OLD_BATCH_TOKENS))
    if latest:
        remaining = min(remaining, available - _count_msg_tokens(unit[0]))
    result = list(unit)
    indices = []
    for index, message in enumerate(unit[1:], start=1):
        if isinstance(message.get("content"), str):
            indices.append(index)
        else:
            remaining -= _count_msg_tokens(message)
    indices.sort(key=lambda i: len(unit[i]["content"]))
    for pos, index in enumerate(indices):
        text = unit[index]["content"]
        excerpt = _preview(text, chars, remaining // (len(indices) - pos))
        if excerpt != text:
            result[index] = {**unit[index], "content": excerpt}
        remaining -= estimate_tokens(excerpt)
    return result


def _request_indices(units: list[list[dict]], category: str) -> set[int]:
    """Protect the actual task, including when steering or a closing instruction follows."""
    users = [i for i, unit in enumerate(units) if unit[0].get("role") == "user"]
    if not users or units[-1][-1].get("role") == "assistant":
        return set()
    last = users[-1]
    turn_id = units[last][0].get("turn_id")
    if turn_id:
        return {i for i in users if units[i][0].get("turn_id") == turn_id}
    # Isolated WORK starts with the task and has no per-message turn IDs.
    if category in {"autonomous", "memory"}:
        return {users[0], last}
    return {last}


def _trim_messages(messages: list[dict], max_tokens: int) -> list[dict]:
    """Reserve the system and active request, then take newest whole exchanges.

    Never drop the task to make room for its results. A tool call and every
    response to it are kept or removed together.
    """
    if not messages:
        return messages

    system = messages[:1] if messages[0].get("role") == "system" else []
    units = _group_protocol_units(messages[len(system):])
    category = current_usage_context().category
    # Keep other internal calls (e.g. Dream2) on their existing trim policy.
    live = category in {"conversation", "autonomous", "memory", "other"} and any(
        len(unit) > 1 for unit in units
    )
    pinned = _request_indices(units, category) if live else set()
    # A steering/closing message may follow the tools before their first read.
    # Never promote results from a previous conversation turn.
    latest_step = len(units) - 1
    while latest_step in pinned:
        latest_step -= 1
    if pinned and latest_step < min(pinned):
        latest_step = -1
    remaining = max_tokens - _count_total(system) - sum(_count_total(units[i]) for i in pinned)
    if pinned and remaining < 0:
        raise ValueError("系统上下文和当前任务已超过上下文预算，请缩小输入范围")

    keep = set(pinned)
    for i in reversed(range(len(units))):
        if i in pinned:
            continue
        unit = units[i]
        latest = i == latest_step
        if live and len(unit) > 1:
            unit = _project_batch(unit, latest=latest, available=remaining)
        cost = _count_total(unit)
        if cost > remaining:
            if latest and pinned and len(unit) > 1:
                raise ValueError("当前任务和最近一组工具调用无法同时放入上下文，请缩小输入范围")
            break
        units[i] = unit
        keep.add(i)
        remaining -= cost

    kept = system + [message for i, unit in enumerate(units) if i in keep for message in unit]
    trimmed = len(messages) - len(kept)
    if trimmed > 0:
        logger.warning(
            "[ContextGuard] Trimmed %d messages (%d tokens retained)",
            trimmed, max_tokens - remaining,
        )
    return kept


class ContextGuard:
    """LLM 客户端包装器，自动控制上下文大小。

    Usage:
        guard = ContextGuard(llm_client, max_tokens=80000)
        agent = Agent(llm=guard, tools=...)
        # 每次 agent 调用 llm.chat() 时自动裁剪
    """

    def __init__(self, llm, max_tokens: int = 80000):
        self._llm = llm
        self.max_tokens = max_tokens

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        log_level: int | None = None,
        cancel_check=None,
    ):
        trimmed = _trim_messages(messages, self.max_tokens)
        return self._llm.chat(
            trimmed,
            tools=tools,
            log_level=log_level,
            cancel_check=cancel_check,
        )

    def chat_stream(self, messages, tools=None, cancel_check=None):
        return self._llm.chat_stream(
            _trim_messages(messages, self.max_tokens),
            tools=tools,
            cancel_check=cancel_check,
        )

    def set_model(self, model: str, base_url: str | None = None, api_key: str | None = None) -> None:
        self._llm.set_model(model, base_url=base_url, api_key=api_key)

    def __getattr__(self, name: str):
        return getattr(self._llm, name)
