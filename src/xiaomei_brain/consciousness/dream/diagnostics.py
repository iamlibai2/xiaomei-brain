"""Per-cycle telemetry. Private text goes directly to the local console only."""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class DreamTrace:
    display: Callable[[str], None] | None = None
    calls: int = 0
    tokens: int = 0


_current: ContextVar[DreamTrace | None] = ContextVar("dream_trace", default=None)


@contextmanager
def trace_dream(display=None):
    trace = DreamTrace(display)
    token = _current.set(trace)
    try:
        yield trace
    finally:
        _current.reset(token)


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
