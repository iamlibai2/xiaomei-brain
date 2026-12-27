"""Review old immediate memories linked only to intermediate tool calls.

python scripts/repair_memory_evidence.py PATH_TO_BRAIN_DB [--source 42=person]
[--source 43=artifact:ID] [--output NEW_DB]

Only reviewed short-term IDs can change, always in a copy. Stop the Agent
before exporting. Never infer a person's confirmation from a related file.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from xiaomei_brain.memory.conversation_db import ConversationDB


def _candidates(conn):
    # Only single-formation memories with a single bound session and turn.
    return conn.execute("""
        SELECT m.id, m.scope_id, m.session_id, m.consolidated_memory_id AS promoted,
               MIN(CASE WHEN json_valid(msg.metadata)
                        THEN json_extract(msg.metadata,'$.turn_id') END) AS turn_id
        FROM memories0 m
        JOIN memory_evidence_links e ON e.memory_layer='short_term' AND e.memory_id=m.id
        JOIN conversation_sessions s ON s.session_id=m.session_id
        LEFT JOIN messages msg ON e.evidence_type='message' AND msg.id=e.evidence_id
                              AND CAST(msg.id AS TEXT)=e.evidence_id
        WHERE m.reinforcement_count=1 AND m.formation_source='immediate' AND m.scope_type='person'
        GROUP BY m.id
        HAVING COUNT(*)=SUM(CASE WHEN json_valid(msg.metadata) THEN
            msg.session_id=m.session_id AND msg.role='assistant'
            AND json_array_length(msg.metadata, '$.tool_calls')>0
            AND json_extract(msg.metadata, '$.turn_id')<>''
            AND ((s.scope_type='person' AND s.scope_id=m.scope_id AND msg.user_id=m.scope_id)
                 OR (s.scope_type='conversation' AND 'conversation:'||s.scope_id=m.scope_id))
            ELSE 0 END)
           AND COUNT(DISTINCT CASE WHEN json_valid(msg.metadata)
                                   THEN json_extract(msg.metadata,'$.turn_id') END)=1
    """).fetchall()


def _replace(conn, row, ref):
    kind, key = ref
    if kind == "artifact":
        _, _, stamp = json.loads(key)
    else:
        stamp = conn.execute("SELECT created_at FROM messages WHERE id=?", (key,)).fetchone()[0]
    mid = row["id"]
    promoted = row["promoted"]
    if promoted:
        parents = conn.execute(
            "SELECT evidence_type, evidence_id FROM memory_evidence_links "
            "WHERE memory_layer='long_term' AND memory_id=?", (promoted,),
        ).fetchall()
        if [tuple(r) for r in parents] != [("short_term_memory", str(mid))]:
            raise ValueError(f"Ambiguous promotion for #{mid}")
        changed = conn.execute(
            "UPDATE memories SET event_time=?, event_time_end=? "
            "WHERE id=? AND source='dream' AND scope_type='person' AND scope_id=?",
            (stamp, stamp, promoted, row["scope_id"]),
        )
        if changed.rowcount != 1:
            raise ValueError(f"Unverified promotion for #{mid}")
    conn.execute("UPDATE memories0 SET event_time=?, event_time_end=? WHERE id=?", (stamp, stamp, mid))
    conn.execute("DELETE FROM memory_evidence_links WHERE memory_layer='short_term' AND memory_id=?", (mid,))
    conn.execute(
        """INSERT INTO memory_evidence_links
           (memory_layer, memory_id, evidence_type, evidence_id, created_at)
           VALUES ('short_term', ?, ?, ?, ?)""", (mid, kind, key, time.time()),
    )


def repair(source: Path, selections: dict[int, str], output: Path | None = None):
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    report = {}
    with closing(sqlite3.connect(":memory:")) as copy:
        with closing(sqlite3.connect(uri, uri=True)) as original:
            original.backup(copy)
        copy.row_factory = sqlite3.Row
        with copy:
            for row in _candidates(copy):
                mid = row["id"]
                sources = ConversationDB.resolve_turn_evidence(
                    copy, row["session_id"], row["turn_id"], row["scope_id"], include_outputs=True,
                )
                report[mid] = {
                    "promoted": row["promoted"],
                    "candidates": {key: len(refs) for key, refs in sources.items() if ":" not in key},
                }
                if mid in selections:
                    matches = sources.get(selections[mid], [])
                    if len(matches) != 1:
                        raise ValueError(f"Missing or ambiguous source for #{mid}")
                    _replace(copy, row, matches[0])
                    report[mid]["selected"] = matches[0]
            if selections.keys() - report.keys():
                raise ValueError("Selection outside verified candidates")
        if output is not None:
            if not selections:
                raise ValueError("No sources selected for repair")
            output.touch(exist_ok=False)
            with closing(sqlite3.connect(output)) as destination:
                copy.backup(destination)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--source", dest="choices", action="append", default=[], metavar="ID=SOURCE")
    args = parser.parse_args()
    choices = {}
    for choice in args.choices:
        key, _, selector = choice.partition("=")
        if not key.isdecimal() or not selector or int(key) in choices:
            parser.error("Specify each short-term ID once, e.g. --source 42=person")
        choices[int(key)] = selector
    review = repair(args.source, choices, args.output)
    print(json.dumps({"dry_run": args.output is None, "review": review}, sort_keys=True))
