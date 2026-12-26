"""memory_search — 想一想工具，扩散激活记忆搜索。

人类碰到不确定的事时会停下来想一想——通过当前线索激活记忆，
再从记忆沿关系扩散，想起更多相关的事。

这个工具做到：
1. 语义召回种子记忆
2. 沿关系链扩散 1-2 跳（spreading activation）
3. 合并去重，按相关度排序返回

日常场景均可使用：
- 不确定的事、不知道该说什么 → 想一想
- 对方提到之前聊过的事但记不清 → 想一想
- 需要回忆相关经验再回答 → 想一想
"""

from __future__ import annotations

from typing import Any

from ..base import Tool, tool
from ..execution_context import current_tool_execution
from ...memory.scope import conversation_owner


def create_memory_search_tools(agent: Any = None) -> list[Tool]:
    """Create memory_search tool with spreading activation.

    Args:
        agent: AgentInstance reference for lazy dependency resolution.
    """

    def _longterm():
        return getattr(agent, "longterm_memory", None) if agent else None

    @tool(
        name="memory_search",
        max_calls_per_run=4,
        description=(
            "通用的'想一想'工具。当你对一件事不确定、记不清、或者需要回忆相关经验时使用。"
            "不是简单关键词搜索——会从当前线索扩散激活，找到关联记忆。"
            "适用于对方明确询问过去发生的事、既往约定或历史经验，而当前上下文不足以回答的场景。"
        ),
    )
    def memory_search(query: str, top_k: int = 5) -> str:
        """Search memories with spreading activation.

        Args:
            query: 你想回忆的事或场景描述，越具体越好
            top_k: 种子记忆条数，默认 5
        """
        longterm = _longterm()
        if not longterm:
            return "记忆系统未初始化。"

        execution = current_tool_execution()
        if execution is not None:
            user_id = execution.person_id
            if user_id and execution.session_id:
                user_id = conversation_owner(
                    longterm._get_conn(), user_id, execution.session_id,
                )
        else:
            user_id = getattr(agent, "memory_scope_id", "") or getattr(agent, "user_id", "")
        if not user_id:
            return "无法确定本次查询的记忆归属。"

        import logging
        logger = logging.getLogger(__name__)
        logger.info("[MemorySearch] query='%s' user_id=%s top_k=%d", query, user_id, top_k)

        # ── 1. 语义召回种子记忆 ──────────────────────────
        seeds = longterm.recall(query, user_id=user_id, top_k=top_k)
        if not seeds:
            logger.info("[MemorySearch] No seed memories found")
            return f"没有找到与「{query}」相关的记忆。"

        # ── 2. 扩散激活：沿关系链扩散 1-2 跳 ─────────────
        seen: set[int] = set()
        all_memories: list[dict] = []

        for seed in seeds[:5]:
            seed_id = seed.get("id")
            if seed_id is None:
                continue
            if seed_id in seen:
                continue
            seen.add(seed_id)
            seed["hop"] = 0
            seed["relation_type"] = ""
            seed["_seed_query"] = query
            all_memories.append(seed)

            # 扩散 1-2 跳
            try:
                chain = longterm.get_relation_chain(seed_id, depth=2, user_id=user_id)
                for rel in chain:
                    mid = rel.get("memory_id")
                    if mid is not None and mid not in seen:
                        seen.add(mid)
                        rel["_seed_id"] = seed_id
                        rel["_seed_content"] = seed.get("content", "")[:50]
                        all_memories.append(rel)
            except Exception as e:
                logger.warning("[MemorySearch] relation chain failed for #%d: %s", seed_id, e)

        # ── 3. 排序：种子在前，扩散在后 ──────────────────
        def sort_key(m: dict) -> tuple[int, float]:
            hop = m.get("hop", 0)
            score = m.get("score", 0)
            if hop == 0:
                return (0, -score)
            return (hop, -score)

        all_memories.sort(key=sort_key)

        # ── 4. 按 type 分拣，三段式输出 ─────────────────
        import time as _time

        def time_label(memory: dict) -> str:
            event_start = memory.get("event_time")
            event_end = memory.get("event_time_end")
            if event_start:
                start = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(float(event_start)))
                if event_end and abs(float(event_end) - float(event_start)) >= 60:
                    end = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(float(event_end)))
                    return f"发生于 {start} 至 {end}"
                return f"发生于 {start}"
            formed = memory.get("created_at")
            if formed:
                value = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(float(formed)))
                return f"形成于 {value}，发生时间未知"
            return "发生时间未知"
        # Memory types have expanded beyond the original experience / knowledge /
        # skill trio.  Never count a recalled memory without returning its content:
        # an empty-looking successful result encourages the model to retry the same
        # search with slightly different wording.
        visible = [m for m in all_memories if str(m.get("content") or "").strip()]
        experiences = [m for m in visible if m.get("type") == "experience"][:5]
        knowledges = [m for m in visible if m.get("type") == "knowledge"][:5]
        skills = [m for m in visible if m.get("type") == "skill"][:5]
        others = [
            m for m in visible
            if m.get("type") not in {"experience", "knowledge", "skill"}
        ][:5]
        displayed = experiences + knowledges + skills + others

        if not displayed:
            logger.info("[MemorySearch] Recalled memories contained no displayable content")
            return f"没有找到与「{query}」相关的记忆。"

        lines = [f"「{query}」相关的记忆（共 {len(displayed)} 条）：\n"]

        if experiences:
            lines.append("### 相关经验")
            for m in experiences:
                lines.append(f"- [{time_label(m)}] {m.get('content', '')[:200]}")
            lines.append("")

        if knowledges:
            lines.append("### 我知道什么")
            for m in knowledges:
                lines.append(f"- [{time_label(m)}] {m.get('content', '')[:300]}")
            lines.append("")

        if skills:
            lines.append("### 我会怎么做")
            for m in skills:
                conf = m.get("confidence")
                if conf is not None:
                    lines.append(f"- [{time_label(m)}] {m.get('content', '')[:200]} (confidence={conf:.2f})")
                else:
                    lines.append(f"- [{time_label(m)}] {m.get('content', '')[:200]}")
            lines.append("")

        if others:
            lines.append("### 其他相关记忆")
            for m in others:
                mem_type = str(m.get("type") or "未分类")
                lines.append(f"- [{mem_type}] [{time_label(m)}] {str(m.get('content') or '')[:300]}")
            lines.append("")

        # 清理内部字段
        for m in all_memories:
            m.pop("_seed_id", None)
            m.pop("_seed_content", None)
            m.pop("_seed_query", None)

        return "\n".join(lines)

    return [memory_search]
