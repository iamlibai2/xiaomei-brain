"""Only retain typed handles, never tool text or excerpts from the conversation."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable

from xiaomei_brain.memory.review_focus import ReviewFocus


def valid_ref(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(
        r"(?:s|m[01]|msg|group|source|tool):[1-9][0-9]{0,18}", value
    ))


class Observations:
    def __init__(self):
        self._refs: dict[str, list[str]] = {}

    def _add(self, kind: str, refs: Iterable[str]) -> None:
        for ref in refs:
            if not valid_ref(ref):
                continue
            rows = self._refs.setdefault(kind, [])
            if len(rows) >= 4:
                break
            if ref not in rows:
                rows.append(ref)

    def shown(self, references) -> None:
        self._add("自动呈现", (row.get("id") for row in references if isinstance(row, dict)))

    def consulted(self) -> frozenset[str]:
        """Only deliberate lookups, not all hits returned alongside them."""
        return frozenset(ref for kind in ("已查对象", "查过证据", "查阅")
                         for ref in self._refs.get(kind, ()))

    def checked(self) -> frozenset[str]:
        return frozenset(self._refs.get("查过证据", ()))

    def readings(self) -> Iterable[tuple[str, str]]:
        """A requested ID alone, a directory and incidental hits are not readings."""
        for kind in ("已查对象", "查过证据", "查阅", "文档阅读结果"):
            for ref in self._refs.get(kind, ()):
                yield ref, kind

    def tool(self, name: str, result: str, message_id: int | None, *, subject_ref="") -> None:
        if name in ("memory_search", "memory_evidence", "history_search"):
            # Use the same public handles as the existing review, without running it.
            focus = ReviewFocus()
            focus.read_result(name, result, "")
            if name in ("memory_search", "history_search") and subject_ref:
                self._add("查询对象", [subject_ref])
                if valid_ref(subject_ref) and subject_ref.startswith("s:"):
                    if name == "memory_search" and focus.returned:
                        self._add("已查对象", [subject_ref])
                    elif name == "history_search":
                        try:
                            data = json.loads(result)
                        except (ValueError, RecursionError):
                            return
                        if (isinstance(data, dict) and not data.get("error")
                                and data.get("success") is not False
                                and isinstance(data.get("messages"), list) and data["messages"]):
                            self._add("已查对象", [subject_ref])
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
                         if kind != "已查对象" and (kind == "自动呈现") == automatic
        )
