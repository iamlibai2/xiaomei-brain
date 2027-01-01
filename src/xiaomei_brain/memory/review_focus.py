"""Turn-local lookup hints for review. No lookup result is itself a new source."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from . import history, source_subjects, subjects
from .evidence import episode_sources, memory_ref


@dataclass
class ReviewFocus:
    # Keys are public, layer-qualified handles. Values are local turn labels.
    checked: dict[str, str] = field(default_factory=dict)
    returned: dict[str, str] = field(default_factory=dict)
    readings: dict[str, set[int]] = field(default_factory=dict)
    originals: dict[int, int] = field(default_factory=dict)
    objects: list[int] = field(default_factory=list)

    def _remember(self, ref, label, *, checked=False):
        if isinstance(ref, str) and ref and memory_ref(ref) == ref:
            (self.checked if checked else self.returned).setdefault(ref, label)

    def lookup_label(self, conn, scope, original, ref):
        if original not in self.checked:
            return self.returned[original] + " 检索候选"
        text = self.checked[original] + " 回查证据"
        if self.originals and original in self.readings:
            actual = {mid for kind, mid in episode_sources(conn, scope, ref) if kind == "tool_result"}
            files = sorted({self.originals[mid] for mid in self.readings[original]
                            if mid in self.originals and str(mid) in actual})
            if files:
                text += "；历史阅读依据=" + "、".join(f"source:{fid}" for fid in files)
        return text

    def read_result(self, tool, text, label):
        if tool == "memory_search":
            # Only the tool's top-level row handles; not inline references,
            # indented history, subjects mentioned in prose or paging hints.
            for ref in re.findall(r"(?m)^- \[(m[01]:[0-9]+)\] \[", text):
                self._remember(ref, label)
            return
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return
        if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
            return
        if tool == "memory_evidence":
            items = data.get("memories")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict) or not isinstance(item.get("sources"), list):
                        continue
                    ref = item.get("ref")
                    for source in item["sources"]:
                        if not isinstance(source, dict) or source.get("purpose"):
                            continue
                        self._remember(ref, label, checked=True)
                        if (isinstance(ref, str) and ref in self.checked
                                and source.get("source") == "tool_result"
                                and source.get("tool") in ("history_read", "read_document")):
                            match = re.fullmatch(r"tool:([1-9][0-9]{0,18})", str(source.get("ref")))
                            if match:
                                self.readings.setdefault(ref, set()).add(int(match[1]))
            evolution = data.get("evolution")
            if isinstance(evolution, dict) and isinstance(evolution.get("beliefs"), dict):
                for ref, item in evolution["beliefs"].items():
                    if isinstance(item, dict) and item.get("sources"):
                        self._remember(ref, label)
        elif tool == "history_search" and isinstance(data.get("messages"), list):
            for item in data["messages"]:
                if isinstance(item, dict):
                    self._remember(item.get("memory_ref"), label)


def collect(conn, batch, scope, outputs, labels, readings):
    """Follow only lookups from this exact batch, not general activity or trace logs."""
    focus = ReviewFocus()
    turns = {int(mid): labels[tid] for tid, turn in outputs.items()
             for _, mid in turn.get("tool_result", ())}
    if not turns:
        return focus
    rows = conn.execute("""
        SELECT id,tool_name,content FROM messages
        WHERE session_id=? AND role='tool' AND id IN (SELECT value FROM json_each(?))
          AND tool_name IN ('memory_evidence','memory_search','history_search')
          AND coalesce(json_extract(metadata,'$.observation.status'),'completed')='completed'
        ORDER BY id DESC
    """, (batch["session_id"], json.dumps(list(turns))))
    for mid, name, content in rows:
        focus.read_result(name, content, turns[mid])
    cited = {mid for ids in focus.readings.values() for mid in ids}
    focus.originals = source_subjects.consulted_originals(conn, batch, scope, cited)

    # A directed lookup names the root; the returned rows may be neighbours.
    # Pair parallel calls by ID, speaker and turn, never by adjacency.
    directed = conn.execute("""
        SELECT json_extract(c.value,'$.function.arguments') AS args
        FROM messages m JOIN messages a ON a.session_id=m.session_id AND a.user_id=m.user_id
          AND a.role='assistant' AND a.id<m.id
          AND CASE WHEN json_valid(a.metadata) THEN json_extract(a.metadata,'$.turn_id') END
              =json_extract(m.metadata,'$.turn_id')
        JOIN json_each(CASE WHEN json_valid(a.metadata) THEN a.metadata END,'$.tool_calls') c
          ON c.type='object' AND json_extract(c.value,'$.id')=m.tool_call_id
          AND json_extract(c.value,'$.function.name')=m.tool_name
        WHERE m.session_id=? AND m.role='tool' AND m.id IN (SELECT value FROM json_each(?))
          AND m.tool_call_id<>'' AND m.tool_name IN ('memory_search','history_search')
          AND coalesce(json_extract(m.metadata,'$.observation.status'),'completed')='completed'
        GROUP BY m.id HAVING count(*)=1 ORDER BY m.id DESC
    """, (batch["session_id"], json.dumps(list(turns))))
    for (args,) in directed:
        try:
            data = json.loads(args)
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(data, dict) and (sid := subjects.resolve(conn, scope, data.get("subject_ref"))):
            focus.objects.append(sid)
    if readings:
        try:
            params = history.access(conn, batch["person_id"], batch["session_id"], "", expected_owner=scope.key)
        except ValueError:
            return focus
        links = source_subjects.for_sources(conn, params, set(readings.values()))
        for fid in (readings[mid] for mid in sorted(readings, reverse=True)):
            focus.objects.extend(int(item["subject_ref"][2:]) for item in links.get(fid, ()))
    return focus
