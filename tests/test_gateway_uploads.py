"""Desktop upload path: real HTTP handlers + authenticated RPCs, no external services."""
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from xiaomei_brain.gateway import server
from xiaomei_brain.gateway.attachments import append_text_attachments, public_attachment_metadata
from xiaomei_brain.gateway.connection import cm
from xiaomei_brain.gateway.server_methods import MethodRouter
from xiaomei_brain.gateway.ws_adapter import WSAdapter
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.memory.sources import blob_path


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(WSAdapter, "_loop", None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    root = tmp_path / ".xiaomei-brain" / "test"
    root.mkdir(parents=True)
    db = ConversationDB(root / "brain.db")
    received = []

    def receive(text, **kw):
        received.append(kw["attachments"])
        metadata = public_attachment_metadata(kw["attachments"])
        for public, item in zip(metadata, kw["attachments"]):
            public["_original_digest"] = item["_original_digest"]
        mid = db.log(kw["session_id"], "user", text, user_id=kw["user_id"],
                     metadata={"attachments": metadata, "status": "interrupted"})
        return SimpleNamespace(turn_id="turn", message_id=mid)

    living = SimpleNamespace(_agent_id="test", agent=SimpleNamespace(conversation_db=db), put_message=receive)
    router = MethodRouter(living=living)
    for conn, person, session in [("alice", "A", "s"), ("bob", "B", "s"), ("other", "A", "x")]:
        router._auth_sessions.add(conn)
        monkeypatch.setitem(cm.conn_to_session, conn, session)
        monkeypatch.setitem(cm.conn_to_user, conn, person)
    monkeypatch.setattr(server, "_method_router", router)
    with TestClient(server.app) as client:
        yield SimpleNamespace(client=client, router=router, grant=router.uploads, root=root,
                              received=received, db=db, living=living)
    db.close()


def rpc(g, method, conn="alice", **params):
    params.setdefault("session_id", "x" if conn == "other" else "s")
    return g.router.dispatch(conn, "rpc", method, params)


def issue(g, size, name="发货单.pdf", mime="application/pdf"):
    grant = rpc(g, "attachment.upload", name=name, mime_type=mime, size=size)["result"]
    return grant["attachment_id"], {"Authorization": "Bearer " + grant["token"], "Origin": "null"}


def send(g, ids, conn="alice", req="req"):
    return rpc(g, "chat.send", conn, client_request_id=req, content="核对一下", attachment_refs=ids)


def test_large_upload_commit_retry_and_open(gateway):
    g = gateway
    data = b"test" * (5 * 1024 * 1024)
    ident, headers = issue(g, len(data))
    url = "/uploads/" + ident
    assert g.client.options(url, headers={"Origin": "null"}).status_code == 204
    assert g.client.put(url, content=data, headers=headers).json()["attachment"]["id"] == ident
    assert not (g.root / "workspace").exists()
    assert not (g.root / "sources").exists()
    assert "error" in send(g, [ident], "other")
    assert "error" in send(g, [ident], "bob")
    assert "error" in send(g, [ident, ident])
    result = send(g, [ident])["result"]
    assert result["accepted"] and send(g, [ident])["result"]["duplicate"]
    assert ident not in g.grant.pending and len(g.received) == 1
    item = g.received[0][0]
    original = blob_path(g.root, sha256(data).hexdigest())
    assert original.read_bytes() == data == Path(item["local_path"]).read_bytes()
    download = rpc(g, "attachment.get", attachment_id=ident, stream=True)["result"]["attachment"]
    assert "data_base64" not in download
    url = "/attachments"
    auth = {"Authorization": "Bearer " + download["download_token"]}
    assert g.client.get(url, headers=auth).content == data
    assert g.client.get(url, headers=auth).status_code == 403
    retry = rpc(g, "chat.retry", message_id=result["message_id"], client_request_id="retry")
    assert retry["result"]["accepted"]
    assert g.received[-1][0]["id"] == ident
    Path(item["local_path"]).write_bytes(b"changed")
    assert original.read_bytes() == data


def test_upload_boundaries_and_20_attachments_in_order(gateway):
    g = gateway
    for name, mime, mb in [("文档.pdf", "application/pdf", 50), ("视频.mp4", "video/mp4", 200)]:
        ident, _ = issue(g, mb * 1024**2, name, mime)
        assert "error" in rpc(g, "attachment.upload", name=name, mime_type=mime, size=mb * 1024**2 + 1)
        assert rpc(g, "attachment.cancel", attachment_id=ident)["result"]["cancelled"]
    assert "error" in rpc(g, "attachment.upload", name="x.exe", mime_type="video/mp4", size=10)
    ids = []
    for number in range(20):
        ident, headers = issue(g, 3, f"{number}.pdf")
        assert g.client.put("/uploads/" + ident, content=b"abc", headers=headers).is_success
        ids.append(ident)
    assert "error" in send(g, ids + ["extra"])
    assert send(g, ids[::-1])["result"]["accepted"]
    assert [item["id"] for item in g.received[0]] == ids[::-1]
    assert not list(g.grant.directory.iterdir())


def test_one_use_cancel_expiration_and_invalid_size(gateway):
    g = gateway
    ident, headers = issue(g, 3)
    url = "/uploads/" + ident
    assert g.client.put(url, content=b"abc").status_code == 403
    assert "error" in send(g, [ident])
    assert g.client.put(url, content=b"ab", headers=headers).status_code == 400
    assert not g.grant.pending
    ident, headers = issue(g, 3)
    url = "/uploads/" + ident
    assert g.client.put(url, content=b"abc", headers=headers).is_success
    assert g.client.put(url, content=b"abc", headers=headers).status_code == 403
    assert not rpc(g, "attachment.cancel", "bob", attachment_id=ident)["result"]["cancelled"]
    assert rpc(g, "attachment.cancel", attachment_id=ident)["result"]["cancelled"]
    assert "error" in send(g, [ident])
    ident, headers = issue(g, 2)
    assert g.client.put("/uploads/" + ident, content=b"ab", headers=headers).is_success
    g.grant.pending[ident].expires = 0
    g.grant.purge()
    assert not g.grant.pending and not list(g.grant.directory.iterdir())


def test_unparsed_original_is_archived_and_addressable(gateway):
    g = gateway
    data = b"\xff\x00\x80"
    ident, headers = issue(g, len(data), "原始图纸.dwg", "application/octet-stream")
    assert g.client.put("/uploads/" + ident, content=data, headers=headers).is_success
    assert send(g, [ident])["result"]["accepted"]
    item = g.received[0][0]
    assert item["kind"] == "file"
    context = append_text_attachments("收到", [item])
    assert "read_document" not in context and item["managed_artifact_relative_path"] in context
    assert blob_path(g.root, sha256(data).hexdigest()).read_bytes() == data
    assert rpc(g, "attachment.get", attachment_id=ident, stream=True)["result"]["attachment"]["download_token"]
    assert send(g, [ident], req="again")["result"]["accepted"]
    assert g.received[-1][0]["managed_artifact_relative_path"] == item["managed_artifact_relative_path"]


def test_reject_then_send_and_text_preview(gateway, monkeypatch):
    g = gateway
    data = ("发货单" * 9000).encode()
    ident, headers = issue(g, len(data), "data.csv", "text/plain")
    assert g.client.put("/uploads/" + ident, content=data, headers=headers).is_success
    reject = SimpleNamespace(accept=lambda _: SimpleNamespace(reason="busy"))
    with monkeypatch.context() as mp:
        mp.setattr(g.living, "_gateway_inbound", reject, raising=False)
        assert not send(g, [ident])["result"]["accepted"]
    assert g.grant.pending[ident].temp.is_file()
    assert not blob_path(g.root, sha256(data).hexdigest()).exists()
    assert send(g, [ident])["result"]["accepted"]
    item = g.received[0][0]
    assert len(item["text_content"]) < 17000 and "workspace_path" in item["text_content"]
    assert (g.root / "workspace" / item["managed_artifact_relative_path"]).read_bytes() == data
