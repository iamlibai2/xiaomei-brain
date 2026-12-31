"""WebSocket server — Gateway 对话门。

FastAPI + WebSocket，JSON-RPC 2.0 协议。
所有消息经 MethodRouter → Living，输出经 WSAdapter 推回客户端。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from .connection import ConnectionManager, cm
from .protocol import (
    build_response, build_error, ErrorCode,
)
from .schemas import ReqFrame, format_error
from .server_methods import MethodRouter
from .auth import resolve_auth_mode
from .router import OutputRoute
from .media_access import (
    MediaAccessError,
    iter_media_range,
    media_access_registry,
    parse_byte_range,
)

logger = logging.getLogger(__name__)

_global_config: Any = None
_global_router: Any = None
_method_router: MethodRouter | None = None

app = FastAPI(title="xiaomei-brain Gateway")

PING_TIMEOUT = 30  # 秒


@app.on_event("startup")
async def _capture_loop() -> None:
    from .ws_adapter import WSAdapter
    WSAdapter.set_loop(asyncio.get_running_loop())
    if _method_router:
        uploads = _method_router.uploads
        await asyncio.to_thread(uploads.clean_orphans)

        async def expire_uploads():
            while True:
                await asyncio.sleep(60)
                uploads.purge()

        app.state.upload_cleanup = asyncio.create_task(expire_uploads())


@app.on_event("shutdown")
async def _stop_upload_cleanup() -> None:
    task = getattr(app.state, "upload_cleanup", None)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@app.api_route("/uploads/{attachment_id}", methods=["PUT", "OPTIONS"])
async def upload_file(attachment_id: str, request: Request):
    # Only this endpoint accepts renderer-origin PUTs. The one-use bearer is
    # obtained over the authenticated socket, never through cookies or URLs.
    origin = request.headers.get("origin")
    if origin and origin not in {"null", "file://", "http://localhost:5173"}:
        return Response(status_code=403)
    headers = {"Access-Control-Allow-Origin": origin or "null", "Vary": "Origin",
               "Access-Control-Allow-Methods": "PUT",
               "Access-Control-Allow-Headers": "Authorization, Content-Type",
               "Cache-Control": "no-store"}
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=headers)
    if not _method_router:
        return Response(status_code=503, headers=headers)
    try:
        return JSONResponse(await _method_router.uploads.receive(attachment_id, request), headers=headers)
    except HTTPException as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)


@app.get("/attachments")
async def download_file(request: Request):
    if not _method_router:
        return Response(status_code=503)
    grants = _method_router.uploads.downloads
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return Response(status_code=403)
    try:
        grant = grants.resolve(token)
    except MediaAccessError:
        return Response(status_code=403)
    grants.revoke(token)
    return StreamingResponse(
        iter_media_range(grant.path, 0, grant.size - 1),
        media_type="application/octet-stream",
        headers={"Content-Length": str(grant.size), "Cache-Control": "private, no-store",
                 "Content-Disposition": "attachment"},
    )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "connections": cm.count}


@app.api_route("/media/{token}", methods=["GET", "HEAD"])
async def read_media(token: str, request: Request):
    """Serve one short-lived Agent-authorized media file with Range support."""
    try:
        grant = media_access_registry.resolve(token)
    except MediaAccessError as exc:
        return Response(str(exc), status_code=404)
    try:
        selected = parse_byte_range(request.headers.get("range", ""), grant.size)
    except MediaAccessError as exc:
        return Response(
            str(exc),
            status_code=416,
            headers={"Content-Range": f"bytes */{grant.size}"},
        )

    start, end = selected or (0, grant.size - 1)
    status_code = 206 if selected is not None else 200
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(grant.name)}",
        "Cache-Control": "private, no-store",
        "Access-Control-Allow-Origin": "*",
    }
    if selected is not None:
        headers["Content-Range"] = f"bytes {start}-{end}/{grant.size}"
    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=grant.mime_type, headers=headers)
    return StreamingResponse(
        iter_media_range(grant.path, start, end),
        status_code=status_code,
        media_type=grant.mime_type,
        headers=headers,
    )


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    conn_id = str(uuid.uuid4())
    cm.register(conn_id, ws)
    _peer_registered = False  # connect 成功后设为 True

    async def send_frame(frame: dict) -> None:
        try:
            await ws.send_json(frame)
        except Exception as e:
            logger.debug("WS send_json failed: %s", e)

    try:
        while True:
            try:
                raw = await asyncio.wait_for(ws.receive_json(), timeout=PING_TIMEOUT)
            except asyncio.TimeoutError:
                logger.debug("WS ping 超时: conn=%s", conn_id[:8])
                break
            except Exception:
                break

            msg_type = raw.get("type", "")

            # ping → pong（传输层心跳，非 JSON-RPC）
            if msg_type == "ping":
                await send_frame({"type": "pong"})
                continue

            # JSON-RPC 请求：必须有 jsonrpc + method + id
            if not (raw.get("jsonrpc") == "2.0" and "method" in raw and "id" in raw):
                # 有 jsonrpc 但缺 id → 通知（不需响应），当前忽略
                if raw.get("jsonrpc") == "2.0" and "method" in raw:
                    continue
                await send_frame(build_error(
                    raw.get("id", "?"), ErrorCode.INVALID_REQUEST,
                    f"非 JSON-RPC 请求",
                ))
                continue

            # Pydantic 校验 req 帧
            try:
                req = ReqFrame.model_validate(raw)
            except Exception as e:
                await send_frame(build_error(
                    raw.get("id", "?"), ErrorCode.PARSE_ERROR, format_error(e),
                ))
                continue

            if _method_router:
                res = _method_router.dispatch(conn_id, req.id, req.method, req.params)
                await send_frame(res)

                # connect 只记录待恢复会话，人物认证前不注册输出路由。
                if req.method == "connect" and "result" in res:
                    session_id = res["result"]["session_id"]
                    cm.set_pending_session(conn_id, session_id)

                # Keep the socket and Person identity while moving its reply
                # route to the newly selected conversation.
                if req.method == "session.switch" and "result" in res and _global_router:
                    session_id = str(res["result"]["session_id"])
                    _global_router.remove_peer(conn_id)
                    _global_router.register_peer(
                        peer_type="human", peer_id=conn_id,
                        channel="ws", session_id=session_id,
                        output_type="ws", output_target=session_id,
                    )
                    person_id = cm.get_person_id(conn_id) or ""
                    if person_id and hasattr(_global_router, "note_active_route"):
                        _global_router.note_active_route(
                            person_id,
                            OutputRoute("ws", session_id),
                            session_id,
                        )

                # 人物签名成功后，连接才获得会话和输出路由。
                if (
                    req.method in {
                        "identity.register.complete",
                        "identity.authenticate.complete",
                    }
                    and res.get("result", {}).get("authenticated")
                    and _global_router
                    and not _peer_registered
                ):
                    session_id = cm.get_session_id(conn_id)
                    if not session_id:
                        continue
                    _global_router.register_peer(
                        peer_type="human", peer_id=conn_id,
                        channel="ws", session_id=session_id,
                        output_type="ws", output_target=session_id,
                    )
                    person_id = str(
                        res.get("result", {}).get("person", {}).get("person_id", ""),
                    )
                    if person_id and hasattr(_global_router, "note_active_route"):
                        _global_router.note_active_route(
                            person_id,
                            OutputRoute("ws", session_id),
                            session_id,
                        )
                    _peer_registered = True
            else:
                await send_frame(build_error(
                    req.id, ErrorCode.GATEWAY_NOT_READY, "Gateway 未就绪",
                ))

    except WebSocketDisconnect:
        pass
    finally:
        if _method_router:
            _method_router.drop_session(conn_id)
        if _global_router:
            _global_router.remove_peer(conn_id)
        cm.unregister(conn_id)


def create_app(
    router: Any = None,
    living: Any = None,
    config: Any = None,
) -> FastAPI:
    global _global_router, _global_config, _method_router
    _global_router = router
    _global_config = config
    _method_router = MethodRouter(living=living, config=config)
    media_access_registry.configure(getattr(living, "_agent_id", "default"))

    if router:
        from .ws_adapter import WSAdapter
        ws_adapter = WSAdapter(cm)
        router.register_adapter("ws", ws_adapter)
        embodiment_manager = getattr(living, "_embodiment_manager", None)
        if (
            embodiment_manager is not None
            and embodiment_manager.get("desktop:dynamic") is None
        ):
            embodiment_manager.register_channel("ws", ws_adapter)

    auth_mode = resolve_auth_mode(config)
    logger.info("[Gateway] 对话门已创建 (auth=%s)", auth_mode)
    return app
