"""Resolve an authorized Workspace artifact revision, never a caller-supplied file."""
from __future__ import annotations

from typing import Any

from ..memory.sources import root_for, verified_bytes
from .models import Asset


def artifact_revision(
    db: Any, asset: Asset, session_id: str, artifact_id: str,
) -> tuple[int, bytes]:
    """Called after the Workspace and Asset link checks, for freezing or reading."""
    if db is None:
        raise ValueError("缺少会话原件库，不能核实证据版本。")

    params = dict(session=session_id, artifact=artifact_id, size=asset.size, digest=asset.sha256)
    if asset.nature == "working":
        # Pin the exact registration, even when several saves have identical bytes.
        match = "f.received_at = a.updated_at"
    elif "source_file_id" in asset.metadata:
        source_id = asset.metadata["source_file_id"]
        if type(source_id) is not int or not 0 < source_id < 2**63:
            raise ValueError("证据的原件编号无效。")
        params["source_id"] = source_id
        match = "f.id = :source_id"
    else:
        # Old evidence has no source id. Never infer its version from the latest file.
        match = "f.received_at <= :frozen_at"
        params["frozen_at"] = asset.created_at

    rows = db._get_conn().execute(f"""
        SELECT f.id FROM artifacts a
        JOIN source_files f ON f.artifact_row = a.id AND f.kind = 'artifact'
          AND f.session_id = a.session_id AND f.artifact_id = a.artifact_id
          AND f.user_id = a.user_id
        WHERE a.session_id = :session AND a.artifact_id = :artifact
          AND f.digest = :digest AND f.size = :size AND {match}
        LIMIT 2
    """, params).fetchall()
    if len(rows) != 1:
        raise ValueError("无法唯一核实证据对应的原件版本，不能用最新版替代。")
    try:
        content = verified_bytes(root_for(db.db_path), asset.sha256, asset.size)
    except (OSError, ValueError) as exc:
        raise ValueError("证据原件缺失或校验失败，不能用最新版替代。") from exc
    return int(rows[0][0]), content
