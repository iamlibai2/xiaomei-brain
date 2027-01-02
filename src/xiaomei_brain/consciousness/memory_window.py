"""MemoryWindow: 意识记忆窗口刷新。

由 Consciousness 在 L2 加柴前调用，将 12 种记忆推入 SelfImage.memory。
取法对齐 context_assembler，但二者独立运行。
所有写入通过 SelfImage.contribute_memory_window() 统一入口。

Usage:
    from .memory_window import refresh_memory_window
    refresh_memory_window(si, longterm=..., dag=..., ...)
"""

from __future__ import annotations

import contextvars
import logging
import time

from xiaomei_brain.memory.recall_trace import observe
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from xiaomei_brain.cognition import CognitiveTurn
    from .self_image_proxy import SelfImage

from .attention import select_attention
from ..memory.milestone import extract_milestones

logger = logging.getLogger(__name__)

# Latency experiment: keep attention selection/rendering active, but temporarily
# disconnect attention text from vector encoding and semantic recall. Narrative
# memories still use the current user input and therefore remain in context.
_ENABLE_ATTENTION_VECTOR_RECALL = False

_SEMANTIC_PREP_EXECUTOR = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="memory-window",
)


def _semantic_memory_channels(
    longterm: Any,
    *,
    user_id: str,
    user_input: str,
    attention_query: str,
    focus_query: str = "",
    passive: bool = False,
) -> dict[str, Any]:
    """Batch distinct queries, not their results. Narrative uses only the message."""
    started = time.perf_counter()
    result: dict[str, Any] = {
        "narratives": [],
        "user": [],
        "attention": [],
        "focus": [],
        "elapsed_ms": 0,
    }
    vector_attention_query = (
        attention_query if _ENABLE_ATTENTION_VECTOR_RECALL else ""
    )
    embed_batch = getattr(longterm, "_embed_batch", None)
    supports_preembedded = bool(
        callable(embed_batch)
        and hasattr(longterm, "_vector_recall")
    )
    vectors: dict[str, list[float]] = {}
    if supports_preembedded:
        texts = list(dict.fromkeys(
            text for text in (user_input, focus_query, vector_attention_query) if text
        ))
        try:
            embedded = embed_batch(texts, source="memory.window.recall")
            vectors = dict(zip(texts, embedded))
            result["query_vector"] = vectors.get(user_input)
            result["focus_vector"] = vectors.get(focus_query)
            # Lazy table opening is not designed to race. Open each table once
            # before the independent read queries fan out.
            longterm._get_lance_table()
            longterm._get_narrative_lance_table()
        except Exception:
            logger.warning(
                "[MemoryWindow] 批量向量准备失败，回退到原召回路径",
                exc_info=True,
            )
            vectors = {}
            supports_preembedded = False

    def narrative() -> list[dict]:
        if not user_input or passive:
            return []
        kwargs = {
            "query": user_input,
            "user_id": user_id,
            "top_k": 5,
        }
        if supports_preembedded:
            kwargs["_query_vector"] = vectors.get(user_input)
        return longterm.search_narratives(**kwargs) or []

    def common(query, *, record_access=True) -> list[dict]:
        if not query:
            return []
        kwargs = {
            "user_id": user_id,
            "top_k": 20,
            "mem_type": "common",
        }
        if not record_access:
            kwargs["record_access"] = False
        if supports_preembedded:
            kwargs["_query_vector"] = vectors.get(query)
        return longterm.recall(query, **kwargs) or []

    jobs = {
        "narratives": narrative,
        "user": lambda: common(user_input, record_access=not passive),
    }
    if vector_attention_query and vector_attention_query != "平静，等待中":
        jobs["attention"] = lambda: common(vector_attention_query, record_access=not passive)
    if focus_query and focus_query != user_input:
        jobs["focus"] = lambda: common(focus_query, record_access=False)
    if supports_preembedded:
        # LanceDB reads target separate tables/vectors. SQLite writes remain
        # protected by CoordinatedConnection's per-database transaction gate.
        with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="memory-recall") as pool:
            futures = {
                name: pool.submit(contextvars.copy_context().run, operation)
                for name, operation in jobs.items()
            }
            for name, future in futures.items():
                try:
                    result[name] = future.result()
                except Exception:
                    logger.warning(
                        "[MemoryWindow] %s 语义召回失败",
                        name,
                        exc_info=True,
                    )
    else:
        # Test doubles and third-party memory stores keep their established
        # single-threaded call contract.
        for name, operation in jobs.items():
            try:
                result[name] = operation()
            except Exception:
                logger.warning(
                    "[MemoryWindow] %s 语义召回失败",
                    name,
                    exc_info=True,
                )
    if focus_query and focus_query == user_input:
        result["focus"] = result["user"]
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
    return result


def refresh_memory_window(
    si: "SelfImage",
    *,
    longterm: Any = None,
    short_term: Any = None,
    dag: Any = None,
    conversation_db: Any = None,
    procedure_memory: Any = None,
    session_id: str | None = None,
    user_id: str = "global",
    user_input: str | None = None,
    cognition: "CognitiveTurn | None" = None,
    message_id: int | None = None,
    turn_id: str = "",
    dag_max_tokens: int = 2000,
    exp_stream: Any = None,
    allow_cross_user_dialog: bool = True,
    recent_dialog_session_id: str | None = None,
    recent_dialog_user_id: str | None = None,
) -> None:
    """刷新 SelfImage.memory — 从存储层拉取记忆，统一通过 contribute_memory_window() 推入。

    - user_input: 当前用户消息，有则直接用于 semantic recall（不再反复咀嚼同一句话）
    - 无 user_input 时：fallback 到 attention_query 做内省召回
    - narratives:          search_narratives(mood+attention, top_k=5)
    - dag_summaries:       get_higher_summaries(session_id)
    - important_memories:  get_important(user_id, top_k=10)
    - recalled_memories:   dual-channel recall → merge → dedup (max_per_tag=2)
    - relation_chains:     get_relation_chain(depth=2)
    - procedures:          procedure_memory.match(user_query, top_k=3)
    - recent_dialog:       get_recent(n)
    - internal_narratives: get_narratives(limit=5)
    - project_map:         ProjectMentalModel.get_context()
    - experience:          按当前输入召回适用经验；无输入时保留原有目标路径
    - experience_timeline: exp_stream.get_recent(limit=50) — 统一经验流
    - patterns:            search_by_tags(["pattern"]) — top-5 高置信度模式
    """
    refresh_started = time.perf_counter()

    # ── 本地收集所有记忆，最后统一推入 ──
    narratives: list[dict] = []
    dag_summaries: list[dict] = []
    important_memories: list[dict] = []
    recalled_memories: list[dict] = []
    short_term_memories: list[dict] = []
    recall_clues: list[dict] = []
    relation_chains: list[dict] = []
    procedures: list[dict] = []
    recent_dialog: list[dict] = []
    internal_narratives: list[dict] = []
    project_map: str = ""
    experience: list[dict] = []
    experience_timeline: list[dict] = []
    patterns: list[dict] = []
    semantic: dict[str, Any] = {}

    # 注意力选择：决定此刻意识关注什么
    attention_query, attention_snapshot = select_attention(
        body=si.body,
        mind=si.mind,
        perception=si.perception,
        last_snapshot=getattr(si, "_last_attention_snapshot", None),
    )

    focus_query, focus_refs = ("", ())
    if cognition and cognition.key != (user_id, session_id or ""):
        cognition = None
    passive = getattr(si, "_intent_decision", False) or getattr(si, "_scoped_work", False)
    if (user_input or passive) and cognition and short_term and cognition.query == (user_input or ""):
        focus_query, focus_refs = cognition.recall_cue(user_id, session_id)
    semantic_future: Future[dict[str, Any]] | None = None
    if longterm:
        semantic_future = _SEMANTIC_PREP_EXECUTOR.submit(
            contextvars.copy_context().run,
            _semantic_memory_channels,
            longterm,
            user_id=user_id,
            user_input=user_input or "",
            attention_query=attention_query,
            focus_query=focus_query,
            passive=passive,
        )

    # ── 2. DAG 摘要 ────────────────────────────────────
    if dag and session_id:
        try:
            summaries = dag.get_higher_summaries(
                session_id=session_id,
                user_id=user_id,
                max_tokens=dag_max_tokens,
            )
            if summaries:
                dag_summaries = [
                    {"id": s.id, "depth": s.depth, "content": s.content,
                     "time_start": s.time_start, "time_end": s.time_end,
                     "created_at": s.created_at}
                    if hasattr(s, "id") else s
                    for s in summaries
                ]
        except Exception as e:
            logger.warning("[MemoryWindow] DAG摘要获取失败: %s", e)
    elif dag:
        logger.debug("[MemoryWindow] 未提供 session_id，跳过 DAG 会话摘要")

    # ── 3. 重要记忆 ────────────────────────────────────
    if longterm:
        try:
            important_memories = longterm.get_important(
                user_id=user_id,
                top_k=10,
            ) or []
        except Exception as e:
            logger.warning("[MemoryWindow] 重要记忆获取失败: %s", e)

    # ── 4. 召回记忆（双通道：user_input + attention_query，各自召回再合并）───
    if longterm:
        try:
            semantic = semantic_future.result() if semantic_future else {}
            narratives = list(semantic.get("narratives") or [])
            seen: set[str] = set()
            merged: list[dict] = []

            # 通道1：user_input 语义召回（匹配当前对话内容）
            if user_input:
                similar_user = list(semantic.get("user") or [])
                similar_user = [m for m in similar_user if m.get("effective_strength", 0) >= 0.0]
                similar_user.sort(key=lambda m: m.get("score", 0), reverse=True)
                observe(similar_user, "semantic")
                observe(similar_user[8:], reason="rank")
                for m in similar_user[:8]:
                    mid = m.get("id", "")
                    if mid and mid in seen:
                        continue
                    if mid:
                        seen.add(mid)
                    merged.append(m)

            # 通道2：attention_query 召回（匹配情绪/注意力状态）
            if attention_query and attention_query != "平静，等待中":
                similar_attn = list(semantic.get("attention") or [])
                similar_attn = [m for m in similar_attn if m.get("effective_strength", 0) >= 0.0]
                similar_attn.sort(key=lambda m: m.get("score", 0), reverse=True)
                observe(similar_attn, "attention")
                observe(similar_attn[8:], reason="rank")
                for m in similar_attn[:8]:
                    mid = m.get("id", "")
                    if mid and mid in seen:
                        continue
                    if mid:
                        seen.add(mid)
                    merged.append(m)

            # 与重要记忆合并去重
            observe(important_memories, "important")
            for m in important_memories:
                mid = m.get("id", "")
                if mid and mid in seen:
                    continue
                if mid:
                    seen.add(mid)
                merged.append(m)

            # 按综合分数排序
            for m in merged:
                eff_str = m.get("effective_strength", 0)
                score = m.get("score", 0)
                m["_combined"] = eff_str * 0.6 + score * 0.4
            merged.sort(key=lambda m: m["_combined"], reverse=True)

            # 去重（每标签最多 2 条）
            recalled_memories = _deduplicate_memories(merged, max_per_tag=2)
            for m in recalled_memories:
                m.pop("_combined", None)

            # 存储召回摘要供 InternalDisplay 展示
            recall_tags = list(dict.fromkeys(
                t for m in recalled_memories
                for t in (m.get("tags") or [])
            ))[:5]
            si._last_recall_summary = {
                "count": len(recalled_memories),
                "tags": recall_tags,
            }
        except Exception as e:
            logger.warning("[MemoryWindow] 召回记忆获取失败: %s", e)

    # 短期记忆复用本轮输入向量；没有向量时仍可独立按文本召回。
    foreground = []
    seeds = []
    if short_term:
        try:
            vector = semantic.get("query_vector")
            short_term_memories = short_term.recall(
                user_input or attention_query,
                person_id=user_id,
                session_id=session_id or "",
                agent_scope_id="global",
                # Seeds locate subjects. The text budget applies after subject expansion.
                limit=20,
                **({"query_vector": vector} if vector is not None else {}),
            ) or []
        except Exception as e:
            logger.warning("[MemoryWindow] 短期记忆召回失败: %s", e)

        observe(short_term_memories, "short", short=True)
        if focus_query or focus_refs:
            if focus_query == user_input:
                seeds = short_term_memories
            elif focus_query:
                try:
                    seeds = short_term.recall(
                        focus_query, person_id=user_id, session_id=session_id, limit=20,
                        query_vector=semantic.get("focus_vector"),
                    ) or []
                except Exception:
                    logger.warning("[MemoryWindow] 关注方向短期查询失败，保留编号回查", exc_info=True)
            try:
                foreground = short_term.recall_focus(
                    focus_refs, seeds, semantic.get("focus", []), person_id=user_id, query=focus_query,
                    session_id=session_id or "", turn_id=turn_id, before_id=message_id,
                )
                observe(foreground, "focus")
            except Exception:
                logger.warning("[MemoryWindow] 关注方向回查失败，保留当前问题召回", exc_info=True)
        if callable(getattr(type(short_term), "complete_window", None)):
            try:
                short_term_memories, recalled_memories = short_term.complete_window(
                    short_term_memories, recalled_memories, user_input or attention_query,
                    person_id=user_id, query_vector=semantic.get("query_vector"),
                    session_id=session_id or "", turn_id=turn_id, before_id=message_id,
                    clues=recall_clues if user_input else None,
                    chat=bool(user_input and (passive or (cognition and session_id))),
                    attention=cognition,
                )
                if (any("window_rank" in m for m in short_term_memories + recalled_memories)
                        or any(m.get("directory_only") for m in recall_clues)):
                    # Important seeds were already considered by the object view.
                    # Do not reintroduce excluded branches via the legacy list.
                    included = {m["id"] for m in recalled_memories}
                    important_memories = [m for m in important_memories if m["id"] in included]
            except Exception:
                logger.warning("[MemoryWindow] 认知关联回查失败", exc_info=True)

    # ── 5. 关系记忆链 ────────────────────────────────────
    if longterm and recalled_memories and not passive:
        try:
            chain_map: dict[int, dict] = {}
            for seed in recalled_memories[:5]:
                seed_id = seed.get("id")
                if seed_id is None:
                    continue
                if seed_id in chain_map:
                    continue
                chain = longterm.get_relation_chain(seed_id, depth=2, user_id=user_id)
                if not chain:
                    continue
                for item in chain:
                    mid = item["memory_id"]
                    if mid not in chain_map:
                        chain_map[mid] = item
            # 按 hop 优先级排序，限制上限防止记忆膨胀
            relation_chains = sorted(chain_map.values(), key=lambda x: x.get("hop", 99))[:30]
        except Exception as e:
            logger.warning("[MemoryWindow] 关系记忆获取失败: %s", e)

    # ── 6. 过程记忆 ────────────────────────────────────
    # procedure 用 user_input 语义匹配（向量 + keyword boost），激活最匹配的一个
    proc_query = user_input if user_input else attention_query
    if procedure_memory and proc_query:
        try:
            embed_fn = (
                lambda text: longterm._embed(text, source="procedure.match")
            ) if longterm else None
            procedures = procedure_memory.match(proc_query, top_k=1, embed_fn=embed_fn, threshold=0.5) or []
        except Exception as e:
            logger.warning("[MemoryWindow] 过程记忆获取失败: %s", e)

    # ── 7. 最近对话 ────────────────────────────────────
    if conversation_db:
        try:
            if recent_dialog_user_id is not None:
                recent_session_filter = recent_dialog_session_id
                recent_user_filter = recent_dialog_user_id
            elif recent_dialog_session_id is not None:
                recent_session_filter = recent_dialog_session_id
                recent_user_filter = None
            else:
                recent_session_filter = session_id if session_id else None
                recent_user_filter = None if session_id else user_id
            recent = conversation_db.get_recent(
                20,
                session_id=recent_session_filter,
                user_id=recent_user_filter,
            )
            recent_dialog = [
                {"role": r.get("role", ""), "content": r.get("content", ""),
                 "user_id": r.get("user_id", ""),
                 "created_at": r.get("created_at", 0)}
                for r in recent
            ]
        except Exception as e:
            logger.warning("[MemoryWindow] 最近对话获取失败: %s", e)

    # ── 7b. 其他用户的最近对话 ─────────────────────────
    cross_user_dialog: list[dict] = []
    if conversation_db and allow_cross_user_dialog:
        try:
            conn = conversation_db._get_conn()
            all_others = conn.execute(
                """SELECT * FROM messages
                   WHERE user_id IS NOT NULL AND user_id != ? AND user_id NOT IN ('global', 'system')
                   ORDER BY created_at DESC LIMIT 60""",
                (user_id,),
            ).fetchall()
            # 按 user_id 分组，每组取最近 3 条
            by_user: dict[str, list[dict]] = {}
            for r in all_others:
                uid = r["user_id"]
                if uid not in by_user:
                    by_user[uid] = []
                if len(by_user[uid]) < 3:
                    by_user[uid].append(dict(r))
            cross_user_dialog = [
                {"user_id": uid, "messages": msgs}
                for uid, msgs in by_user.items()
            ]
        except Exception as e:
            logger.warning("[MemoryWindow] 跨用户对话获取失败: %s", e)

    # ── 8. 内部叙事（L2 历史独白）────────────────────────
    if longterm and not passive:
        try:
            internal_narratives = longterm.get_narratives(limit=5, user_id=user_id) or []
        except Exception as e:
            logger.warning("[MemoryWindow] 内部叙事获取失败: %s", e)

    # ── 9. 项目心智模型 ──────────────────────────────
    pmm = getattr(si, "_project_mental_model", None)
    if pmm and not passive:
        try:
            project_map = pmm.get_context() or ""
        except Exception as e:
            logger.warning("[MemoryWindow] 项目地图获取失败: %s", e)

    # ── 10. 经验记忆 ──────────────────────────────────
    exp_mem = getattr(si, "_experience_memory", None)
    if exp_mem and not getattr(si, "_compact_scene", False):
        try:
            if user_input and user_input.strip():
                experience = exp_mem.recall(
                    user_input, top_k=5, user_id=user_id,
                    query_vector=semantic.get("query_vector"), min_similarity=0.5,
                ) or []
            else:
                purpose = getattr(si.mind, "_purpose", None)
                current_goal = purpose.get_current() if purpose else None
                if current_goal and current_goal.description:
                    experience = exp_mem.recall(current_goal.description, top_k=5, user_id=user_id) or []
        except Exception as e:
            logger.warning("[MemoryWindow] 经验记忆获取失败: %s", e)

    # ── 11. 经验流（统一时间线）────────────────────────
    if exp_stream:
        try:
            experience_timeline = exp_stream.get_recent(
                limit=50, user_id=user_id,
                exclude_types=["tool_exec", "user_msg", "assistant_msg"],
            )
        except Exception as e:
            logger.warning("[MemoryWindow] 经验流获取失败: %s", e)

    # ── 11b. 今日关键节点（从经验流提取，需要 tool_exec/user_msg）──
    milestones: list[dict] = []
    if exp_stream:
        try:
            raw_events = exp_stream.get_recent(limit=100, user_id=user_id)
            milestones = extract_milestones(raw_events)
        except Exception as e:
            logger.warning("[MemoryWindow] 今日关键节点提取失败: %s", e)

    # ── 12. 模式记忆（top-5 高置信度）────────────────────
    if longterm and not passive:
        try:
            raw_patterns = longterm.search_by_tags(["pattern"], user_id=user_id)
            raw_patterns.sort(key=lambda p: p.get("confidence", 0) or 0, reverse=True)
            patterns = raw_patterns[:5]
        except Exception as e:
            logger.warning("[MemoryWindow] 模式记忆获取失败: %s", e)

    # ── 13. 今日小结 ────────────────────────────────────
    today_stats = None
    now = time.time()
    last_stats = getattr(getattr(si.history, 'today_stats', None), 'get', lambda _: 0)
    last_updated = last_stats("updated_at") if isinstance(si.history.today_stats, dict) else 0
    if not passive and now - last_updated > 300:  # 5分钟内不重复统计
        try:
            today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            msg_count = 0
            mem_count = 0
            if conversation_db:
                conn = conversation_db._get_conn()
                row = conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE created_at >= ? AND role IN ('user', 'assistant')",
                    (today_start,),
                ).fetchone()
                msg_count = row[0] if row else 0
            if longterm:
                conn = longterm._get_conn()
                row = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE created_at >= ?",
                    (today_start,),
                ).fetchone()
                mem_count = row[0] if row else 0
            today_stats = {
                "hour": datetime.now().hour,
                "messages": msg_count,
                "memories": mem_count,
                "updated_at": now,
            }
        except Exception as e:
            logger.warning("[MemoryWindow] 今日小结统计失败: %s", e)

    observe(short_term_memories, "window", short=True)
    observe(recalled_memories, "window")
    observe(recall_clues, "clue")
    observe(experience, "experience")
    if (user_input or passive) and cognition and short_term:
        try:
            thread_refs = cognition.thread_refs
            primary = short_term_memories + recalled_memories + [
                m for m in recall_clues if m.get("memory_uid") and not m.get("directory_only")
                and m.get("belief_level") != "synthesis"]
            candidates = cognition.focus_for_display(foreground, primary)
            if len(candidates) != len(foreground):
                kept = {m["memory_uid"] for m in candidates}
                observe([m for m in foreground if m["memory_uid"] not in kept], reason="other_focus")
            current = cognition.previous.current
            if current:
                for m in candidates:
                    m["thread_id"] = current.id
            if thread_refs and (not candidates or not current or current.id not in thread_refs):
                reopened = short_term.recall_threads(thread_refs, person_id=user_id, query=user_input)
                candidates = candidates + reopened
            if candidates:
                primary.extend(important_memories)
                for group, layer in ((short_term_memories, "short_term"),
                                     (recalled_memories + important_memories, "long_term")):
                    for m in group:
                        m["memory_layer"] = layer
                extra = short_term.rank_chat_memories(
                    primary, candidates, query=user_input or "", focus=focus_query, channels=semantic, seeds=seeds)
                observe(extra, "thread")
                opened = {m["memory_uid"] for m in extra}
                recall_clues = [m for m in recall_clues
                                if not m.get("directory_only") or m.get("memory_uid") not in opened]
                recall_clues.extend(extra)
        except Exception:
            logger.warning("[MemoryWindow] 思路关联回查失败", exc_info=True)
    # ── 统一推入 SelfImage ──────────────────────────────
    si.contribute_memory_window(
        memories={
            "narratives": narratives,
            "dag_summaries": dag_summaries,
            "important_memories": important_memories,
            "recalled_memories": recalled_memories,
            "short_term_memories": short_term_memories,
            "recall_clues": recall_clues,
            "relation_chains": relation_chains,
            "procedures": procedures,
            "recent_dialog": recent_dialog,
            "cross_user_dialog": cross_user_dialog,
            "internal_narratives": internal_narratives,
            "experience_timeline": experience_timeline,
            "patterns": patterns,
            "milestones": milestones,
        },
        project_map=project_map,
        experience=experience,
        attention_snapshot=attention_snapshot,
        today_stats=today_stats,
    )

    _total = (
        len(narratives) + len(dag_summaries) + len(short_term_memories)
        + len(important_memories)
        + len(recalled_memories) + len(relation_chains) + len(procedures)
        + len(recent_dialog) + len(internal_narratives) + len(patterns)
    )
    logger.info(
        "[MemoryWindow] 刷新完成: narr=%d dag=%d short=%d important=%d recalled=%d "
        "chains=%d proc=%d dialog=%d cross_user=%d internal=%d project_map=%d exp=%d timeline=%d patterns=%d milestones=%d total=%d",
        len(narratives), len(dag_summaries), len(short_term_memories),
        len(important_memories),
        len(recalled_memories), len(relation_chains), len(procedures),
        len(recent_dialog), len(cross_user_dialog), len(internal_narratives),
        len(project_map), len(experience),
        len(experience_timeline), len(patterns), len(milestones), _total,
    )
    logger.info(
        "[MemoryWindow/Timing] semantic=%dms total=%dms",
        int(semantic.get("elapsed_ms") or 0),
        round((time.perf_counter() - refresh_started) * 1000),
    )


def _deduplicate_memories(memories: list[dict], max_per_tag: int = 2) -> list[dict]:
    """去重：每个标签最多保留 max_per_tag 条。"""
    if len(memories) <= 1:
        return memories
    tag_counts: dict[str, int] = {}
    kept: list[dict] = []
    for m in memories:
        tags = m.get("tags") or []
        primary_tag = tags[0] if tags else "__none__"
        count = tag_counts.get(primary_tag, 0)
        if count < max_per_tag:
            kept.append(m)
            tag_counts[primary_tag] = count + 1
        else:
            observe([m], reason="tagLimit")
    return kept
