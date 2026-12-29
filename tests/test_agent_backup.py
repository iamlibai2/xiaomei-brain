from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from xiaomei_brain.backup import AgentBackupService
from xiaomei_brain.memory.sources import blob_path, preserve, root_for, verified_bytes


def _database(path, value: str):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE state (value TEXT NOT NULL)")
    conn.execute("INSERT INTO state VALUES (?)", (value,))
    conn.commit()
    conn.close()


def test_agent_backup_creates_consistent_sqlite_snapshot(tmp_path):
    brain = tmp_path / "brain.db"
    workspace = tmp_path / "workspaces" / "workspaces.db"
    workspace.parent.mkdir()
    _database(brain, "brain")
    _database(workspace, "workspace")

    service = AgentBackupService(
        tmp_path, [brain, workspace], clock=lambda: 100.0,
    )
    snapshot = service.backup_now(reason="test")

    assert snapshot.databases == ("brain.db", "workspaces.db")
    for name, expected in (("brain.db", "brain"), ("workspaces.db", "workspace")):
        conn = sqlite3.connect(snapshot.path / name)
        assert conn.execute("SELECT value FROM state").fetchone()[0] == expected
        conn.close()


def test_agent_backup_skips_recent_snapshot_and_prunes_old_ones(tmp_path):
    brain = tmp_path / "brain.db"
    _database(brain, "brain")
    times = iter((100.0, 110.0, 200.0, 300.0))
    service = AgentBackupService(
        tmp_path, [brain], retention=2, clock=lambda: next(times),
    )

    first = service.backup_if_due(max_age_seconds=50)
    assert first is not None
    assert service.backup_if_due(max_age_seconds=50) is None
    service.backup_now(reason="second")
    service.backup_now(reason="third")

    snapshots = list((tmp_path / "backups").glob("snapshot-*"))
    assert len(snapshots) == 2


def test_backup_reads_agent_originals_and_snapshot_is_self_contained(tmp_path):
    memory = tmp_path / "memory"
    brain = memory / "brain.db"
    workspace = memory / "workspaces" / "workspaces.db"
    workspace.parent.mkdir(parents=True)
    _database(brain, "brain")
    _database(workspace, "workspace")
    data = b"archived document"
    digest = preserve(tmp_path, data)
    with closing(sqlite3.connect(brain)) as conn:
        conn.execute("CREATE TABLE source_files (digest TEXT, size INTEGER)")
        conn.execute("INSERT INTO source_files VALUES (?, ?)", (digest, len(data)))
        conn.commit()

    service = AgentBackupService(memory, [brain, workspace])
    snapshot = service.backup_if_due()
    assert snapshot.path.parent == memory / "backups"
    assert snapshot.databases == ("brain.db", "workspaces.db")
    manifest = json.loads((snapshot.path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["original_files"] == 1
    blob_path(tmp_path, digest).unlink()
    saved_db = snapshot.path / "brain.db"
    with closing(sqlite3.connect(saved_db)) as conn:
        saved_digest, size = conn.execute("SELECT digest, size FROM source_files").fetchone()
    assert verified_bytes(root_for(saved_db), saved_digest, size) == data


def test_failed_scheduled_backup_waits_an_hour_and_keeps_last_snapshot(tmp_path):
    brain = tmp_path / "brain.db"
    _database(brain, "brain")
    now = 100.0
    service = AgentBackupService(tmp_path, [brain], clock=lambda: now)
    previous = service.backup_if_due()
    marker = tmp_path / "backups" / "latest.json"
    data = b"missing document"
    digest = preserve(tmp_path, data)
    with closing(sqlite3.connect(brain)) as conn:
        conn.execute("CREATE TABLE source_files (digest TEXT, size INTEGER)")
        conn.execute("INSERT INTO source_files VALUES (?, ?)", (digest, len(data)))
        conn.commit()
    blob_path(tmp_path, digest).unlink()
    now += 24 * 3600
    with pytest.raises(FileNotFoundError):
        service.backup_if_due()
    assert service.backup_if_due() is None
    assert json.loads(marker.read_text(encoding="utf-8"))["snapshot"] == previous.path.name
    assert list(marker.parent.glob("snapshot-*")) == [previous.path]
    preserve(tmp_path, data)
    now += 3599
    assert service.backup_if_due() is None
    now += 1
    assert service.backup_if_due() is not None
