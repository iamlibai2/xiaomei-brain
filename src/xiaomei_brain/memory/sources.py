"""Immutable bytes for original materials. The conversation DB owns references.

Messages (including tool outputs) already have durable identities. Only files
need a new row per occurrence/revision. The hash is never an access credential.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
from uuid import uuid4


# History listings are projections, not new evidence. A reread can be
# cited as an observation only while its source is still visible. The
# caller checks the current tool message's scope and aliases it as m.
VISIBLE_TOOL = """
    COALESCE(m.tool_name,'') NOT IN ('history_search','memory_search','memory_evidence')
    AND (m.tool_name IS NOT 'history_read' OR EXISTS (
        SELECT 1 FROM source_files original
        JOIN conversation_sessions src ON src.session_id=original.session_id
        JOIN conversation_sessions reader ON reader.session_id=m.session_id
        WHERE original.id = CASE WHEN json_valid(m.content)
                  THEN CAST(substr(json_extract(m.content,'$.ref'),8) AS INTEGER) END
          AND CASE WHEN json_valid(m.content)
                  THEN json_extract(m.content,'$.ref') = 'source:' || original.id END
          AND src.deleted_at IS NULL AND reader.deleted_at IS NULL
          AND src.scope_type=reader.scope_type AND src.scope_id=reader.scope_id
          AND (src.scope_type='conversation' OR original.user_id=m.user_id)
    ))
"""


def browser_download(root: Path, content: str):
    """Only capture the browser adapter's successful, workspace-local download."""
    try:
        result = json.loads(content)
        if not isinstance(result, dict) or result.get("downloaded") is not True:
            return None
        base = root / "workspace" / "downloads"
        path = (root / "workspace" / result["workspace_path"]).resolve(strict=True)
        if path.parent != base or path.name != result["name"] or not path.is_file():
            return None
        if not 0 < path.stat().st_size == result["size"] <= 10 * 1024 * 1024:
            return None
        return path.name, str(result.get("mime_type") or ""), result["size"], preserve(root, path.read_bytes())
    except json.JSONDecodeError:
        return None
    except (TypeError, ValueError, OSError, KeyError):
        logging.getLogger(__name__).warning("Browser download could not be archived")
        return None


def record_download(conn, mid, session_id, user_id, metadata, call, stamp, download):
    conn.execute("""
        INSERT INTO source_files(kind,session_id,user_id,turn_id,tool_call_id,message_id,
            name,mime_type,size,digest,occurred_at,received_at)
        VALUES('resource',?,?,?,?,?,?,?,?,?,?,?)
    """, (session_id, user_id, (metadata or {}).get("turn_id") or "", call or "", mid,
          *download, stamp, stamp))


def initialize(conn: sqlite3.Connection) -> None:
    from .subjects import ensure_identities, ensure_link_evidence

    ensure_identities(conn)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS source_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK(kind IN ('attachment','artifact','resource')),
            session_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            turn_id TEXT NOT NULL DEFAULT '',
            tool_call_id TEXT NOT NULL DEFAULT '',
            message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
            group_id INTEGER REFERENCES group_messages(id) ON DELETE CASCADE,
            attachment_id TEXT,
            artifact_row INTEGER,
            artifact_id TEXT,
            previous_id INTEGER REFERENCES source_files(id) ON DELETE SET NULL,
            name TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            size INTEGER NOT NULL,
            digest TEXT,
            occurred_at REAL NOT NULL,
            received_at REAL NOT NULL,
            presented INTEGER NOT NULL DEFAULT 0,
            UNIQUE(message_id,attachment_id),
            UNIQUE(group_id,attachment_id),
            UNIQUE(artifact_row,received_at)
        );
        CREATE INDEX IF NOT EXISTS source_session_time ON source_files(session_id,occurred_at);
        CREATE INDEX IF NOT EXISTS source_call ON source_files(session_id,turn_id,tool_call_id);
        CREATE INDEX IF NOT EXISTS source_previous ON source_files(previous_id);
        -- A material can be identified long before it yields any memories.
        -- Bind one occurrence/revision, never a mutable path, digest or artifact ID.
        CREATE TABLE IF NOT EXISTS source_subjects (
            source_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
            subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
            evidence_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            created_at REAL NOT NULL,
            retired_at REAL,
            retired_by INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            PRIMARY KEY(source_id,subject_id,evidence_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS source_subject_current
            ON source_subjects(subject_id,source_id) WHERE retired_at IS NULL;
        CREATE VIEW IF NOT EXISTS artifact_revisions AS
            SELECT artifact_row AS id,session_id,user_id,turn_id,received_at AS updated_at,
                   artifact_id,name,id AS source_id
            FROM source_files WHERE kind='artifact'
            UNION ALL
            SELECT id,session_id,user_id,turn_id,updated_at,artifact_id,name,NULL
            FROM artifacts a WHERE NOT EXISTS (
                SELECT 1 FROM source_files f WHERE f.artifact_row=a.id AND f.received_at=a.updated_at
            );
    """)
    ensure_link_evidence(conn, "source_subjects")


def root_for(db_path: Path) -> Path:
    directory = Path(db_path).resolve().parent
    return directory.parent if directory.name == "memory" else directory


def blob_path(root: Path, digest: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid source digest")
    path = root / "sources" / "files" / digest[:2] / digest
    if path.resolve() != root.resolve() / "sources" / "files" / digest[:2] / digest:
        raise ValueError("Invalid source location")
    return path


def preserve(root: Path, data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    path = blob_path(root, digest)
    if path.exists():
        with path.open("rb") as stored:
            if hashlib.file_digest(stored, "sha256").hexdigest() == digest:
                return digest
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{uuid4().hex}.tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return digest


def preserve_file(root: Path, source: Path) -> str:
    """Archive a file without constructing a second in-memory copy."""
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    path = blob_path(root, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        with path.open("rb") as stored:
            if hashlib.file_digest(stored, "sha256").hexdigest() == digest:
                return digest
    temp = path.with_name(f".{uuid4().hex}.tmp")
    try:
        shutil.copyfile(source, temp)
        with temp.open("rb") as copy:
            if hashlib.file_digest(copy, "sha256").hexdigest() != digest:
                raise ValueError("Source changed while archiving")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return digest


def verified_bytes(root: Path, digest: str, size: int) -> bytes:
    path = blob_path(root, digest)
    if path.stat().st_size != size:
        raise ValueError("Original size mismatch")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Original content mismatch")
    return data


def record_attachments(conn, *, session_id, user_id, message_id, metadata, stamp, group=False):
    """Only accept server-created descriptors. Never persist a client file path."""
    items = metadata.get("attachments", [])
    items = list(items) if isinstance(items, list) else []
    if group:
        items.append(metadata.get("materialized_attachment") or metadata.get("remote_attachment"))
    for item in items:
        if not isinstance(item, dict) or not item.get("id") or not item.get("name"):
            continue
        remote = group and item is metadata.get("remote_attachment")
        digest = None if remote else item.get("_original_digest")
        if not remote and not digest:
            continue
        occurred = metadata.get("external_timestamp")
        if isinstance(occurred, (float, int)) and occurred > 10_000_000_000:
            occurred /= 1000
        if not isinstance(occurred, (float, int)) or not 0 < occurred < 253402300800:
            occurred = stamp
        conn.execute("""
            INSERT INTO source_files(kind,session_id,user_id,turn_id,message_id,group_id,
                    attachment_id,name,mime_type,size,digest,occurred_at,received_at)
            VALUES('attachment',?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(group_id,attachment_id) DO UPDATE SET
                name=excluded.name, mime_type=excluded.mime_type, size=excluded.size,
                digest=excluded.digest, received_at=excluded.received_at
                WHERE source_files.digest IS NULL AND excluded.digest IS NOT NULL
            ON CONFLICT(message_id,attachment_id) DO NOTHING
        """, (session_id, user_id, metadata.get("turn_id") or "",
              None if group else message_id, message_id if group else None,
              item["id"], PureWindowsPath(str(item["name"])).name, item.get("mime_type") or "",
              int(item.get("size") or 0), digest, occurred, stamp))


def record_artifact(conn, session_id, user_id, item, row_id, tool_call_id):
    digest = item.get("_original_digest")
    if not digest:
        return
    prior = conn.execute("""
        SELECT id FROM source_files WHERE artifact_row=? AND session_id=? AND user_id=?
        ORDER BY received_at DESC LIMIT 1
    """, (row_id, session_id, user_id)).fetchone()
    conn.execute("""
        INSERT INTO source_files(kind,session_id,user_id,turn_id,tool_call_id,artifact_row,
                artifact_id,previous_id,name,mime_type,size,digest,occurred_at,received_at,presented)
        VALUES('artifact',?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (session_id, user_id, item.get("turn_id") or "", tool_call_id, row_id,
          item["id"], prior["id"] if prior else None, item["name"], item.get("mime_type") or "",
          item["size"], digest, item["updated_at"], item["updated_at"], bool(item.get("presented"))))
