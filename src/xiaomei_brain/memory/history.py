"""On-demand access to visible conversation records, independent of extracted memory."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from itertools import islice
from heapq import merge
from pathlib import PureWindowsPath
from sys import maxsize

from .evidence import history_owner, visible_message_text, _excerpt
from .sources import VISIBLE_TOOL

MAX_PAGE = 20
MAX_TERMS = 12
_TEXT_LIMIT = 1200
KINDS = ("message", "attachment", "artifact", "resource", "tool_result", "receipt")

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
    SELECT 'group' AS kind, g.id, g.session_id, g.created_at, 'user' AS role, g.content,
           g.metadata, g.person_id AS user_id, g.display_name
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
    names = _attachment_names(row["metadata"])
    # Do not let matches in a redacted credential or hidden reasoning leak through.
    pos = 0
    if terms:
        lower = text.lower()
        pos = min((i for term in terms if (i := lower.find(term.lower())) >= 0), default=-1)
        if pos < 0 and not any(term.lower() in name.lower() for term in terms for name in names):
            return None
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


def access(conn, person_id, session_id, turn_id, source="both", *, expected_owner=None):
    owner = history_owner(conn, person_id, session_id)
    if not owner or (expected_owner is not None and owner != expected_owner):
        raise ValueError("当前会话未绑定有效身份，无法回查。")
    return dict(person=person_id, current=session_id, turn=turn_id,
                role={"person": "user", "agent": "assistant", "both": ""}[source],
                scope="conversation" if owner.startswith("conversation:") else "person",
                owner=owner.removeprefix("conversation:"))


def recall_messages(conn, params, names, shared_ids, before_id=None):
    """Locate visible person statements, never replay their text into a new chat.

    Shared sources are point lookups even if old. Bound the *input* to the
    automatic name search; explicit history_search still covers the full past.
    """
    params = dict(params, before=before_id, ids=json.dumps(shared_ids))
    base = _DIALOGUE + " AND (:before IS NULL OR m.id < :before)"
    matches = {}
    if shared_ids:
        for row in conn.execute(base + " AND m.id IN (SELECT value FROM json_each(:ids))", params):
            if _message(row, params["person"]):
                matches[row["id"]] = "共同证据"
    if names:
        terms = tuple(dict.fromkeys(names))[:MAX_TERMS]
        rows = conn.execute(f"""
            WITH recent AS ({base} ORDER BY m.id DESC LIMIT 512)
            SELECT * FROM recent
            WHERE EXISTS (SELECT 1 FROM json_each(:terms)
                          WHERE instr(lower(content), lower(value)) OR instr(lower(metadata), lower(value)))
            ORDER BY id DESC LIMIT 32
        """, dict(params, terms=json.dumps(terms)))
        for row in rows:
            # A match in hidden metadata or a redacted secret isn't a clue.
            if _message(row, params["person"], terms):
                matches.setdefault(row["id"], "相关原话")
    return matches


def search_history(conn: sqlite3.Connection, *, person_id: str, session_id: str, turn_id: str,
                   query: str | list[str] = "", start: str = "", end: str = "", around: str = "",
                   offset: int = 0, limit: int = 8, text_offset: int = 0, source: str = "person",
                   kind: str | list[str] = "message", subject_ref: str = "") -> dict:
    """Return chronological pages or only the neighbors in an authorized anchor's session."""
    if not all(isinstance(value, str) for value in (start, end, around)):
        raise ValueError("起止时间和消息编号应为字符串。")
    if source not in ("person", "agent", "both"):
        raise ValueError("source 只能是 person、agent 或 both。")
    terms = _search_terms(query)
    if not (terms or start or end or around or subject_ref):
        raise ValueError("请提供关键词 query、起止时间 start/end 或消息编号 around。")
    if (type(limit) is not int or not 1 <= limit <= MAX_PAGE
            or type(offset) is not int or not 0 <= offset < maxsize - limit):
        raise ValueError(f"limit 应为 1 至 {MAX_PAGE} 的整数，offset 应为非负整数。")
    if around and (terms or start or end or offset):
        raise ValueError("查看前后文时只需传 around，不要附带检索条件。")
    if type(text_offset) is not int or text_offset < 0 or (text_offset and not around):
        raise ValueError("续读长消息时，请同时传 around 和非负整数 text_offset。")
    kinds = [kind] if isinstance(kind, str) else kind
    if not isinstance(kinds, list) or not kinds or any(k not in KINDS for k in kinds):
        raise ValueError("未知的来源类型。")
    params = access(conn, person_id, session_id, turn_id, source)
    if subject_ref:
        from . import source_subjects, subjects

        if terms or start or end or around or kind != "message":
            raise ValueError("按对象找资料时只传 subject_ref 和可选的 offset、limit。")
        sid = subjects.resolve(conn, source_subjects.scope(params), subject_ref)
        if not sid:
            return {"messages": [], "has_more": False}
        return source_subjects.for_subject(conn, params, sid, offset=offset, limit=limit)
    group = params["scope"] == "conversation"
    observations = " UNION ALL " + _GROUP if group and source != "agent" else ""
    sql = "WITH visible AS NOT MATERIALIZED (" + _DIALOGUE + observations + ")"
    if around:
        messages = _around(conn, sql, params, around, text_offset)
        attach_refs(conn, params, messages)
        return {"messages": messages, "around": around}

    filters = []
    if terms:
        # OR predicates keep a single row per message before ordering/paging.
        keys = {f"q{i}": term for i, term in enumerate(terms)}
        filters.append("(" + " OR ".join(
            f"instr(lower(content),lower(:{key})) > 0 OR instr(lower(metadata),lower(:{key})) > 0"
            for key in keys) + ")")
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
    where = " AND ".join(filters)
    streams = []
    if "message" in kinds:
        rows = conn.execute(sql + " SELECT * FROM visible WHERE " + where
                            + " ORDER BY created_at, kind, id", params)
        streams.append((row["created_at"], item) for row in rows
                       if (item := _message(row, person_id, terms)))
    if any(k != "message" for k in kinds):
        streams.append(_other_hits(conn, params, kinds, where, terms))
    # Count only visible hits. Hidden reasoning and redacted secrets must not
    # change page boundaries or signal another match through next_offset.
    visible = (item for _, item in merge(*streams, key=lambda pair: pair[0]))
    page = list(islice(visible, offset, offset + limit + 1))
    result = {"messages": page[:limit], "has_more": len(page) > limit}
    attach_refs(conn, params, result["messages"])
    if result["has_more"]:
        result["next_offset"] = offset + limit
    return result


_FILES = """
    SELECT f.* FROM source_files f
    JOIN conversation_sessions s ON s.session_id=f.session_id
    WHERE s.deleted_at IS NULL AND s.scope_type=:scope AND s.scope_id=:owner
      AND (:scope='conversation' OR f.user_id=:owner)
      AND (:turn='' OR f.session_id<>:current OR f.turn_id<>:turn)
"""

_TOOLS = f"""
    SELECT m.id,m.session_id,m.created_at,m.tool_name,m.content,m.tool_call_id,
           json_extract(m.metadata,'$.turn_id') AS turn_id
    FROM messages m JOIN conversation_sessions s ON s.session_id=m.session_id
    WHERE m.role='tool' AND s.deleted_at IS NULL AND s.scope_type=:scope AND s.scope_id=:owner
      AND {VISIBLE_TOOL}
      AND (:scope='conversation' OR m.user_id=:owner)
      AND json_valid(m.metadata) AND (:turn='' OR m.session_id<>:current OR
            coalesce(json_extract(m.metadata,'$.turn_id'),'')<>:turn)
"""


def visible_originals(conn, params, links, before_id):
    """Recheck Dream2 citations against the same read scopes as history_read.

    Return identifiers only. A hidden source invalidates its whole summary,
    not just the citation (the text may still describe that source).
    """
    result = {}
    queries = {
        "message": ("msg", _DIALOGUE + " AND m.id<:before", "m"),
        "tool_result": ("tool", _TOOLS + " AND m.id<:before", "m"),
        "source_file": ("source", _FILES + " AND f.digest IS NOT NULL", "f"),
    }
    if params["scope"] == "conversation":
        queries["group_message"] = ("group", _GROUP, "g")
    for kind, (prefix, sql, alias) in queries.items():
        ids = [key for tag, key in links if tag == kind]
        if not ids:
            continue
        dialogue = kind in ("message", "group_message")
        fields = "*" if dialogue else "id"
        query = f"SELECT {fields} FROM ({sql} AND {alias}.id IN (SELECT value FROM json_each(:ids)))"
        for row in conn.execute(query, dict(params, before=before_id, ids=json.dumps(ids))):
            if dialogue and not _message(row, params["person"]):
                continue
            result[kind, str(row["id"])] = f"{prefix}:{row['id']}"
    return result


def attach_refs(conn, params, items):
    for item in items:
        if not item.get("attachments"):
            continue
        prefix, _, number = item["ref"].partition(":")
        field = "message_id" if prefix == "msg" else "group_id"
        rows = conn.execute(_FILES + f" AND f.{field}=:mid ORDER BY f.id LIMIT 12",
                            {**params, "mid": number})
        refs = [file_header(r) for r in rows]
        if refs:
            item["files"] = refs


def file_header(row):
    item = dict(ref=f"source:{row['id']}", source=row["kind"], name=row["name"],
                time=datetime.fromtimestamp(row["occurred_at"]).isoformat(" ", "seconds"),
                availability="archived" if row["digest"] else "remote_only")
    if row["presented"]:
        item["presentation"] = "已登记展示，不代表对方收到或已读"
    return item


_RECEIPTS = """
    SELECT a.id,a.revision,a.title,a.delivery_status,a.delivered_at,a.updated_at
    FROM agent_activity_runs a JOIN conversation_sessions s ON s.session_id=a.origin_session_id
    WHERE s.deleted_at IS NULL AND s.scope_type=:scope AND s.scope_id=:owner
      AND a.delivery_status IN ('delivered','not_delivered')
      AND (a.scope_type='person' OR (a.scope_type='session' AND a.origin_session_id=:current))
      AND :scope='person' AND a.person_id=:person
      AND (:turn='' OR a.origin_session_id<>:current OR a.origin_turn_id<>:turn)
"""


def has_receipts(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_activity_runs'").fetchone()


def _other_hits(conn, params, kinds, where, terms):
    parts = []
    if set(kinds).intersection({"attachment", "artifact", "resource"}):
        params["kinds"] = json.dumps(kinds)
        parts.append(f"""
            SELECT 'file' AS type,id,occurred_at AS created_at,name AS content,'' AS metadata
            FROM ({_FILES}) WHERE kind IN (SELECT value FROM json_each(:kinds))""")
    if "tool_result" in kinds:
        parts.append(f"""
            SELECT 'tool' AS type,id,created_at,content,tool_name AS metadata FROM ({_TOOLS})""")
    if "receipt" in kinds and has_receipts(conn):
        parts.append(f"""
            SELECT 'receipt' AS type,id,coalesce(delivered_at,updated_at) AS created_at,
                   title AS content,delivery_status AS metadata
            FROM ({_RECEIPTS})""")
    if not parts:
        return
    sql = " UNION ALL ".join(parts)
    for hit in conn.execute(f"SELECT type,id,created_at FROM ({sql}) WHERE {where} "
                            "ORDER BY created_at,type,id", params):
        bound = {**params, "id": hit["id"]}
        if hit["type"] == "file":
            row = conn.execute(_FILES + " AND f.id=:id", bound).fetchone()
            if row:
                yield hit["created_at"], file_header(row)
            continue
        if hit["type"] == "receipt":
            row = conn.execute(_RECEIPTS + " AND a.id=:id", bound).fetchone()
            if row:
                item = receipt_header(row)
                if not terms or any(t.lower() in (item["name"] + item["status"]).lower() for t in terms):
                    yield hit["created_at"], item
            continue
        row = conn.execute(_TOOLS + " AND m.id=:id", bound).fetchone()
        if not row:
            continue
        text = tool_text(row)
        name = row["tool_name"] or ""
        if terms and not any(t.lower() in (name + " " + text).lower() for t in terms):
            continue
        pos = min((i for t in terms if (i := text.lower().find(t.lower())) >= 0), default=0)
        start = max(0, pos - 100)
        yield hit["created_at"], dict(ref=f"tool:{row['id']}", source="tool_result", tool=name,
            time=datetime.fromtimestamp(row["created_at"]).isoformat(" ", "seconds"),
            text=text[start:start+400], text_offset=start, truncated=len(text)>400)


def tool_text(row):
    return _excerpt(row["content"], "tool", row["tool_name"], maxsize)[0]


def receipt_header(row):
    return dict(ref=f"receipt:{row['id']}:{row['revision']}", source="receipt",
                name=visible_message_text(row["title"], "user"), status=row["delivery_status"],
                time=datetime.fromtimestamp(row["delivered_at"] or row["updated_at"]).isoformat(" ", "seconds"),
                basis="自主活动的投递状态，不代表对方已读或签收")
