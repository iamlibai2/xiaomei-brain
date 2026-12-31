"""DreamEngine: coordinate review, free dreaming and grounded synthesis."""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from ...llm.usage import usage_context
from ...memory.review import MemoryReviewProtocolError
from .diagnostics import failure, measure, steps, trace_dream
from .dream0 import Dream0, Dream0Report, DreamStageResult
from .dream1 import Dream1, Dream1Report
from .dream2 import Dream2, Dream2Report

logger = logging.getLogger(__name__)


@dataclass
class DreamReport:
    """One complete sleep-cycle report.

    The legacy aggregate fields remain available to existing UI and activity
    projections.  ``stages`` is the authoritative account of what actually
    completed, skipped, or failed.
    """

    summary: str = ""
    full_report: str = ""
    memories_consolidated: int = 0
    memories_created: int = 0
    memories_reused: int = 0
    memories_retained: int = 0
    memories_expired: int = 0
    memories_reinforced: int = 0
    memories_faded: int = 0
    # Compatibility alias: this used to be labelled "extracted" even though
    # it has represented short-term -> long-term consolidation since memories0.
    memories_extracted: int = 0
    relations_reinforced: int = 0
    relations_created: int = 0
    relations_decayed: int = 0
    relations_dormant: int = 0
    procedures_archived: int = 0
    procedures_decayed: int = 0
    narratives_archived: int = 0
    narratives_consolidated: int = 0
    patterns_extracted: int = 0
    emotion_changes: dict[str, float] = field(default_factory=dict)
    followup_signal: dict[str, Any] = field(default_factory=dict)
    stages: list[DreamStageResult] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    errors: int = 0
    calls: int = 0
    tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def outcome(self) -> str:
        reviews = [s.metrics for s in self.stages if s.name in {"evidence_review", "explore", "reflection"}
                   and s.status == "completed"]
        revised = sum(m.get("revised", 0) for m in reviews)
        added = sum(m.get("written", 0) for m in reviews) - revised
        counts = {s.name: s.metrics.get("written", 0) for s in self.stages}
        status = "部分完成" if self.errors else "完成"
        return (f"梦境{status} · 补记 {added} · 修正 {revised} · 晋升 {self.memories_consolidated}"
                f" · 经验 {counts.get('experience', 0)} · 模式 {self.patterns_extracted}"
                f" · 暂存综合认知 {counts.get('dream2', 0)}")


class DreamEngine:
    """Run one uninterruptible dream cycle, then return to sleeping."""

    def __init__(
        self,
        consciousness: Any,
        drive: Any | None,
        ltm: Any | None,
        extractor: Any | None,
        llm: Any | None,
        storage: Any | None = None,
        procedure_memory: Any | None = None,
        exp_stream: Any | None = None,
    ) -> None:
        self.cs = consciousness
        self.drive = drive
        self.ltm = ltm
        self.extractor = extractor
        self.llm = llm
        self.storage = storage
        self.display = None
        self.procedure_memory = procedure_memory
        self.exp_stream = exp_stream
        self.dream0 = Dream0(
            consciousness=consciousness,
            llm=llm,
            ltm=ltm,
            extractor=extractor,
            procedure_memory=procedure_memory,
        )
        self.dream1 = Dream1(
            consciousness=consciousness,
            llm=llm,
            drive=drive,
            ltm=ltm,
            extractor=extractor,
            exp_stream=exp_stream,
        )
        self.dream2 = Dream2(
            llm, registry=getattr(getattr(consciousness, "agent", None), "_registry", None),
        )

    def run(self) -> DreamReport:
        with trace_dream(self.display) as trace:
            report = self._run()
        report.calls, report.tokens = trace.calls, trace.tokens
        if self.storage is not None:
            self.storage.save(report)
        self._record_experience(report)
        log = logger.warning if report.errors else logger.info
        log("[DreamEngine] %s · 失败 %d · %.1fs%s", report.outcome(), report.errors,
            report.elapsed_seconds,
            f" · {report.calls} 次 LLM 调用 · {report.tokens:,} Tokens" if report.calls else "")
        return report

    def _run(self) -> DreamReport:
        cutoff = time.time()
        start = time.monotonic()
        logger.info("[Dream0] 原话核对与记忆整理")
        with measure("dream0"), usage_context(category="dream0"):
            first = self.dream0.run(cutoff=cutoff)
            steps(first.stages)
        self._log_phase("Dream0", first, start)

        before = time.monotonic()
        logger.info("[Dream1] 回溯与反思")
        with measure("dream1"), usage_context(category="dream1"):
            second = self.dream1.run(first)
            steps(second.stages)
        self._log_phase("Dream1", second, before)

        report = self._combine(first, second)
        formation = getattr(self.extractor, "formation_service", None)
        db = getattr(formation, "conversation_db", None)
        if db is not None and self.llm is not None:
            with measure("dream2"):
                report.stages.append(self._run_dream2(db, cutoff))
                steps(report.stages[-1:])
        report.elapsed_seconds = time.monotonic() - start
        report.errors = sum(stage.status == "failed" for stage in report.stages)
        return report

    @staticmethod
    def _log_phase(name, phase, start):
        for stage in phase.stages:
            if stage.status == "failed":
                logger.warning("[%s] %s失败", name, stage.title)
            elif stage.name in {"evidence_review", "explore", "reflection", "experience", "memory", "patterns"}:
                logger.info("[%s] %s：%s", name, stage.title, stage.summary)
        logger.info("[%s] %s · %.1fs", name, "部分完成" if phase.errors else "完成", time.monotonic() - start)

    def _run_dream2(self, db, cutoff):
        started = time.monotonic()
        logger.info("[Dream2] 选择对象，回查原始依据")
        progress = Dream2Report()
        title = "自主回忆与综合认知"
        try:
            metrics = self.dream2.review(db, cutoff, long_term=self.ltm, report=progress)
            if metrics is None:
                logger.info("[Dream2] 跳过：没有待回顾的新材料")
                return DreamStageResult("dream2", title, "skipped", "没有待回顾的新材料")
            summary = (f"核对 {metrics['sources']} 份依据，暂存 {metrics['written']} 条综合认知，"
                       f"未采纳 {metrics['rejected']} 条，待回查问题 {metrics['revisits']} 条")
            stage = DreamStageResult("dream2", title, summary=summary, metrics=metrics)
        except Exception as exc:
            failure("dream2", exc)
            metrics = Dream2.metrics(progress, committed=False)
            summary = "自主回忆未完成"
            if isinstance(exc, MemoryReviewProtocolError):
                part = "综合认知" if progress.subject_id else "对象选择"
                summary = f"{part}失败：模型未返回有效 JSON"
            stage = DreamStageResult("dream2", title, "failed", summary, metrics, type(exc).__name__)
        log = logger.warning if stage.error else logger.info
        log("[Dream2] %s%s · 历史搜索 %d · 原件读取 %d · 记忆搜索 %d · 证据核实 %d"
            " · %d 次 LLM 调用 · %s Tokens · %.1fs",
            summary, f"（{stage.error}）" if stage.error else "",
            metrics["history_search"], metrics["history_read"], metrics["memory_search"],
            metrics["memory_evidence"], progress.calls, f"{progress.tokens:,}", time.monotonic() - started)
        return stage

    @staticmethod
    def _combine(dream0: Dream0Report, dream1: Dream1Report) -> DreamReport:
        return DreamReport(
            summary=dream1.summary,
            full_report=dream1.full_report,
            memories_consolidated=dream0.memories_consolidated,
            memories_created=dream0.memories_created,
            memories_reused=dream0.memories_reused,
            memories_retained=dream0.memories_retained,
            memories_expired=dream0.memories_expired,
            memories_reinforced=dream0.memories_reinforced,
            memories_faded=dream0.memories_faded,
            memories_extracted=dream0.memories_consolidated,
            relations_reinforced=dream0.relations_reinforced,
            relations_created=dream0.relations_created,
            relations_decayed=dream0.relations_decayed,
            relations_dormant=dream0.relations_dormant,
            procedures_archived=dream0.procedures_archived,
            procedures_decayed=dream0.procedures_decayed,
            narratives_archived=dream0.narratives_archived,
            narratives_consolidated=dream0.narratives_consolidated,
            patterns_extracted=dream1.patterns_extracted,
            emotion_changes=dream1.emotion_changes,
            followup_signal=dream1.followup_signal,
            stages=[*dream0.stages, *dream1.stages],
        )

    def _record_experience(self, report: DreamReport) -> None:
        if self.exp_stream is None:
            return
        try:
            parts = [report.outcome(), f"长期记忆衰减{report.memories_faded}条"]
            if report.summary:
                parts.append(report.summary[:200])
            self.exp_stream.log(type="dream", content=" | ".join(parts), importance=0.6)
        except Exception as exc:
            logger.debug("[DreamEngine] experience write failed: %s", exc)
