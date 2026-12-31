"""Single-use upload grants. Staged files are not messages or memory sources."""
from __future__ import annotations

import asyncio
import codecs
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import secrets
import time

from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect

from .attachments import (
    AttachmentError, DOCUMENT_TYPES, FILE_EXTENSIONS, IMAGE_MIMES, TEXT_EXTENSIONS, VIDEO_MIMES,
    UPLOAD_BYTES, UPLOAD_VIDEO_BYTES, UPLOAD_VIDEO_TOTAL_BYTES,
    _agent_root, _stored_attachment_path, prepared_file,
)
from ..memory.sources import blob_path
from .media_access import MediaAccessRegistry

logger = logging.getLogger(__name__)
TTL = 3600
CHUNK = 256 * 1024


@dataclass
class Upload:
    owner: tuple[str, str]
    info: dict
    suffix: str
    token: str
    temp: Path
    expires: float
    digest: str = ""
    writing: bool = False

    @property
    def original(self) -> Path:
        return self.temp.with_suffix(".original")

    def discard(self) -> None:
        for path in (self.temp, self.original):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove staged attachment %s", path.name)


class Uploads:
    """One registry per Gateway. State transitions run on the Gateway event loop."""

    def __init__(self, agent_id: str):
        self.agent_id = agent_id
        self.downloads = MediaAccessRegistry(ttl_seconds=300, attachments=True)
        self.downloads.configure(agent_id)
        self.pending: dict[str, Upload] = {}

    @property
    def directory(self) -> Path:
        root = _agent_root(self.agent_id)
        directory = root / "uploads" / "pending"
        if directory.resolve() != root.resolve() / "uploads" / "pending":
            raise AttachmentError("上传暂存位置无效")
        return directory

    def issue(self, owner: tuple[str, str], name: str, mime: str, size: int) -> dict:
        if not name.strip() or any(c in name for c in "/\\:\0\r\n") or name in {".", ".."}:
            raise AttachmentError("附件名无效")
        ext = Path(name).suffix.lower()
        mime = mime.lower().split(";")[0].strip()
        normalized = {".jpeg": ".jpg", ".m4v": ".mp4", ".mpg": ".mpeg"}.get(ext, ext)
        if mime in IMAGE_MIMES and normalized == IMAGE_MIMES[mime]:
            kind, suffix = "image", IMAGE_MIMES[mime]
        elif mime in VIDEO_MIMES and normalized == VIDEO_MIMES[mime]:
            kind, suffix = "video", VIDEO_MIMES[mime]
        elif ext in DOCUMENT_TYPES and mime in {DOCUMENT_TYPES[ext], "application/octet-stream"}:
            kind, suffix = "document", ext
        elif ext in TEXT_EXTENSIONS:
            kind, suffix, mime = "text", ext, "text/plain"
        elif ext in FILE_EXTENSIONS:
            kind, suffix, mime = "file", ext, "application/octet-stream"
        else:
            raise AttachmentError("暂不支持该附件类型")
        limit = UPLOAD_VIDEO_BYTES if kind == "video" else UPLOAD_BYTES
        if not 0 < size <= limit:
            raise AttachmentError(f"附件大小应在 1 字节到 {limit // 1048576} MB 之间")
        self.purge()
        owned = [u for u in self.pending.values() if u.owner[0] == owner[0]]
        if len(owned) >= 60 or sum(u.info["size"] for u in owned) + size > 2 * UPLOAD_VIDEO_TOTAL_BYTES:
            raise AttachmentError("等待发送的附件过多，请先发送或移除附件")
        ident = "up_" + secrets.token_hex(16)
        item = Upload(owner, dict(id=ident, name=name, mime_type=mime, size=size, kind=kind),
                      suffix, secrets.token_urlsafe(32), self.directory / f"{ident}.part",
                      time.monotonic() + TTL)
        self.pending[ident] = item
        return {"attachment_id": ident, "token": item.token, "expires_in": TTL}

    def cancel(self, owner: tuple[str, str], ident: str) -> bool:
        item = self.pending.get(ident)
        if not item or item.owner != owner:
            return False
        del self.pending[ident]
        if not item.writing:
            item.discard()
        return True

    def purge(self) -> None:
        now = time.monotonic()
        for ident, item in list(self.pending.items()):
            if item.expires <= now:
                self.cancel(item.owner, ident)

    def clean_orphans(self) -> None:
        """After a restart, old grants cannot be redeemed."""
        import re
        try:
            directory = self.directory
            if directory.is_dir():
                for p in directory.iterdir():
                    if re.fullmatch(r"up_[0-9a-f]{32}\.(part|original)", p.name) and p.is_file():
                        p.unlink(missing_ok=True)
        except (AttachmentError, OSError):
            logger.warning("Unable to clean up staged uploads", exc_info=True)

    async def receive(self, ident: str, request: Request) -> dict:
        item = self.pending.get(ident)
        if (not item or item.expires <= time.monotonic() or item.writing or item.digest
                or not secrets.compare_digest(request.headers.get("authorization", "").encode(),
                                              f"Bearer {item.token}".encode())):
            raise HTTPException(403, "上传许可无效或已过期")
        item.writing = True
        ok = False
        try:
            size = item.info["size"]
            if request.headers.get("content-length", str(size)) != str(size):
                raise HTTPException(400, "附件大小与声明不一致")
            item.temp.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            decoder = codecs.getincrementaldecoder("utf-8-sig")() if item.info["kind"] == "text" else None
            written = 0
            # Write two independent copies; a later edit of the workspace file
            # must never alter the evidence. The WS commit only moves files.
            with item.temp.open("xb") as work, item.original.open("xb") as original:
                def write(chunk):
                    if decoder:
                        decoder.decode(chunk)
                    digest.update(chunk)
                    work.write(chunk)
                    original.write(chunk)

                async with asyncio.timeout(TTL):
                    async for data in request.stream():
                        written += len(data)
                        if written > size:
                            raise HTTPException(413, "附件超过声明大小")
                        for offset in range(0, len(data), CHUNK):
                            if ident not in self.pending:
                                raise HTTPException(409, "上传已取消")
                            await asyncio.to_thread(write, data[offset:offset + CHUNK])
            if decoder:
                decoder.decode(b"", final=True)
            if written != size or ident not in self.pending:
                raise HTTPException(400, "上传已取消或大小不一致")
            item.digest = digest.hexdigest()
            item.expires = time.monotonic() + TTL
            ok = True
            return {"attachment": item.info, "sha256": item.digest, "expires_in": TTL}
        except (UnicodeDecodeError, ClientDisconnect, TimeoutError) as exc:
            raise HTTPException(400, "上传中断或文本不是 UTF-8 编码") from exc
        except OSError as exc:
            raise HTTPException(507, "无法写入附件，请检查磁盘空间") from exc
        finally:
            item.writing = False
            if not ok:
                self.pending.pop(ident, None)
                item.discard()

    def claim(self, owner: tuple[str, str], ident: str, claimed: list) -> dict:
        item = self.pending.get(ident)
        if not item or item.owner != owner or item.expires <= time.monotonic() or not item.digest:
            raise AttachmentError("上传不存在、未完成或已过期，请重新上传")
        root = _agent_root(self.agent_id)
        path = _stored_attachment_path(self.agent_id, owner[1], ident, item.suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() or path.resolve() != root.resolve() / path.relative_to(root):
            raise AttachmentError("附件保存位置无效")
        blob = blob_path(root, item.digest)
        blob.parent.mkdir(parents=True, exist_ok=True)
        # All files live on the same Agent volume. Renaming the staged copies
        # avoids blocking chat.abort or other WebSocket traffic on a large copy.
        os.replace(item.temp, path)
        claimed.append((item, path, blob, not blob.exists()))
        if claimed[-1][3]:
            os.replace(item.original, blob)
        return prepared_file(item.info, path, item.digest)

    def finish(self, claimed: list, accepted: bool) -> None:
        for item, path, blob, created in reversed(claimed):
            if accepted:
                self.pending.pop(item.info["id"], None)
                item.discard()
            else:
                if created and blob.exists():
                    os.replace(blob, item.original)
                os.replace(path, item.temp)
