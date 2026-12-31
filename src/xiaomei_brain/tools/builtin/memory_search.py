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

import logging
from typing import Any

from ...memory.evidence import memory_ref
from ...memory.recall import clue_lines, ordered_memories
from ...memory.scope import conversation_owner
from ...memory.subjects import label
from ..base import Tool, tool
from ..execution_context import current_tool_execution
from .history_search import create_history_read_tool, create_history_search_tool
from .memory_evidence import create_memory_evidence_tool

logger = logging.getLogger(__name__)


def _search_window(longterm, short, query, user_id, top_k, subject_ref, **discovery):
    """Use the same scoped projection as chat, even without a long-term hit."""
    if subject_ref:
        # No vector fallback: an invalid or foreign object must not open a
        # similarly named branch. resolve() checks the runtime owner in SQLite.
        return short.complete_window([], [], query, person_id=user_id, subject_ref=subject_ref,
                                     include_calculated=True, **discovery)
    vector = None
    if short and callable(getattr(type(longterm), "_vector_recall", None)):
        try:
            vector = longterm._embed_batch([query], source="memory.search")[0]
        except Exception:
            logger.debug("Search embedding unavailable", exc_info=True)
    seeds = longterm.recall(query, user_id=user_id, top_k=top_k, include_calculated=True,
                            **({"_query_vector": vector} if vector is not None else {})) if longterm else []
    if not short:
        return [], seeds
    recent = short.recall(query, person_id=user_id, query_vector=vector, limit=top_k,
                          include_calculated=True)
    recent = [m for m in recent if m.get("semantic_match", 0) > 0 or m.get("text_match", 0) > 0]
    return short.complete_window(recent, seeds, query, person_id=user_id, query_vector=vector,
                                 include_calculated=True, **discovery)


def create_memory_search_tools(agent: Any = None) -> list[Tool]:
    """Create semantic recall, directed evidence and original history lookup tools.

    Args:
        agent: AgentInstance reference for lazy dependency resolution.
    """

    def _longterm():
        return getattr(agent, "longterm_memory", None) if agent else None

    @tool(
        name="memory_search",
        description=(
            "通用的'想一想'工具。当你对一件事不确定、记不清、或者需要回忆相关经验时使用。"
            "根据线索找候选记忆，可能包含相似但属于其他对象的经历。"
            "跨短期和长期查询。要了解未展开的关联，保留问题 query，用提示的 subject_ref（如 s:3）"
            "查询该对象和它的直接关联；可沿新线索继续，不必重复查询同一对象。"
            "更多结果按提示传 offset。用 memory_evidence 查关联证据；没有记忆编号时可用 history_search 回查对话。"
        ),
    )
    def memory_search(query: str, top_k: int = 5, subject_ref: str = "", offset: int = 0) -> str:
        """Search memories with spreading activation.

        Args:
            query: 你想回忆的事或场景描述，越具体越好
            top_k: 种子记忆条数，默认 5
            subject_ref: 可选，仅查该对象及直接关联，格式 s:编号
            offset: 按对象翻页时传上次结果给出的下一页起点
        """
        longterm = _longterm()
        short = getattr(agent, "short_term_memory", None)
        if not longterm and not short:
            return "记忆系统未初始化。"
        if subject_ref and not short:
            return "对象查询未初始化。"

        execution = current_tool_execution()
        if execution is not None:
            user_id = execution.person_id
            if user_id and execution.session_id:
                user_id = conversation_owner(
                    (longterm or short)._get_conn(), user_id, execution.session_id,
                )
        else:
            user_id = getattr(agent, "memory_scope_id", "") or getattr(agent, "user_id", "")
        if not user_id:
            return "无法确定本次查询的记忆归属。"

        top_k = max(1, min(20, int(top_k)))
        logger.info("[MemorySearch] query='%s' user_id=%s top_k=%d", query, user_id, top_k)

        # ── 1. 语义召回种子记忆 ──────────────────────────
        clues = []
        discovery = dict(session_id=execution.session_id, turn_id=execution.turn_id,
                         clues=clues) if execution and execution.session_id else {}
        recent, seeds = _search_window(longterm, short, query, user_id, top_k, subject_ref, **discovery)
        if not seeds and not recent and not clues:
            logger.info("[MemorySearch] No seed memories found")
            return f"没有找到与「{query}」相关的记忆。"

        rows = ordered_memories(recent, seeds, include_calculated=True)
        if not subject_ref and longterm:
            # Only long-term IDs belong in the legacy relation graph.
            seen = {m["id"] for m in seeds}
            for seed in seeds[:5]:
                try:
                    chain = longterm.get_relation_chain(seed["id"], depth=2, user_id=user_id)
                except Exception:
                    logger.warning("[MemorySearch] relation expansion failed", exc_info=True)
                    continue
                for rel in chain or ():
                    mid = rel.get("memory_id")
                    if mid and mid not in seen:
                        seen.add(mid)
                        rows.append(dict(rel, id=mid, memory_layer="long_term"))
        rows = [m for m in rows if str(m.get("content") or "").strip()]
        if not rows and not clues:
            return f"没有找到与「{query}」相关的记忆。"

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
        offset = max(0, int(offset))
        page = rows[offset:offset + 20]
        lines = [f"「{query}」检索到的候选记忆（共 {len(rows)} 条）："]
        if any(m.get("window_notice") == "ambiguous" for m in rows):
            lines.append("同名对象，不能合并，先核实所指对象。")
        if any(m.get("window_notice") == "partial" for m in rows):
            lines.append("仅展示部分关联对象或事项。可按具体对象的 subject_ref 继续查询。")
        for m in page:
            ref = memory_ref(m["id"], short=m["memory_layer"] == "short_term")
            kind = m.get("type") or m.get("kind") or "未分类"
            if m.get("basis") == "calculated":
                kind = "历史计算，非当前事实，需按有效依据重算"
            elif m.get("nature") == "belief":
                kind = "尚待核实" if (m.get("disputed") or m.get("state") == "pending"
                                     or m.get("basis") == "inferred") else "当前认知"
            elif m.get("nature") == "event":
                kind = "经历，非现状" if m.get("subjects") else "经历，非现状 · 未关联对象"
            topic = " · ".join(filter(None, [label(m), m.get("aspect")]))
            lines.append(f"- [{ref}] [{kind}] [{time_label(m)}] {topic} {m['content']}")
            for old in m.get("previous", ()):
                old_ref = memory_ref(old["id"], short=old["layer"] == "m0")
                if old.get("basis") == "calculated":
                    lines.append(f"  [{old_ref}] 历史计算（已失效 → {ref}）[{time_label(old)}]：{old['content']}")
                else:
                    lines.append(f"  [{old_ref}] 历史认知（已失效 → {ref}）：{old['content']}")
        if offset + len(page) < len(rows):
            lines.append(f"仅展示部分结果。保持查询条件，下一页传 offset={offset + len(page)}。")
        if not offset and clues:
            lines.extend(clue_lines(clues, budget=1200))
        return "\n".join(lines)

    return [memory_search, create_memory_evidence_tool(agent), create_history_search_tool(agent),
            create_history_read_tool(agent)]
