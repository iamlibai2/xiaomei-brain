"""Turn-local observations. These rows never feed back into retrieval or prompts."""

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import math

from .evidence import memory_ref

_log = logging.getLogger(__name__)
_rows: ContextVar[dict | None] = ContextVar("recall_trace_rows", default=None)


@contextmanager
def capture_recall(enabled):
    token = _rows.set({} if enabled else None)
    try:
        yield
    finally:
        _rows.reset(token)


def observe(memories, path="", *, short=False, reason="", shown=False, section=""):
    """Only inspect materialized, permission-filtered rows. Never consume an iterator."""
    rows = _rows.get()
    if rows is None or not isinstance(memories, (tuple, list)):
        return
    for rank, memory in enumerate(memories, 1):
        try:
            m = memory if isinstance(memory, dict) else memory.to_dict()
            ref = memory_ref(m.get("memory_id") or m.get("id"),
                             short=short or m.get("memory_layer") == "short_term")
            if not ref:
                continue
            row = rows.setdefault(ref, dict(id=ref, paths=[], shown=False, summary=""))
            if path and path not in row["paths"]:
                row["paths"].append(path)
                # A later stage may select a row excluded by an earlier path.
                row.pop("reason", None)
                if path != "window":
                    row.setdefault("rank", rank)
            if section:
                row["section"] = section
            if path == "experience" or m.get("source") == "experience":
                row["kind"] = "experience"
            elif m.get("belief_level") == "synthesis":
                row["kind"] = "synthesis"
            elif m.get("state") in ("corrected", "superseded"):
                row["kind"] = "history"
            elif m.get("nature"):
                row["kind"] = str(m["nature"])[:40]
            # Only references already visible to the retriever at this point.
            # Never query today's evidence to reconstruct yesterday's decision.
            if m.get("subjects"):
                row["objects"] = [dict(id=o.get("id"), name=o.get("name"), role=o.get("role"))
                                  for o in m["subjects"] if isinstance(o, dict)]
            if m.get("original_refs") or m.get("origin_ref"):
                row["refs"] = list(m.get("original_refs") or [m["origin_ref"]])
            if isinstance(m.get("window_rank"), int):
                row["window_rank"] = m["window_rank"] + 1
            if m.get("discovered_via"):
                row["via"] = str(m["discovered_via"])[:160]
            if m.get("basis"):
                row["basis"] = str(m["basis"])[:40]
            for key, value in (
                ("source", m.get("source") or m.get("formation_source")),
                ("subject", m.get("subject")), ("aspect", m.get("aspect")),
                ("summary", m.get("content") or m.get("lesson")),
            ):
                if value:
                    row[key] = str(value)[:2000 if key == "summary" else 100]
                    if key == "summary" and len(str(value)) > 2000:
                        row["truncated"] = True
            score = m.get("score")
            if isinstance(score, (float, int)) and math.isfinite(score):
                row.setdefault("score", score)
            if shown:
                row["shown"] = True
                row.pop("reason", None)
            elif reason and not row["shown"]:
                row["reason"] = reason
        except Exception:
            _log.debug("Cannot project recall candidate", exc_info=True)


def publish_recall(image, **timings):
    rows = _rows.get()
    if rows is None:
        return
    try:
        from xiaomei_brain.base.vector_trace import record_vector_trace

        policy = getattr(getattr(image, "_context_config", None), "prompt_sections", {})
        if isinstance(policy, dict):
            for ref, row in rows.items():
                if row["shown"]:
                    continue
                key = "short_term_memories" if ref.startswith("m0:") else "long_term_memories"
                if row["paths"] == ["experience"]:
                    key = "experience"
                if policy.get(key) is False:
                    row["reason"] = "disabled"
        record_vector_trace(source="memory.window", phase="context",
                            metadata={"prep": timings, "rows": rows})
    except Exception:
        _log.debug("Cannot emit recall trace", exc_info=True)
