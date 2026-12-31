"""Read-only, personal projections of durable memory. Never runs a retrieval or an LLM."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
import sqlite3
import time

from ...memory import evidence, history, recall, subjects
from ...memory.scope import MemoryScope
from ..protocol import ErrorCode, build_error, build_response


_PAGE = 40
_RECORDS = """
    SELECT 'm0:'||id AS ref, memory_uid, scope_type, scope_id, created_at, content,
           nature, basis, aspect, state, valid_until, belief_level, formation_source AS source, status
    FROM memories0 WHERE scope_type='person' AND scope_id=:owner
      AND (status IN ('active','historical') OR
           (status='staged' AND formation_source='dream2' AND belief_level='synthesis' AND scope_verified=1))
    UNION ALL
    SELECT 'm1:'||id, memory_uid, scope_type, scope_id, created_at, content,
           nature, basis, aspect, state, valid_until, belief_level, source, status
    FROM memories WHERE scope_type='person' AND scope_id=:owner AND status IN ('active','historical')
"""


def _section(row, detached, now):
    if (row["status"] == "historical" or row["state"] in ("superseded", "corrected")
            or row["memory_uid"] in detached or row["basis"] == "calculated"
            or (row["valid_until"] is not None and row["valid_until"] <= now)):
        return "history"
    if row["belief_level"] == "synthesis":
        return "synthesis"
    if row["source"] == "experience":
        return "experience"
    if row["nature"] != "belief":
        return "events"
    if row.get("disputed") or row["state"] != "current" or row["basis"] == "inferred":
        return "pending"
    return "current"


class MemoryInspector:
    def __init__(self, conn, person):
        self.conn = conn
        self.owner = MemoryScope.from_key(person).checked()
        if self.owner.kind != "person" or self.owner.id != person:
            raise ValueError("Invalid person")
        session = conn.execute("""
            SELECT session_id FROM conversation_sessions
            WHERE scope_type='person' AND scope_id=? AND deleted_at IS NULL LIMIT 1
        """, (person,)).fetchone()
        self.session = session[0] if session else ""
        self.access = (history.access(conn, person, self.session, "", expected_owner=person)
                       if self.session else None)

    def _originals(self, rows):
        ids = [int(row["ref"][3:]) for row in rows if row["belief_level"] == "synthesis"
               and row["ref"].startswith("m0:")]
        if not ids or not self.access:
            return {}
        links = defaultdict(list)
        for mid, kind, key in self.conn.execute("""
                SELECT memory_id,evidence_type,evidence_id FROM memory_evidence_links
                WHERE memory_layer='short_term' AND memory_id IN (SELECT value FROM json_each(?))
                ORDER BY id""", (json.dumps(ids),)):
            links[mid].append((kind, key))
        visible = history.visible_originals(self.conn, self.access,
                                            {k for group in links.values() for k in group}, 2**63 - 1)
        return {f"m0:{mid}": [visible[k] for k in group] for mid, group in links.items()
                if len(group) >= 2 and all(k in visible for k in group)}

    def _rows(self, sql, *, page=None, **params):
        rows = [dict(r) for r in self.conn.execute(sql, dict(owner=self.owner.id, **params))]
        if page is not None:
            page["more"] = len(rows) > _PAGE
            rows = rows[:_PAGE]
        originals = self._originals(rows)
        rows = [r for r in rows if r["belief_level"] != "synthesis" or r["ref"] in originals]
        subjects.describe(self.conn, rows)
        retired = subjects.detached_relations(self.conn, rows)
        now = time.time()
        seeds = [r for r in rows if r["nature"] == "belief" and r["memory_uid"] and r["status"] == "active"]
        disputed = {uid for _, uid, _, _, peer, _, _ in recall._connections(self.conn, seeds, now)
                    if peer} if seeds else set()
        for row in rows:
            if row["memory_uid"] in disputed:
                row["disputed"] = True
            row["section"] = _section(row, retired, now)
            if row["ref"] in originals:
                row["originals"] = originals[row["ref"]]
            for key in ("scope_type", "scope_id", "memory_uid"):
                del row[key]
        return rows

    def _promotions(self, refs):
        # The persisted evidence edge, not a similar name or content, connects tiers.
        return [dict(r) for r in self.conn.execute("""
            SELECT 'm0:'||s.id AS original, 'm1:'||m.id AS target, l.created_at AS promoted_at,
                   s.created_at AS formed_at, s.formation_source AS source
            FROM memory_evidence_links l
            JOIN memories0 s ON CAST(s.id AS TEXT)=l.evidence_id AND s.status='consolidated'
            JOIN memories m ON m.id=l.memory_id AND m.id=s.consolidated_memory_id
              AND s.scope_type=m.scope_type AND s.scope_id=m.scope_id
            WHERE l.memory_layer='long_term' AND l.evidence_type='short_term_memory'
              AND m.scope_type='person' AND m.scope_id=:owner AND m.status IN ('active','historical')
              AND ('m0:'||s.id IN (SELECT value FROM json_each(:refs))
                OR 'm1:'||m.id IN (SELECT value FROM json_each(:refs)))
            ORDER BY l.created_at DESC
        """, dict(owner=self.owner.id, refs=json.dumps(refs)))]

    def records(self, refs):
        if not refs:
            return []
        return self._rows(f"""
            WITH records AS NOT MATERIALIZED ({_RECORDS})
            SELECT r.* FROM json_each(:refs) q JOIN records r ON r.ref=q.value
            ORDER BY q.key
        """, refs=json.dumps(refs))

    def objects(self, query, offset):
        ids = [r[0] for r in self.conn.execute("""
            SELECT s.id FROM subjects s
            WHERE s.scope_type='person' AND s.scope_id=:owner
              AND (:query='' OR instr(lower(s.name),lower(:query)) OR 's:'||s.id=:query OR EXISTS (
                  SELECT 1 FROM subject_aliases a WHERE a.subject_id=s.id AND a.retired_at IS NULL
                    AND instr(lower(a.alias),lower(:query))))
            ORDER BY s.created_at DESC, s.id DESC LIMIT :limit OFFSET :offset
        """, dict(owner=self.owner.id, query=query, offset=offset, limit=_PAGE + 1))]
        return dict(objects=subjects.identities(self.conn, self.owner, ids[:_PAGE]), more=len(ids) > _PAGE)

    def timeline(self, query, offset, subject=""):
        header, where, result = "", "", {}
        sid = subjects.resolve(self.conn, self.owner, subject) if subject else None
        if subject:
            if not sid:
                raise ValueError("Missing object")
            result["object"], = subjects.identities(self.conn, self.owner, [sid])
            header = """bound(uid) AS (
                SELECT memory_uid FROM memory_subjects WHERE subject_id=:sid AND retired_at IS NULL
            ), """
            where = """AND (memory_uid IN bound OR (nature='event' AND memory_uid IN (
                SELECT source_uid FROM memory_links WHERE relation='supports' AND target_uid IN bound)))"""
        # Page on the chronological cursor before redacting removed sources.
        rows = self._rows(f"""
            WITH {header}records AS NOT MATERIALIZED ({_RECORDS})
            SELECT * FROM records WHERE (:query='' OR instr(lower(content), lower(:query))
                OR instr(lower(aspect), lower(:query)) OR ref=:query) {where}
            ORDER BY created_at DESC, ref DESC LIMIT :limit OFFSET :offset
        """, page=result, query=query, sid=sid, limit=_PAGE + 1, offset=offset)
        return dict(result, rows=rows)

    def detail(self, ref):
        promotions = self._promotions([ref])
        if promotions:
            ref = promotions[0]["target"]
        rows = self.records([ref])
        if not rows:
            raise ValueError("Unavailable memory")
        row, = rows
        links = self._rows(f"""
            WITH records AS NOT MATERIALIZED ({_RECORDS})
            SELECT n.*, l.relation, l.created_at AS changed_at, v.memory_uid=l.source_uid AS outgoing
            FROM records v JOIN memory_links l ON v.memory_uid IN (l.source_uid, l.target_uid)
            JOIN records n ON n.memory_uid=CASE WHEN v.memory_uid=l.source_uid
                                              THEN l.target_uid ELSE l.source_uid END
            WHERE v.ref=:ref AND l.relation IN ('supports','corrects','supersedes','conflicts')
            ORDER BY l.relation='supports', l.created_at DESC LIMIT 41
        """, ref=ref)
        sources, clipped = [], False
        if row.get("originals"):
            sources = [self.original(r) for r in row["originals"]]
        elif self.session:
            item, = evidence.read_evidence(self.conn, self.owner.id, self.session, [ref])["memories"]
            sources, clipped = item["sources"], item.get("truncated", False)
        revisions = []
        if ref.startswith("m1:"):
            revisions = [dict(r) for r in self.conn.execute("""
                SELECT h.created_at,h.event,h.old_content FROM memory_history h
                JOIN memories m ON m.id=h.memory_id AND m.scope_type='person' AND m.scope_id=?
                WHERE m.id=? ORDER BY h.created_at DESC LIMIT 40
            """, (self.owner.id, ref[3:]))]
        return dict(item=row, promotions=promotions, links=links[:40], more=len(links) > 40, revisions=revisions,
                    sources=sources, truncated=clipped)

    def visible_refs(self, refs):
        if not self.access:
            return set()
        kinds = {"msg": "message", "tool": "tool_result", "source": "source_file"}
        keys = set()
        for ref in refs:
            prefix, _, number = ref.partition(":")
            if prefix in kinds and number.isdecimal():
                keys.add((kinds[prefix], number))
        return set(history.visible_originals(self.conn, self.access, keys, 2**63 - 1).values())

    def original(self, ref):
        if ref not in self.visible_refs([ref]):
            raise ValueError("Source unavailable")
        kind, number = ref.split(":")
        if kind == "msg":
            page = history.search_history(self.conn, person_id=self.owner.id, session_id=self.session,
                                          turn_id="", around=ref, source="both")
            item = next((m for m in page["messages"] if m["ref"] == ref), dict(ref=ref))
            item["attachments"] = item.pop("files", [])
            return item
        if kind == "source":
            row = self.conn.execute("SELECT * FROM source_files WHERE id=? AND user_id=?",
                                    (number, self.owner.id)).fetchone()
            return history.file_header(row)
        row = self.conn.execute("SELECT tool_name, content FROM messages WHERE id=? AND user_id=?",
                                (number, self.owner.id)).fetchone()
        excerpt, clipped = evidence.tool_result_excerpt(row["content"], row["tool_name"], 1600)
        return dict(ref=ref, source="tool_result", tool=row["tool_name"], text=excerpt, truncated=clipped)

    def phase(self, phase):
        public = {k: phase[k] for k in ("name", "steps", "calls", "tokens", "elapsed_ms", "errors")}
        refs = [c["ref"] for c in phase["changes"] if c["person"] == self.owner.id]
        promoted = {item["original"]: item["target"] for item in self._promotions(refs)} if refs else {}
        public["rows"] = self.records(list(dict.fromkeys(promoted.get(r, r) for r in refs)))
        if phase.get("person") == self.owner.id:
            sid = subjects.resolve(self.conn, self.owner, phase["subject"])
            if sid:
                public["object"], = subjects.identities(self.conn, self.owner, [sid])
            visible = self.visible_refs({r for step in phase["lookups"] for r in step["refs"]})
            public["lookups"] = [dict(tool=step["tool"], refs=[r for r in step["refs"] if r in visible])
                                 for step in phase["lookups"]]
        return public


def _observations(living, inspector, refs):
    """Only return observed writes, never attribute a change by wall-clock proximity."""
    service = getattr(living, "_activity_service", None)
    store = getattr(living, "model_trace_store", None)
    if not store or not service:
        return []
    path = store.directory.parent / "dream-analysis.sqlite3"
    if not path.is_file():
        return []
    result = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        matches = db.execute("""
            SELECT DISTINCT c.activity_id, json_extract(p.value, '$.name')
            FROM cycles c, json_each(c.phases) p, json_each(p.value, '$.changes') w
            WHERE json_extract(w.value, '$.person')=:owner
              AND json_extract(w.value, '$.ref') IN (SELECT value FROM json_each(:refs))
            ORDER BY c.rowid DESC LIMIT 10
        """, dict(owner=inspector.owner.id, refs=json.dumps(refs)))
        for key, phase in matches:
            cycle = service.store.get(key)
            if cycle and cycle.source_type == "living_state" and cycle.source_id == "dreaming":
                result.append(dict(id=key, phase=phase, started=cycle.started_at or cycle.created_at))
    return result


def _sleep(living, inspector, activity_id, offset):
    activity = getattr(living, "_activity_service", None)
    if not activity:
        return dict(cycles=[], more=False)
    if activity_id:
        cycle = activity.store.get(activity_id)
        if not cycle or cycle.source_type != "living_state" or cycle.source_id != "dreaming":
            raise ValueError("Missing cycle")
        batch = [cycle]
    else:
        batch = activity.store.list(source_type="living_state", source_id="dreaming",
                                    offset=offset, limit=_PAGE + 1)
    store = getattr(living, "model_trace_store", None)
    path = store.directory.parent / "dream-analysis.sqlite3" if store else None
    traces = {}
    if path and path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            traces = {key: json.loads(text) for key, text in db.execute(
                "SELECT activity_id,phases FROM cycles WHERE activity_id IN (SELECT value FROM json_each(?))",
                (json.dumps([item.id for item in batch]),))}
    cycles = []
    for cycle in batch[:_PAGE]:
        phases = traces.get(cycle.id, [])
        incomplete = any(s.status == "failed" for s in cycle.steps) or any(p["errors"] for p in phases)
        entry = dict(id=cycle.id, status=cycle.status.value, partial=incomplete,
                     started=cycle.started_at or cycle.created_at, ended=cycle.completed_at)
        if phases:
            entry.update(calls=sum(p["calls"] for p in phases), tokens=sum(p["tokens"] for p in phases))
        if activity_id:
            entry["phases"] = [inspector.phase(phase) for phase in phases]
            if not phases:
                entry["legacy"] = [dict(name=s.id, status=s.status) for s in cycle.steps]
        cycles.append(entry)
    return dict(cycles=cycles, more=len(batch) > _PAGE)


class MemoryAnalysisMethods:
    def __init__(self, living, identity_contexts):
        self.living = living
        self.identities = identity_contexts

    @property
    def handlers(self):
        return {"analysis.memory": self.handle}

    def handle(self, conn_id, req_id, params):
        person = getattr(self.identities.get(conn_id), "person_id", None)
        if not isinstance(person, str) or not person.strip() or MemoryScope.from_key(person).kind != "person":
            return build_error(req_id, ErrorCode.UNAUTHORIZED, "Verified identity required")
        db = getattr(getattr(self.living, "agent", None), "conversation_db", None)
        if db is None:
            return build_error(req_id, ErrorCode.GATEWAY_NOT_READY, "Conversation store not ready")
        try:
            inspector = MemoryInspector(db._get_conn(), person)
            view = params.get("view")
            ref = str(params.get("ref") or "")
            query = str(params.get("query") or "").strip()[:200]
            page = int(params.get("page") or 0)
            if page < 0 or page > 1_000_000:
                raise ValueError("Invalid page")
            offset = page * _PAGE
            if view == "timeline":
                result = inspector.timeline(query, offset)
            elif view == "objects":
                result = inspector.objects(query, offset)
            elif view == "object" and ref:
                result = inspector.timeline(query, offset, ref)
            elif view == "item" and ref and ref == evidence.memory_ref(ref):
                result = inspector.detail(ref)
                refs = [result["item"]["ref"], *(p["original"] for p in result["promotions"])]
                result["observed"] = _observations(self.living, inspector, refs)
            elif view == "source" and ref:
                result = {"sources": [inspector.original(ref)]}
            elif view == "dreams" or (view == "dream" and ref):
                result = _sleep(self.living, inspector, ref if view == "dream" else "", offset)
            else:
                raise ValueError("Invalid view")
        except (ValueError, TypeError, OverflowError):
            return build_error(req_id, ErrorCode.INVALID_PARAMS, "Record unavailable")
        return build_response(req_id, result=result)
