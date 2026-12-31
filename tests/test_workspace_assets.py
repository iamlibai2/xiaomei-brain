from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from xiaomei_brain.consciousness.conversation_driver import ConversationDriver
from xiaomei_brain.consciousness.living import LivingMessage
from xiaomei_brain.memory.conversation_db import ConversationDB
from xiaomei_brain.workspaces import WorkspaceService, WorkspaceStore, create_workspace_tools
from xiaomei_brain.workspaces.content_resolver import WorkspaceAssetContentResolver


def _service(tmp_path):
    events = []
    service = WorkspaceService(
        WorkspaceStore(tmp_path / "workspaces.db"),
        publish=lambda name, payload, **metadata: events.append(
            (name, payload, metadata)
        ),
    )
    workspace = service.create(
        name="客户经营",
        purpose="持续经营客户",
        created_by_person_id="person-1",
    )
    service.focus_session(
        workspace.id,
        session_id="session-1",
        person_id="person-1",
        turn_id="turn-focus",
    )
    return service, workspace, events


def _artifact(
    *,
    artifact_id: str = "a" * 32,
    session_id: str = "session-1",
    turn_id: str = "turn-1",
    relative_path: str = "workspace/outputs/quote.docx",
    size: int = 7,
    updated: bool = False,
):
    return {
        "id": artifact_id,
        "session_id": session_id,
        "name": "报价方案.docx",
        "mime_type": (
            "application/vnd.openxmlformats-officedocument."
            "wordprocessingml.document"
        ),
        "size": size,
        "kind": "document",
        "description": "Created by write_document",
        "tool_call_id": "tool-1",
        "turn_id": turn_id,
        "relative_path": relative_path,
        "presented": True,
        "updated": updated,
    }


def test_conversation_artifact_gets_stable_asset_identity_and_revision(tmp_path):
    service, workspace, events = _service(tmp_path)
    original_hash = hashlib.sha256(b"initial").hexdigest()
    first = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(),
        sha256=original_hash,
    )
    duplicate = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(),
        sha256=original_hash,
    )
    changed = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(
            artifact_id="b" * 32,
            session_id="session-2",
            turn_id="turn-2",
            size=8,
            updated=True,
        ),
        sha256=hashlib.sha256(b"revision").hexdigest(),
    )

    assert duplicate.id == first.id
    assert duplicate.revision == 1
    assert changed.id == first.id
    assert changed.revision == 2
    assert changed.source_type == "agent_working_file"
    assert changed.source_session_id == ""
    assert changed.metadata["latest_artifact_id"] == "b" * 32
    assert service.assets.store.is_linked(first.id, workspace.id)
    assert [name for name, _payload, _metadata in events].count(
        "workspace_asset.created"
    ) == 1
    assert [name for name, _payload, _metadata in events].count(
        "workspace_asset.updated"
    ) == 1

    reopened = WorkspaceService(WorkspaceStore(tmp_path / "workspaces.db"))
    restored = reopened.assets.store.get(first.id)
    assert restored is not None
    assert restored.revision == 2
    assert restored.sha256 == hashlib.sha256(b"revision").hexdigest()


def test_same_name_at_different_working_paths_creates_distinct_assets(tmp_path):
    service, workspace, _events = _service(tmp_path)
    first = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(relative_path="workspace/outputs/first/quote.docx"),
        sha256=hashlib.sha256(b"first").hexdigest(),
    )
    second = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(
            artifact_id="b" * 32,
            relative_path="workspace/outputs/second/quote.docx",
        ),
        sha256=hashlib.sha256(b"second").hexdigest(),
    )

    assert second.id != first.id


def test_content_resolver_exposes_managed_working_asset_only_after_person_check(
    tmp_path,
    monkeypatch,
):
    service, workspace, _events = _service(tmp_path)
    artifact = _artifact()
    item = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=artifact,
        sha256=hashlib.sha256(b"document").hexdigest(),
    )
    managed = tmp_path / "quote.docx"
    managed.write_bytes(b"document")
    db = SimpleNamespace(
        get_artifact_metadata=lambda session_id, artifact_id: artifact
        if (session_id, artifact_id) == ("session-1", artifact["id"])
        else None,
    )
    monkeypatch.setattr(
        "xiaomei_brain.gateway.artifacts.managed_artifact_path",
        lambda _agent_id, _artifact: managed,
    )
    resolver = WorkspaceAssetContentResolver(service, db, "test")

    resolved = resolver.resolve(
        item.id,
        person_id="person-1",
        session_id="session-1",
        writable=True,
    )

    assert resolved["workspace_asset_id"] == item.id
    assert resolved["local_path"] == str(managed.resolve())
    assert resolved["managed_artifact_path"] == str(managed.resolve())
    assert resolved["source_artifact"]["artifact_id"] == artifact["id"]
    with pytest.raises(PermissionError):
        resolver.resolve(
            item.id,
            person_id="person-2",
            session_id="session-1",
            workspace_id=workspace.id,
            writable=True,
        )


@pytest.mark.parametrize("reuse_id", [True, False])
def test_frozen_artifact_reads_the_presented_bytes_across_sessions(tmp_path, monkeypatch, reuse_id):
    from xiaomei_brain.gateway import artifacts
    from xiaomei_brain.memory.sources import blob_path

    monkeypatch.setattr(artifacts, "_agent_root", lambda _: tmp_path)
    service, workspace, _events = _service(tmp_path)
    db = ConversationDB(tmp_path / "brain.db")
    core = SimpleNamespace(user_id="person-1", session_id="session-1", turn_id="t1")
    agent = SimpleNamespace(id="demo", conversation_db=db, workspace_service=service,
                            _get_agent=lambda: core)
    tools = {t.name: t for t in create_workspace_tools(agent)}
    resolver = WorkspaceAssetContentResolver(service, db, "demo")
    path = tmp_path / "workspace" / "draft.txt"
    path.parent.mkdir()

    def save(value, previous=None):
        path.write_text(value, encoding="utf-8")
        replacement = {"updated_artifact": {
            "artifact_id": previous["id"], "session_id": previous["session_id"],
            "output_path": str(path),
        }} if previous and reuse_id else {}
        item, = artifacts.discover_tool_artifacts(
            "demo", core.session_id, core.turn_id, "write_document",
            {"path": str(path)}, json.dumps(replacement),
        )
        item["presented"] = previous is None
        db.save_artifact(item["session_id"], item, user_id=core.user_id)
        asset = service.assets.register_artifact(
            workspace.id, person_id=core.user_id, session_id=core.session_id,
            artifact=item, sha256=item["_original_digest"],
        )
        return item, asset

    first, working = save("v1")
    evidence = tools["preserve_workspace_asset_as_evidence"].execute(
        asset_id=working.id, reason="只展示过第一版",
    )["evidence"]
    core.session_id, core.turn_id = "session-2", "t2"
    second, revised = save("v2", first)
    assert revised.id == working.id
    assert (first["id"] == second["id"]) is reuse_id

    def read(key):
        return tools["read_workspace_asset"].execute(asset_id=key, workspace_id=workspace.id)

    def resolve(person="person-1", writable=False):
        return resolver.resolve(evidence["id"], workspace_id=workspace.id,
                                person_id=person, session_id=core.session_id, writable=writable)

    assert read(revised.id)["content"] == "v2"
    assert read(evidence["id"])["content"] == "v1"
    handle = resolve()
    assert Path(handle["local_path"]).read_bytes() == b"v1"
    assert not handle.get("managed_artifact_path")
    with pytest.raises(ValueError):
        resolve(writable=True)
    with pytest.raises(PermissionError):
        resolve(person="person-2")
    ref = evidence["metadata"]["source_file_id"]
    assert ref == db._get_conn().execute(
        "SELECT id FROM source_files WHERE presented=1"
    ).fetchone()[0]
    blob = blob_path(tmp_path, first["_original_digest"])
    assert Path(handle["local_path"]) != blob
    Path(handle["local_path"]).write_bytes(b"xx")
    assert read(evidence["id"])["content"] == "v1"
    handle["_temporary_directory"].cleanup()

    # Simulate an older evidence row with no pinned source. Reading it must
    # not upgrade or rewrite it, nor guess a replacement for a bad pin.
    store = service.assets.store

    def replace_metadata(metadata):
        conn = store._get_conn()
        conn.execute("UPDATE assets SET metadata_json=? WHERE id=?",
                     (json.dumps(metadata), evidence["id"]))
        conn.commit()

    legacy = dict(evidence["metadata"])
    del legacy["source_file_id"]
    replace_metadata(legacy)
    assert read(evidence["id"])["content"] == "v1"
    assert "source_file_id" not in store.get(evidence["id"]).metadata
    replace_metadata(dict(legacy, source_file_id=ref + 1))
    assert "error" in read(evidence["id"])
    replace_metadata(evidence["metadata"])
    blob.write_bytes(b"XX")
    assert "error" in read(evidence["id"])
    with pytest.raises(ValueError):
        resolve()
    db.close()


def test_frozen_spreadsheet_keeps_its_format_and_content(tmp_path):
    from io import BytesIO
    from xiaomei_brain.memory.sources import preserve
    from xiaomei_brain.plugin.registry import PluginRegistry
    from xiaomei_brain.plugins.tools.document_spreadsheet.extractor import SpreadsheetExtractor

    book = pytest.importorskip("openpyxl").Workbook()
    book.active.append(["original", 123])
    stream = BytesIO()
    book.save(stream)
    data = stream.getvalue()
    db = ConversationDB(tmp_path / "brain.db")
    service, workspace, _ = _service(tmp_path)
    artifact = dict(_artifact(size=len(data), relative_path="workspace/sheet.xlsx"),
                    name="sheet.xlsx", mime_type=SpreadsheetExtractor.mime_types[0],
                    _original_digest=preserve(tmp_path, data))
    db.save_artifact("session-1", artifact, user_id="person-1")
    working = service.assets.register_artifact(
        workspace.id, person_id="person-1", session_id="session-1",
        artifact=artifact, sha256=artifact["_original_digest"],
    )
    registry = PluginRegistry()
    registry.register_document_extractor(SpreadsheetExtractor())
    core = SimpleNamespace(user_id="person-1", session_id="session-1", turn_id="t")
    agent = SimpleNamespace(workspace_service=service, conversation_db=db,
                            _registry=registry, _get_agent=lambda: core)
    tools = {t.name: t for t in create_workspace_tools(agent)}
    evidence = tools["preserve_workspace_asset_as_evidence"].execute(
        asset_id=working.id, reason="已审核",
    )["evidence"]
    result = tools["read_workspace_asset"].execute(asset_id=evidence["id"])
    assert "original\t123" in result["document"]["content"]
    db.close()


def test_freeze_requires_verified_original_and_pins_exact_save(tmp_path):
    from xiaomei_brain.memory.sources import preserve

    service, workspace, _events = _service(tmp_path)
    db = ConversationDB(tmp_path / "brain.db")
    data = b"signed"
    artifact = _artifact(size=len(data))
    digest = hashlib.sha256(data).hexdigest()
    working = service.assets.register_artifact(
        workspace.id, person_id="person-1", session_id="session-1",
        artifact=artifact, sha256=digest,
    )

    def freeze():
        return service.assets.preserve_as_evidence(
            workspace.id, working.id, person_id="person-1", reason="核对",
            session_id="session-1", turn_id="freeze", conversation_db=db,
        )

    with pytest.raises(ValueError):
        freeze()
    assert len(service.assets.store.list_for_workspace(workspace.id)) == 1
    artifact["_original_digest"] = preserve(tmp_path, data)
    db.save_artifact("session-1", artifact, user_id="person-1")
    db.save_artifact("session-1", artifact, user_id="person-1")
    evidence = freeze()
    assert evidence.metadata["source_file_id"] == db._get_conn().execute(
        "SELECT max(id) FROM source_files"
    ).fetchone()[0]
    conn = service.assets.store._get_conn()
    conn.execute("UPDATE assets SET metadata_json=json_remove(metadata_json,'$.source_file_id') "
                 "WHERE id=?", (evidence.id,))
    conn.commit()
    with pytest.raises(ValueError, match="无法唯一核实"):
        WorkspaceAssetContentResolver(service, db, "demo").resolve(
            evidence.id, person_id="person-1", session_id="session-1",
        )
    db.close()


def test_evidence_freezes_one_working_revision_without_overwrite(tmp_path):
    from xiaomei_brain.memory.sources import preserve

    service, workspace, _events = _service(tmp_path)
    db = ConversationDB(tmp_path / "brain.db")
    artifact = _artifact(size=len(b"signed-v1"))
    artifact["_original_digest"] = preserve(tmp_path, b"signed-v1")
    db.save_artifact("session-1", artifact, user_id="person-1")
    working = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=artifact,
        sha256=hashlib.sha256(b"signed-v1").hexdigest(),
    )
    evidence = service.assets.preserve_as_evidence(
        workspace.id,
        working.id,
        person_id="person-1",
        reason="报价已发送给客户",
        session_id="session-1",
        turn_id="turn-evidence",
        conversation_db=db,
    )
    duplicate = service.assets.preserve_as_evidence(
        workspace.id,
        working.id,
        person_id="person-1",
        reason="重复请求不应改写原因",
        session_id="session-1",
        turn_id="turn-duplicate",
        conversation_db=db,
    )
    service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(
            artifact_id="b" * 32,
            turn_id="turn-2",
            size=9,
            updated=True,
        ),
        sha256=hashlib.sha256(b"working-v2").hexdigest(),
    )

    assert evidence.id == duplicate.id
    assert evidence.nature == "evidence"
    assert evidence.revision == 1
    assert evidence.sha256 == hashlib.sha256(b"signed-v1").hexdigest()
    assert evidence.metadata["reason"] == "报价已发送给客户"
    _item, source_kind, source_session, source_id = (
        service.assets.content_reference(
            evidence.id,
            workspace.id,
            person_id="person-1",
        )
    )
    assert source_kind == "artifact_snapshot"
    assert source_session == "session-1"
    assert source_id == "a" * 32
    assert service.assets.store.has_link(
        evidence.id,
        workspace.id,
        entity_type="asset",
        entity_id=working.id,
        relation="evidence_of",
    )
    db.close()


def test_workspace_asset_snapshot_and_tool_respect_person_boundary(tmp_path):
    service, workspace, _events = _service(tmp_path)
    asset = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(),
        sha256=hashlib.sha256(b"initial").hexdigest(),
    )
    snapshot = service.snapshot(workspace, include_business=True)
    assert snapshot["business"]["assets"][0]["id"] == asset.id
    assert "relative_path" not in snapshot["business"]["assets"][0]

    core = SimpleNamespace(
        user_id="person-1", session_id="session-1", turn_id="turn-2",
    )
    agent = SimpleNamespace(workspace_service=service, _get_agent=lambda: core)
    tools = {tool.name: tool for tool in create_workspace_tools(agent)}
    listed = tools["list_workspace_assets"].execute()
    assert listed["assets"][0]["id"] == asset.id

    with pytest.raises(PermissionError, match="current Person"):
        service.assets.register_artifact(
            workspace.id,
            person_id="person-2",
            session_id="session-2",
            artifact={**_artifact(), "session_id": "session-2"},
            sha256=hashlib.sha256(b"other").hexdigest(),
        )


def test_asset_reference_requires_workspace_link_and_returns_latest_artifact(tmp_path):
    service, workspace, _events = _service(tmp_path)
    asset = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(),
        sha256=hashlib.sha256(b"initial").hexdigest(),
    )

    item, source_kind, source_session_id, artifact_id = (
        service.assets.content_reference(
            asset.id,
            workspace.id,
            person_id="person-1",
        )
    )

    assert item.id == asset.id
    assert source_kind == "artifact"
    assert source_session_id == "session-1"
    assert artifact_id == "a" * 32
    with pytest.raises(PermissionError, match="current Person"):
        service.assets.content_reference(
            asset.id,
            workspace.id,
            person_id="person-2",
        )


def test_conversation_attachment_becomes_readable_asset_reference(tmp_path):
    service, workspace, _events = _service(tmp_path)
    asset = service.assets.register_attachment(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        attachment={
            "id": "attachment-1",
            "name": "customers.csv",
            "kind": "document",
            "mime_type": "text/csv",
            "size": 12,
        },
        sha256=hashlib.sha256(b"name,revenue").hexdigest(),
    )

    item, source_kind, session_id, attachment_id = (
        service.assets.content_reference(
            asset.id,
            workspace.id,
            person_id="person-1",
        )
    )
    assert item.id == asset.id
    assert source_kind == "attachment"
    assert session_id == "session-1"
    assert attachment_id == "attachment-1"


def test_driver_registers_message_attachment_in_focused_workspace(tmp_path):
    service, workspace, _events = _service(tmp_path)
    source = tmp_path / "customers.csv"
    source.write_text("name,revenue\nAcme,100", encoding="utf-8")
    attachment = {
        "id": "attachment-1",
        "name": "customers.csv",
        "kind": "document",
        "mime_type": "text/csv",
        "size": source.stat().st_size,
        "local_path": str(source),
    }
    driver = ConversationDriver.__new__(ConversationDriver)
    driver._parent = SimpleNamespace(
        agent=SimpleNamespace(workspace_service=service),
    )

    message = LivingMessage(
        content="导入客户",
        user_id="person-1",
        session_id="session-1",
        attachments=[attachment],
    )
    asset_ids = driver._register_message_assets(message)
    observation_id = driver._register_message_observation(message, asset_ids)

    assets = service.assets.store.list_for_workspace(workspace.id)
    assert len(assets) == 1
    assert assets[0].source_type == "conversation_attachment"
    assert attachment["workspace_asset_id"] == assets[0].id
    observation = service.business.store.get_observation(observation_id)
    assert observation is not None
    assert observation.content == "导入客户"
    assert observation.asset_id == assets[0].id
    assert observation.attributes["attachment_asset_ids"] == [assets[0].id]
    assert service.assets.store.has_link(
        assets[0].id,
        workspace.id,
        entity_type="observation",
        entity_id=observation.id,
        relation="observed_with",
    )


def test_driver_reuses_asset_when_existing_artifact_is_referenced(tmp_path):
    service, workspace, _events = _service(tmp_path)
    asset = service.assets.register_artifact(
        workspace.id,
        person_id="person-1",
        session_id="session-1",
        artifact=_artifact(),
        sha256=hashlib.sha256(b"initial").hexdigest(),
    )
    attachment = {
        "id": "prepared-artifact",
        "name": "报价方案.docx",
        "kind": "document",
        "source_artifact": {
            "artifact_id": "a" * 32,
            "session_id": "session-1",
            "workspace_asset_id": asset.id,
        },
    }
    driver = ConversationDriver.__new__(ConversationDriver)
    driver._parent = SimpleNamespace(
        agent=SimpleNamespace(workspace_service=service),
    )

    driver._register_message_assets(LivingMessage(
        content="继续修改",
        user_id="person-1",
        session_id="session-1",
        attachments=[attachment],
    ))

    assets = service.assets.store.list_for_workspace(workspace.id)
    assert [item.id for item in assets] == [asset.id]
    assert attachment["workspace_asset_id"] == asset.id


def test_channel_message_becomes_idempotent_observation_with_real_origin(tmp_path):
    service, workspace, _events = _service(tmp_path)
    db = ConversationDB(tmp_path / "brain.db")
    message_id = db.log(
        session_id="session-1",
        role="user",
        content="客户确认接受报价",
        user_id="person-1",
        metadata={
            "channel": "feishu",
            "external_message_id": "om_123",
            "external_timestamp": 1_786_000_000_000,
            "external_subject": "oc_customer_group",
        },
    )
    driver = ConversationDriver.__new__(ConversationDriver)
    driver._parent = SimpleNamespace(
        agent=SimpleNamespace(
            workspace_service=service,
            conversation_db=db,
        ),
    )
    message = LivingMessage(
        content="客户确认接受报价",
        user_id="person-1",
        session_id="session-1",
        turn_id="turn-channel",
        message_id=message_id,
    )

    first_id = driver._register_message_observation(message, [])
    duplicate_id = driver._register_message_observation(message, [])

    assert duplicate_id == first_id
    sources = service.business.store.list_data_sources(workspace.id)
    assert len(sources) == 1
    assert sources[0].kind == "channel"
    assert sources[0].locator == "channel:feishu:session:session-1"
    observations = service.business.store.list_observations(workspace.id)
    assert len(observations) == 1
    assert observations[0].external_ref == "external:om_123"
    assert observations[0].occurred_at == 1_786_000_000
    assert observations[0].attributes["external_subject"] == "oc_customer_group"
    db.close()


def test_asset_schema_upgrade_requests_backup_for_existing_workspace(tmp_path):
    service, workspace, _events = _service(tmp_path)
    conn = service.assets.store._get_conn()
    conn.executescript("""
        DROP TABLE asset_links;
        DROP TABLE assets;
        DELETE FROM schema_versions WHERE component = 'workspace_assets';
    """)
    conn.commit()
    service.assets.store.close()

    backups = []
    reopened = WorkspaceService(
        WorkspaceStore(tmp_path / "workspaces.db"),
        before_business_migration=lambda: backups.append("backup"),
    )

    assert backups == ["backup"]
    assert reopened.assets.store.list_for_workspace(workspace.id) == []
