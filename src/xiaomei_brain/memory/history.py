"""On-demand access to visible conversation records, independent of extracted memory."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from itertools import islice
from pathlib import PureWindowsPath
from sys import maxsize

from .evidence import history_owner, visible_message_text

MAX_PAGE = 20
MAX_TERMS = 12
_TEXT_LIMIT = 1200

# All lookups (including a ref supplied by the model) start from this same scope.
_DIALOGUE = """
    SELECT 'msg' AS kind, m.id, m.session_id, m.created_at, m.role, m.content,
           m.metadata, m.user_id, p.display_name
    FROM messages m
    JOIN conversation_sessions s ON s.session_id=m.session_id
    LEFT JOIN persons p ON :scope='person' AND m.role='user' AND p.person_id=m.user_id
    WHERE s.deleted_at IS NULL AND s.scope_type=:scope AND s.scope_id=:owner
      AND (:scope='conversation' OR m.user_id=:owner)
      AND m.role IN ('user','assistant') AND (:role='' OR m.role=:role)
      AND m.tool_call_id IS NULL
      AND CASE WHEN json_valid(m.metadata) THEN
            (m.role='user' OR coalesce(json_array_length(m.metadata,'$.tool_calls'),0)=0)
            AND (:turn='' OR m.session_id<>:current OR
                 coalesce(json_extract(m.metadata,'$.turn_id'),'')<>:turn)
          ELSE m.role='user' END
"""

# A mention can be stored both as group perception and as an interactive turn.
# Prefer the dialogue row; identical text sent twice is NOT a duplicate.
_GROUP = """
    UNION ALL
    SELECT 'group', g.id, g.session_id, g.created_at, 'user', g.content,
           g.metadata, g.person_id, g.display_name
    FROM group_messages g
    JOIN conversation_sessions s ON s.session_id=g.session_id
    WHERE s.deleted_at IS NULL AND s.scope_type='conversation' AND s.scope_id=:owner
      AND (g.session_id, g.external_message_id) NOT IN (
          SELECT m.session_id, json_extract(m.metadata,'$.external_message_id')
          FROM messages m JOIN conversation_sessions t ON m.session_id=t.session_id
          WHERE t.scope_type='conversation' AND t.scope_id=:owner AND t.deleted_at IS NULL
            AND m.role='user' AND json_valid(m.metadata)
            AND json_extract(m.metadata,'$.external_message_id') IS NOT NULL
      )
"""


def _time_bound(value: str, *, end: bool = False) -> float:
    stamp = datetime.fromisoformat(value)
    if end and len(value) == 10:
        stamp += timedelta(days=1)
    return stamp.timestamp()


def _attachment_names(metadata: str) -> list[str]:
    """Only return filenames, never paths, tokens, inline data or file access."""
    try:
        meta = json.loads(metadata or "{}")
    except (ValueError, RecursionError):
        return []
    if not isinstance(meta, dict):
        return []
    items = meta.get("attachments")
    items = list(items) if isinstance(items, list) else []
    items.append(meta.get("materialized_attachment") or meta.get("remote_attachment"))
    return [PureWindowsPath(a["name"]).name[:160] for a in items
            if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"]][:12]


def _search_terms(query: str | list[str]) -> tuple[str, ...]:
    if isinstance(query, str):
        return (query.strip(),) if query.strip() else ()
    if not isinstance(query, list) or not 1 <= len(query) <= MAX_TERMS or not all(
        isinstance(term, str) and term.strip() for term in query
    ):
        raise ValueError(f"query 应为原文字词，或 1 至 {MAX_TERMS} 个非空字词组成的数组。")
    return tuple(dict.fromkeys(term.strip() for term in query))


def _message(row: sqlite3.Row, person_id: str, terms: tuple[str, ...] = (),
             text_offset: int = 0) -> dict | None:
    text = visible_message_text(row["content"], row["role"])
    # Do not let matches in a redacted credential or hidden reasoning leak through.
    pos = 0
    if terms:
        lower = text.lower()
        pos = min((i for term in terms if (i := lower.find(term.lower())) >= 0), default=-1)
        if pos < 0:
            return None
    names = _attachment_names(row["metadata"])
    if not text.strip() and not names:
        return None
    start = text_offset or max(0, min(pos - _TEXT_LIMIT // 3, len(text) - _TEXT_LIMIT))
    if start and start >= len(text):
        return None
    item = {
        "ref": f"{row['kind']}:{row['id']}",
        "time": datetime.fromtimestamp(row["created_at"]).isoformat(timespec="seconds", sep=" "),
        "source": "agent" if row["role"] == "assistant" else "person",
        "text": text[start:start + _TEXT_LIMIT],
    }
    if item["source"] == "person":
        name = (row["display_name"] or "").strip()
        item["speaker"] = name if name and name != row["user_id"] else (
            "当前发言人" if row["user_id"] == person_id else "群内其他发言人"
        )
    if len(text) > _TEXT_LIMIT:
        item["truncated"] = True
        item["text_offset"] = start
        if start + _TEXT_LIMIT < len(text):
            item["next_text_offset"] = start + _TEXT_LIMIT
    if names:
        item["attachments"] = names
    return item


def _around(conn: sqlite3.Connection, sql: str, params: dict, ref: str, text_offset: int) -> list[dict]:
    kind, _, number = ref.partition(":")
    if kind not in ("msg", "group") or not number.isascii() or not number.isdecimal() or len(number) > 19:
        raise ValueError("请原样使用搜索结果中的 ref，例如 msg:123。")
    anchor = conn.execute(sql + " SELECT * FROM visible WHERE kind=:kind AND id=:number",
                          {**params, "kind": kind, "number": number}).fetchone()
    if not anchor or not (center := _message(anchor, params["person"], text_offset=text_offset)):
        return []
    if text_offset:
        return [center]

    def neighbors(before: bool) -> list[dict]:
        op, order = ("<", "DESC") if before else (">", "ASC")
        rows = conn.execute(sql + f"""
            SELECT * FROM visible WHERE session_id=:sid
              AND (created_at,kind,id) {op} (:stamp,:kind,:id)
            ORDER BY created_at {order}, kind {order}, id {order} LIMIT 3
        """, {**params, "sid": anchor["session_id"], "stamp": anchor["created_at"],
              "kind": anchor["kind"], "id": anchor["id"]})
        return [item for row in rows if (item := _message(row, params["person"]))]

    return [*reversed(neighbors(True)), center, *neighbors(False)]


def search_history(conn: sqlite3.Connection, *, person_id: str, session_id: str, turn_id: str,
                   query: str | list[str] = "", start: str = "", end: str = "", around: str = "",
                   offset: int = 0, limit: int = 8, text_offset: int = 0, source: str = "person") -> dict:
    """Return chronological pages or only the neighbors in an authorized anchor's session."""
    if not all(isinstance(value, str) for value in (start, end, around)):
        raise ValueError("起止时间和消息编号应为字符串。")
    if source not in ("person", "agent", "both"):
        raise ValueError("source 只能是 person、agent 或 both。")
    terms = _search_terms(query)
    if not (terms or start or end or around):
        raise ValueError("请提供关键词 query、起止时间 start/end 或消息编号 around。")
    if (type(limit) is not int or not 1 <= limit <= MAX_PAGE
            or type(offset) is not int or not 0 <= offset < maxsize - limit):
        raise ValueError(f"limit 应为 1 至 {MAX_PAGE} 的整数，offset 应为非负整数。")
    if around and (terms or start or end or offset):
        raise ValueError("查看前后文时只需传 around，不要附带检索条件。")
    if type(text_offset) is not int or text_offset < 0 or (text_offset and not around):
        raise ValueError("续读长消息时，请同时传 around 和非负整数 text_offset。")
    owner = history_owner(conn, person_id, session_id)
    if not owner:
        return {"error": "当前会话未绑定有效身份，无法回查。"}
    group = owner.startswith("conversation:")
    params = dict(person=person_id, current=session_id, turn=turn_id,
                  role={"person": "user", "agent": "assistant", "both": ""}[source],
                  scope="conversation" if group else "person",
                  owner=owner.removeprefix("conversation:"))
    observations = _GROUP if group and source != "agent" else ""
    sql = "WITH visible AS NOT MATERIALIZED (" + _DIALOGUE + observations + ")"
    if around:
        return {"messages": _around(conn, sql, params, around, text_offset), "around": around}

    filters = []
    if terms:
        # OR predicates keep a single row per message before ordering/paging.
        keys = {f"q{i}": term for i, term in enumerate(terms)}
        filters.append("(" + " OR ".join(f"instr(lower(content),lower(:{key})) > 0" for key in keys) + ")")
        params.update(keys)
    try:
        if start:
            filters.append("created_at>=:start")
            params["start"] = _time_bound(start)
        if end:
            filters.append("created_at<:end")
            params["end"] = _time_bound(end, end=True)
    except (ValueError, OverflowError, OSError):
        raise ValueError("时间格式应为 YYYY-MM-DD 或 ISO 日期时间。") from None
    if start and end and params["start"] >= params["end"]:
        raise ValueError("结束时间应晚于开始时间。")
    rows = conn.execute(sql + " SELECT * FROM visible WHERE " + " AND ".join(filters)
                        + " ORDER BY created_at, kind, id", params)
    # Count only visible hits. Hidden reasoning and redacted secrets must not
    # change page boundaries or signal another match through next_offset.
    visible = (item for row in rows if (item := _message(row, person_id, terms)))
    page = list(islice(visible, offset, offset + limit + 1))
    result = {"messages": page[:limit], "has_more": len(page) > limit}
    if result["has_more"]:
        result["next_offset"] = offset + limit
    return result
