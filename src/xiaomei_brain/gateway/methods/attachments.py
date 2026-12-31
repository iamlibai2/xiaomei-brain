"""Gateway methods for Agent-owned conversation attachments."""

from __future__ import annotations

from typing import Any

from ..attachments import (
    AttachmentError, MAX_ATTACHMENT_BYTES, public_attachment_metadata,
    read_stored_attachment, stored_attachment_path,
)
from ..uploads import Uploads
from ..media_access import MediaAccessError
from ..connection import cm
from ..protocol import ErrorCode, build_error, build_response
from ..schemas import AttachmentGetParams, AttachmentUploadParams, format_error


class AttachmentMethods:
    def __init__(self, living: Any) -> None:
        self._living = living
        self.uploads = Uploads(getattr(living, "_agent_id", "default"))

    @property
    def handlers(self) -> dict[str, Any]:
        return {
            "attachment.get": self.handle_get,
            "attachment.upload": self.handle_upload,
            "attachment.cancel": self.handle_cancel,
        }

    def handle_upload(self, conn_id: str, req_id: str, params: dict) -> dict:
        try:
            parsed = AttachmentUploadParams.model_validate(params)
            person = cm.resolve_user(conn_id)
            session = cm.resolve_session(conn_id, parsed.session_id)
            if not person or not session or self._living is None:
                return build_error(req_id, ErrorCode.UNAUTHORIZED, "请连接当前会话后再上传")
            grant = self.uploads.issue((person, session), parsed.name, parsed.mime_type, parsed.size)
        except ValueError as exc:
            return build_error(req_id, ErrorCode.INVALID_PARAMS, format_error(exc))
        return build_response(req_id, result=grant)

    def handle_cancel(self, conn_id: str, req_id: str, params: dict) -> dict:
        try:
            parsed = AttachmentGetParams.model_validate(params)
        except ValueError as exc:
            return build_error(req_id, ErrorCode.INVALID_PARAMS, format_error(exc))
        person = cm.resolve_user(conn_id)
        if not person:
            return build_error(req_id, ErrorCode.UNAUTHORIZED, "请先认证")
        # The same Person may have switched tabs while the upload was active.
        cancelled = self.uploads.cancel((person, parsed.session_id), parsed.attachment_id)
        return build_response(req_id, result={"cancelled": cancelled})

    def handle_get(self, conn_id: str, req_id: str, params: dict) -> dict:
        try:
            parsed = AttachmentGetParams.model_validate(params)
        except Exception as exc:
            return build_error(req_id, ErrorCode.INVALID_REQUEST, f"参数无效: {format_error(exc)}")
        session_id = cm.resolve_session(conn_id, parsed.session_id)
        if session_id is None:
            return build_error(req_id, ErrorCode.INVALID_PARAMS, "不能读取当前连接之外的会话附件")

        living = self._living
        if living is None:
            return build_error(req_id, ErrorCode.GATEWAY_NOT_READY, "Gateway 未就绪")
        db = getattr(getattr(living, "agent", None), "conversation_db", None)
        if db is None:
            return build_error(req_id, ErrorCode.GATEWAY_NOT_READY, "会话存储未就绪")
        attachment = db.get_attachment_metadata(session_id, parsed.attachment_id)
        if attachment is None:
            return build_error(req_id, ErrorCode.INVALID_PARAMS, "附件不属于该会话或不存在")
        try:
            if params.get("stream") or attachment["size"] > MAX_ATTACHMENT_BYTES:
                path = stored_attachment_path(self.uploads.agent_id, session_id, attachment)
                grant = self.uploads.downloads.issue(
                    path, session_id=session_id, person_id=cm.resolve_user(conn_id) or "",
                    mime_type="application/octet-stream",
                )
                result = public_attachment_metadata([attachment])[0]
                result["download_token"] = grant.token
                return build_response(req_id, result={"attachment": result})
            result = read_stored_attachment(
                getattr(living, "_agent_id", "default"),
                session_id,
                attachment,
            )
        except (AttachmentError, MediaAccessError) as exc:
            return build_error(req_id, ErrorCode.INVALID_PARAMS, str(exc))
        return build_response(req_id, result={"attachment": result})
