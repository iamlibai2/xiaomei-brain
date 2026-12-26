"""Recover private owners on a separate SQLite copy; never change the source.

Run: python scripts/migrate_memory_scopes.py PATH_TO_BRAIN_DB [--output NEW_DB]
Without --output all changes are rehearsed in memory. Use a stopped Agent before
exporting. The copy does not include LanceDB: use a fresh index directory when
deploying it. Never put it beside the live Agent's existing index.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def recover(conn: sqlite3.Connection) -> dict[str, int]:
    """Require every evidence link to resolve to the same bound conversation."""
    stats = Counter()
    if not _columns(conn, "conversation_sessions") or not _columns(conn, "memory_evidence_links"):
        return {"missing_evidence_tables": 1}
    evidence = defaultdict(list)
    for layer, mid, kind, ref in conn.execute(
        "SELECT memory_layer, memory_id, evidence_type, evidence_id FROM memory_evidence_links"
    ):
        evidence[layer, mid].append((kind, ref))

    def resolve_message(ref):
        row = conn.execute(
            """SELECT m.user_id, s.scope_type, s.scope_id
               FROM messages m JOIN conversation_sessions s ON s.session_id = m.session_id
               WHERE m.id = ? AND m.role IN ('user','assistant')""", (ref,),
        ).fetchone()
        if row:
            speaker, kind, owner = row
            if not owner or owner in ("global", "system", "world:world"):
                return None
            if kind == "person" and speaker == owner and not owner.startswith(("conversation:", "workspace:")):
                return owner
            if kind == "conversation":
                return "conversation:" + owner
        return None

    recovered_short = {}

    def resolve(layer, mid):
        owners = set()
        for kind, ref in evidence[layer, mid]:
            if kind == "message":
                owner = resolve_message(ref)
            elif layer == "long_term" and kind == "short_term_memory":
                owner = recovered_short.get(ref)
            else:
                owner = None
            if not owner:
                return None
            owners.add(owner)
        return owners.pop() if len(owners) == 1 else None

    verified = "scope_verified" in _columns(conn, "memories0")
    flag = "scope_verified" if verified else "0"
    for mid, kind, old, trusted in conn.execute(
        f"SELECT id, scope_type, scope_id, {flag} FROM memories0"
    ).fetchall():
        if kind == "session" or trusted and kind != "person":
            continue
        owner = resolve("short_term", mid)
        if kind == "person" and old not in ("global", "system", ""):
            if old == owner:
                recovered_short[str(mid)] = owner
            elif evidence["short_term", mid]:
                stats["short_conflict"] += 1
            continue
        if not owner:
            stats["short_unresolved"] += 1
            continue
        recovered_short[str(mid)] = owner
        extra = ", scope_verified=1" if verified else ""
        conn.execute(
            f"UPDATE memories0 SET scope_type='person', scope_id=?, person_id=?{extra} WHERE id=?",
            (owner, owner, mid),
        )
        stats["short_recovered"] += 1

    scoped = "scope_type" in _columns(conn, "memories")
    if scoped:
        query = "SELECT id FROM memories WHERE scope_type='agent' AND scope_id='global'"
    else:
        query = "SELECT id FROM memories WHERE user_id IN ('global', 'system', '')"
    for (mid,) in conn.execute(query).fetchall():
        owner = resolve("long_term", mid)
        if not owner:
            stats["long_unresolved"] += 1
            continue
        if scoped:
            conn.execute(
                "UPDATE memories SET scope_type='person', scope_id=?, user_id=? WHERE id=?",
                (owner, owner, mid),
            )
        else:
            conn.execute("UPDATE memories SET user_id=? WHERE id=?", (owner, mid))
        stats["long_recovered"] += 1
    return dict(stats)


def migrate(source: Path, output: Path | None = None) -> dict[str, int]:
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(":memory:")) as copy:
        with closing(sqlite3.connect(uri, uri=True)) as original:
            original.backup(copy)
        with copy:
            report = recover(copy)
        if output is not None:
            if report.get("missing_evidence_tables"):
                raise ValueError("missing evidence tables; no copy created")
            # Reserve exclusively: even an accidentally supplied original path is safe.
            output.touch(exist_ok=False)
            with closing(sqlite3.connect(output)) as destination:
                copy.backup(destination)
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, help="New offline copy; no file by default")
    args = parser.parse_args()
    stats = migrate(args.source, args.output)
    print(json.dumps({"dry_run": args.output is None, **stats}, sort_keys=True))
