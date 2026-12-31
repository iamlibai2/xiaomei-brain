"""Resolve durable Workspace Assets into sealed tool-call content handles."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .evidence import artifact_revision
from .models import Asset


class WorkspaceAssetContentResolver:
    """Bridge stable Asset identities to existing managed conversation files.

    The resolver is injected into a tool execution context. Plugins receive a
    trusted local handle only after Workspace membership and Person visibility
    have been checked; public Asset snapshots continue to hide host paths.
    """

    def __init__(self, service: Any, conversation_db: Any, agent_id: str) -> None:
        self._service = service
        self._conversation_db = conversation_db
        self._agent_id = str(agent_id or "default")

    def resolve(
        self,
        asset_id: str,
        *,
        person_id: str,
        session_id: str,
        workspace_id: str = "",
        writable: bool = False,
    ) -> dict[str, Any]:
        _, handle = self.resolve_with_asset(
            asset_id, person_id=person_id, session_id=session_id,
            workspace_id=workspace_id, writable=writable,
        )
        return handle

    def resolve_with_asset(
        self, asset_id: str, *, person_id: str, session_id: str,
        workspace_id: str = "", writable: bool = False,
    ) -> tuple[Asset, dict[str, Any]]:
        """Use the same checked Asset for the metadata and the content."""
        resolved_workspace_id = str(workspace_id or "").strip()
        if not resolved_workspace_id:
            resolved_workspace_id = self._service.store.focused_workspace_id(
                str(session_id or "").strip(),
                person_id=str(person_id or "").strip(),
            )
        if not resolved_workspace_id:
            raise ValueError("The current session is not focused on a Workspace")

        item, source_kind, source_session_id, source_id = (
            self._service.assets.content_reference(
                str(asset_id or "").strip(),
                resolved_workspace_id,
                person_id=str(person_id or "").strip(),
            )
        )
        if writable and item.nature != "working":
            raise ValueError("Only a working Asset can be revised")

        if source_kind == "attachment":
            attachment = self._conversation_db.get_attachment_metadata(
                source_session_id,
                source_id,
            )
            if attachment is None:
                raise ValueError("Asset source Attachment no longer exists")
            from xiaomei_brain.gateway.attachments import restore_attachment_refs

            restored, _images = restore_attachment_refs(
                self._agent_id,
                source_session_id,
                [attachment],
            )
            if not restored:
                raise ValueError("Asset source Attachment cannot be restored")
            resolved = dict(restored[0])
            resolved["workspace_asset_id"] = item.id
            resolved["workspace_id"] = resolved_workspace_id
            return item, resolved

        if source_kind == "artifact_snapshot":
            _, data = artifact_revision(
                self._conversation_db, item, source_session_id, source_id,
            )
            # A tool can hold this handle for the whole call. Never give it the
            # archive path or a writable reference to the live artifact.
            temp = TemporaryDirectory(prefix="xiaomei-evidence-")
            path = Path(temp.name) / ("snapshot" + Path(item.name).suffix)
            path.write_bytes(data)
            return item, {
                "id": item.id, "name": item.name, "kind": item.kind,
                "mime_type": item.mime_type, "size": item.size,
                "workspace_id": resolved_workspace_id, "workspace_asset_id": item.id,
                "local_path": str(path), "_temporary_directory": temp,
            }

        artifact = self._conversation_db.get_artifact_metadata(
            source_session_id,
            source_id,
        )
        if artifact is None:
            raise ValueError("Asset source Artifact no longer exists")

        from xiaomei_brain.gateway.artifacts import managed_artifact_path

        path = managed_artifact_path(self._agent_id, artifact)
        path = Path(path).resolve(strict=True)
        return item, {
            "id": item.id,
            "name": item.name or str(artifact.get("name") or path.name),
            "kind": item.kind or str(artifact.get("kind") or "file"),
            "mime_type": item.mime_type or str(artifact.get("mime_type") or ""),
            "size": item.size or path.stat().st_size,
            "local_path": str(path),
            "managed_artifact_path": str(path),
            "source_artifact": {
                "artifact_id": source_id,
                "session_id": source_session_id,
                "workspace_asset_id": item.id,
            },
            "workspace_asset_id": item.id,
            "workspace_id": resolved_workspace_id,
        }
