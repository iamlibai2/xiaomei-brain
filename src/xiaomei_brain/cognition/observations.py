"""Only retain typed handles, never tool text or excerpts from the conversation."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator

from xiaomei_brain.memory.review_focus import ReviewFocus


class Observations:
    def __init__(self):
        self._refs: dict[str, list[str]] = {}

    def _add(self, kind: str, refs: Iterable[str]) -> None:
        for ref in refs:
            if not isinstance(ref, str) or not re.fullmatch(
                r"(?:s|m[01]|msg|group|source|tool):[1-9][0-9]{0,18}", ref
            ):
                continue
            rows = self._refs.setdefault(kind, [])
            if len(rows) >= 4:
                break
            if ref not in rows:
                rows.append(ref)

    def shown(self, references) -> None:
        self._add("自动呈现", (row.get("id") for row in references if isinstance(row, dict)))

    def tool(self, name: str, result: str, message_id: int | None, *, subject_ref="") -> None:
        if name in ("memory_search", "memory_evidence", "history_search"):
            # Use the same public handles as the existing review, without running it.
            focus = ReviewFocus()
            focus.read_result(name, result, "")
            if name in ("memory_search", "history_search") and subject_ref:
                self._add("查询对象", [subject_ref])
            self._add("搜索返回", focus.returned)
            self._add("查过证据", focus.checked)
        elif name == "history_read":
            try:
                data = json.loads(result)
            except (ValueError, RecursionError):
                return
            if isinstance(data, dict) and not data.get("error") and data.get("success") is not False:
                read = any(data.get(key) for key in ("text", "document", "interpretation"))
                self._add("查阅" if read else "仅见索引", [data.get("ref")])
        elif name == "read_document" and message_id:
            self._add("文档阅读结果", [f"tool:{message_id}"])

    def summary(self, *, automatic: bool = False) -> str:
        return "；".join(
            kind + " " + ",".join(refs) for kind, refs in self._refs.items()
            if (kind == "自动呈现") == automatic
        )


def visible_reply(chunks: Iterable[str]) -> Iterator[str]:
    """Raw providers and non-stream fallbacks may expose the private reply suffix."""
    marker = "<MEMORY>"
    pending = ""
    hidden = False
    for chunk in chunks:
        if hidden:
            # The client sets its complete response only after the last chunk.
            continue
        text = pending + chunk
        visible, start, _ = text.partition(marker)
        hidden = bool(start)
        pending = ""
        if not hidden:
            tail = visible.rfind("<")
            if tail >= 0 and marker.startswith(visible[tail:]):
                pending, visible = visible[tail:], visible[:tail]
        if visible:
            yield visible
    if pending:
        yield pending
