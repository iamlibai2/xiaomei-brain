"""Per-cycle telemetry. Private text goes directly to the local console only."""
from __future__ import annotations

import logging
import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class DreamTrace:
    display: Callable[[str], None] | None = None
    calls: int = 0
    tokens: int = 0
    phases: list[dict] = field(default_factory=list)


_current: ContextVar[DreamTrace | None] = ContextVar("dream_trace", default=None)


@contextmanager
def trace_dream(display=None):
    trace = DreamTrace(display)
    token = _current.set(trace)
    try:
        yield trace
    finally:
        _current.reset(token)
        _save(trace.phases)


def record_usage(record) -> None:
    trace = _current.get()
    if trace is not None:
        trace.calls += 1
        trace.tokens += record.total_tokens


def detail(title: str, content: str, *, previous: str = "", old_ref: str = "") -> None:
    """No copies in DreamReport, Activity, logging handlers or other prompts."""
    trace = _current.get()
    if trace is None or trace.display is None:
        return
    lines = [f"  │ {title}"]
    if old_ref:
        lines.extend((f"  │   原 [{old_ref}] {previous}", f"  │   现 {content}"))
    else:
        lines.append(f"  │   {content}")
    # Documents and replies may contain terminal control sequences.
    text = "\n".join(lines)
    try:
        trace.display("".join(c for c in text if c in "\n\t" or c.isprintable()))
    except Exception:
        # A closed terminal must never undo a write or interrupt sleep.
        trace.display = None
        logger.warning("[DreamEngine] 终端不可用，本轮停止显示梦境详情")


# Bind only the sleep activity, never the contents printed by detail().
_sink = ContextVar("dream_activity", default=None)


@contextmanager
def observe_sleep(activity_id, store):
    token = _sink.set((activity_id, store))
    try:
        yield
    finally:
        _sink.reset(token)


def _save(phases):
    sink = _sink.get()
    if not sink or not all(sink) or not phases:
        return
    activity_id, store = sink
    try:
        path = store.directory.parent / "dream-analysis.sqlite3"
        with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS cycles (activity_id TEXT PRIMARY KEY, phases TEXT NOT NULL)")
            db.execute("INSERT OR REPLACE INTO cycles VALUES (?,?)", (activity_id, json.dumps(phases)))
    except Exception as exc:
        logger.warning("[DreamEngine] 梦境观测未保存: %s", type(exc).__name__)


def _phase():
    trace = _current.get()
    return trace.phases[-1] if trace and trace.phases else None


@contextmanager
def measure(name):
    trace = _current.get()
    if trace is None:
        yield
        return
    phase = dict(name=name, steps=[], changes=[], errors=[], lookups=[])
    trace.phases.append(phase)
    calls, tokens, start = trace.calls, trace.tokens, time.monotonic()
    try:
        yield
    except Exception as exc:
        failure(name, exc)
        raise
    finally:
        phase.update(calls=trace.calls - calls, tokens=trace.tokens - tokens,
                     elapsed_ms=round((time.monotonic() - start) * 1000))


def steps(results):
    if phase := _phase():
        for result in results:
            metrics = {k: v for k, v in (result.metrics or {}).items() if type(v) is int}
            phase["steps"].append(dict(name=result.name, status=result.status, metrics=metrics))


def failure(step, exc):
    if phase := _phase():
        phase["errors"].append(dict(step=step, type=type(exc).__name__))


def committed(person, ref):
    if (phase := _phase()) and ref:
        phase["changes"].append(dict(person=person, ref=ref))


def focus(person, subject):
    if phase := _phase():
        phase.update(person=person, subject=subject)


def lookup(tool, refs):
    if phase := _phase():
        phase["lookups"].append(dict(tool=tool, refs=sorted(refs)))
