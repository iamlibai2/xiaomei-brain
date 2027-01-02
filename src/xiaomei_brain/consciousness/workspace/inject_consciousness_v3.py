"""v3 意识注入 — 渲染 being（身份）、essence（底色）、body（身体/情绪）和叙事记忆。

与 v1/v2 的区别：
- 不评分，不排序，不按模式筛选
- 始终渲染 being + essence + body + narratives
- 签名兼容 v1/v2
- 完全自包含，不依赖其他版本

Usage:
    from xiaomei_brain.consciousness.workspace.inject_consciousness_v3 import inject_consciousness
    text = inject_consciousness(si)
"""

from __future__ import annotations

import logging
from typing import Any, TYPE_CHECKING

from ..self_modules import SelfPerception
from .render_consciousness_v3 import (
    _render_header, _render_being, _render_body, _render_observed,
    _render_memory_view, _render_relation_chains,
    _render_dag_summaries,
    _render_cornerstone, _render_essence, _render_narratives, _render_internal_narratives,
    _render_experience, _render_experience_timeline, _render_learn_queue, _render_desk,
    _render_procedures, _render_recent_dialog, _render_cross_user_dialog,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..self_image_proxy import SelfImage


def inject_consciousness(si, mode: str = "daily", user_input: str = "",
                        profile: Any = None, *, memory_rows: list[dict] | None = None) -> str:
    """v3: 渲染 being（身份）+ essence（底色）+ body（身体/情绪）+ narratives（叙事记忆）。

    mode 控制渲染范围：flow / daily / task / reflect / legacy。
    """
    if not isinstance(si.perception, SelfPerception):
        logger.warning(
            "[inject_consciousness_v3] perception 类型异常: expected SelfPerception, got %s",
            type(si.perception),
        )

    if mode == "intent_scene":
        return _join_sections(si, ("memory_view", _render_memory_view), memory_rows=memory_rows)
    if mode == "intent":
        # Recent messages, pending intentions and results have their own scoped
        # sources. Do not echo the global Desk or the experience stream here.
        return _join_sections(
            si,
            ("header", _render_header),
            ("being", _render_being),
            ("cornerstone", _render_cornerstone),
            ("essence", _render_essence),
            ("body", _render_body),
            ("memory_view", _render_memory_view),
            ("experience", _render_experience),
            memory_rows=memory_rows,
        )

    _assemble_map = {
        "flow":     _assemble_flow,
        "daily":    _assemble_daily,
        "task":     _assemble_task,
        "reflect":  _assemble_reflect,
        "dream":    _assemble_dream,
        "learn":    _assemble_learn,
        "proactive": _assemble_proactive,
        "internal": _assemble_internal,
    }
    assemble = _assemble_task if mode == "work" else _assemble_map.get(mode, _assemble_daily)
    return assemble(si, memory_rows=memory_rows)


# ── Mode 组装方法 ──────────────────────────────────────

def _join_sections(si, *sections, memory_rows=None) -> str:
    """Render enabled prompt sections without stopping their producers."""
    context_config = getattr(si, "_context_config", None)
    policy = getattr(context_config, "prompt_sections", {})
    policy = policy if isinstance(policy, dict) else {}
    rendered: list[str] = []
    for name, render in sections:
        if render is _render_memory_view:
            rendered.extend(render(si, short=policy.get("short_term_memories", True) is not False,
                                   long=policy.get("long_term_memories", True) is not False,
                                   shown=memory_rows, cognition=getattr(si, "_cognitive_turn", None)))
            continue
        if getattr(si, "_scoped_work", False) and name in {"desk", "learn_queue", "observed"}:
            continue
        if policy.get(name, True) is False:
            continue
        if name == "experience":
            rendered.extend(render(si, shown=memory_rows))
        else:
            rendered.extend(render(si))
    return "\n".join(rendered)


def _assemble_flow(si, *, memory_rows=None) -> str:
    """flow: 最小化 — 身份、身体、底色、历史摘要"""
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
        ("body", _render_body),
        ("observed", _render_observed),
        ("dag_summaries", _render_dag_summaries),
    )


def _assemble_daily(si, *, memory_rows=None) -> str:
    """daily: 完整日常 — 身份、身体、记忆、叙事、桌面"""
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
        ("body", _render_body),
        ("observed", _render_observed),
        ("procedures", _render_procedures),
        ("experience", _render_experience),
        ("memory_view", _render_memory_view),
        ("relation_chains", _render_relation_chains),
        ("dag_summaries", _render_dag_summaries),
        ("narratives", _render_narratives),
        ("internal_narratives", _render_internal_narratives),
        ("cross_user_dialog", _render_cross_user_dialog),
        ("experience_timeline", _render_experience_timeline),
        ("learn_queue", _render_learn_queue),
        ("desk", _render_desk),
        memory_rows=memory_rows,
    )


def _assemble_task(si, *, memory_rows=None) -> str:
    """task: 任务导向 — 身份、身体、记忆、经验、学习队列、桌面（不含叙事和关系链）"""
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
        ("body", _render_body),
        ("observed", _render_observed),
        ("experience", _render_experience),
        ("memory_view", _render_memory_view),
        ("dag_summaries", _render_dag_summaries),
        ("learn_queue", _render_learn_queue),
        ("desk", _render_desk),
        memory_rows=memory_rows,
    )


def _assemble_reflect(si, *, memory_rows=None) -> str:
    """reflect: 反思 — 同 daily，完整上下文"""
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
        ("body", _render_body),
        ("observed", _render_observed),
        ("memory_view", _render_memory_view),
        ("relation_chains", _render_relation_chains),
        ("dag_summaries", _render_dag_summaries),
        ("narratives", _render_narratives),
        ("internal_narratives", _render_internal_narratives),
        ("experience_timeline", _render_experience_timeline),
        ("learn_queue", _render_learn_queue),
        ("desk", _render_desk),
        memory_rows=memory_rows,
    )


def _assemble_dream(si, *, memory_rows=None) -> str:
    """dream: 梦境 — header + being + cornerstone + essence"""
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
    )


def _assemble_learn(si, *, memory_rows=None) -> str:
    """learn: 学习 — header + being + cornerstone + essence"""
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
    )


def _assemble_proactive(si, *, memory_rows=None) -> str:
    """proactive: 主动消息 — daily 完整上下文 + 最近对话。

    供 GREET/CARE/EXPRESS/TALK 等主动消息生成使用。
    与 daily 的区别：额外渲染最近对话（recent_dialog），
    让 LLM 知道最近聊了什么，避免"失忆"。
    """
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
        ("body", _render_body),
        ("observed", _render_observed),
        ("procedures", _render_procedures),
        ("memory_view", _render_memory_view),
        ("relation_chains", _render_relation_chains),
        ("dag_summaries", _render_dag_summaries),
        ("narratives", _render_narratives),
        ("internal_narratives", _render_internal_narratives),
        ("recent_dialog", _render_recent_dialog),
        ("cross_user_dialog", _render_cross_user_dialog),
        ("experience_timeline", _render_experience_timeline),
        ("learn_queue", _render_learn_queue),
        ("desk", _render_desk),
        memory_rows=memory_rows,
    )


def _assemble_internal(si, *, memory_rows=None) -> str:
    """internal: 内部决策上下文。

    调用者显式传入 Person + Session 时，recent_dialog 只属于该会话；
    没有会话边界时不猜测人物，也不混入其他人物的原始对话。
    """
    return _join_sections(
        si,
        ("header", _render_header),
        ("being", _render_being),
        ("cornerstone", _render_cornerstone),
        ("essence", _render_essence),
        ("body", _render_body),
        ("observed", _render_observed),
        ("procedures", _render_procedures),
        ("memory_view", _render_memory_view),
        ("relation_chains", _render_relation_chains),
        ("dag_summaries", _render_dag_summaries),
        ("narratives", _render_narratives),
        ("internal_narratives", _render_internal_narratives),
        ("recent_dialog", _render_recent_dialog),
        ("cross_user_dialog", _render_cross_user_dialog),
        ("experience_timeline", _render_experience_timeline),
        ("learn_queue", _render_learn_queue),
        ("desk", _render_desk),
        memory_rows=memory_rows,
    )
