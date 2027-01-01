"""Scoped three-Turn review for short-term memory formation.

This module upgrades the former global periodic extractor.  It does not copy
conversation history or create a second memory system: raw messages remain in
``messages``, the durable cursor remains in ``memory_review_checkpoints``, and
all accepted actions pass through ``MemoryFormationService`` into ``memories0``.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from datetime import datetime
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.llm.usage import usage_context
from xiaomei_brain.prompts import SOURCE_LINK_REVIEW, TURN_BATCH_MEMORY_REVIEW_PROMPT
from .evidence import artifact_snapshot_name, episode_sources, memory_ref, prior_statements, speaker_name
from .evidence import format_memory_time
from .evolution import Revision, revise_belief
from . import review_focus, source_subjects, subjects
from .recall import active_relations, expand, reply_only
from .scope import WORLD, MemoryScope, conversation_owner

if TYPE_CHECKING:
    from xiaomei_brain.cognition import CognitiveSpace

logger = logging.getLogger(__name__)
REVIEW_MESSAGE_CHARS = 2000
REVIEW_EXTRA_TOKENS = 6000  # Lookups and additional object facets, not the dialogue.


class MemoryReviewProtocolError(RuntimeError):
    """The model did not return a usable review document."""


@dataclass(frozen=True)
class MemoryReviewResult:
    person_id: str
    session_id: str
    turn_count: int = 0
    added: int = 0
    updated: int = 0
    merged: int = 0
    reinforced: int = 0
    deleted: int = 0
    noop: int = 0
    rejected: int = 0
    rejected_relations: int = 0
    isolated_subjects: tuple[str, ...] = ()
    memory_ids: tuple[int, ...] = ()
    processed: bool = False
    source_link_changes: int = 0

    @property
    def changed_count(self) -> int:
        return self.added + self.updated + self.merged + self.reinforced + self.deleted

    def to_dict(self) -> dict[str, Any]:
        return {
            "person_id": self.person_id,
            "session_id": self.session_id,
            "turn_count": self.turn_count,
            "added": self.added,
            "updated": self.updated,
            "merged": self.merged,
            "reinforced": self.reinforced,
            "deleted": self.deleted,
            "noop": self.noop,
            "rejected": self.rejected,
            "rejected_relations": self.rejected_relations,
            "isolated_subjects": list(self.isolated_subjects),
            "count": self.changed_count,
            "memory_ids": list(self.memory_ids),
            "source_link_changes": self.source_link_changes,
            "processed": self.processed,
        }


class TurnBatchMemoryReviewer:
    """Review complete Turns within one trusted Person + Session stream."""

    def __init__(
        self,
        *,
        llm_client: Any,
        conversation_db: Any,
        formation_service: Any,
        longterm_memory: Any,
    ) -> None:
        self.llm = llm_client
        self.db = conversation_db
        self.formation = formation_service
        self.longterm = longterm_memory
        self.short_term = formation_service.short_term

    def review_next(
        self,
        *,
        person_id: str,
        session_id: str,
        user_name: str = "",
        batch_turns: int = 3,
        minimum_turns: int | None = None,
        cognition: CognitiveSpace | None = None,
    ) -> MemoryReviewResult:
        """Review one available batch and advance its cursor on success."""
        batch = self.db.get_next_memory_review_batch(
            person_id,
            session_id,
            batch_turns=batch_turns,
            minimum_turns=minimum_turns,
        )
        if not batch:
            return MemoryReviewResult(person_id=person_id, session_id=session_id)

        owner = conversation_owner(self.db._get_conn(), person_id, session_id)
        if not owner:
            return MemoryReviewResult(person_id=person_id, session_id=session_id)
        outputs = {tid: self.db.get_turn_evidence(session_id, tid, owner, include_outputs=True)
                   for tid in batch["turn_ids"]}
        # The review may quote only what it saw. Keep the source rows intact for audit.
        visible = []
        for message in batch["messages"]:
            original = str(message.get("content") or "").strip()
            excerpt = original[:REVIEW_MESSAGE_CHARS]
            visible.append(dict(message, content=excerpt, truncated=excerpt != original))
        batch = dict(batch, messages=visible)
        scope = MemoryScope.from_key(owner)
        readings = source_subjects.review_readings(self.db._get_conn(), batch, scope, outputs)
        observations = {}
        messages_text, evidence_by_turn, turn_labels = self._format_batch(batch, outputs, observations, readings)
        statements = [str(m["content"]) for m in batch["messages"] if m["role"] == "user"]
        query = "\n".join(statements)
        embedder = self._embedding_batch
        query_vectors = (
            embedder([query], source="memory.short_term.review")
            if query.strip()
            else []
        )
        query_vector = query_vectors[0] if query_vectors else None
        short_candidates = self._short_term_candidates(
            query,
            person_id=owner,
            session_id=session_id,
            embedder=embedder,
            query_vector=query_vector,
        )
        long_candidates = self._long_term_candidates(query, person_id=owner)
        direct = self._batch_memories(batch, outputs, scope)
        self._mark_episode_sources(direct, scope, batch, evidence_by_turn)
        focus = review_focus.collect(self.db._get_conn(), batch, scope, outputs, turn_labels, readings)
        candidates = dict(direct)
        for short, items in ((True, short_candidates), (False, long_candidates)):
            for item in items:
                if item.get("scope_id") and (item.get("scope_type"), item["scope_id"]) not in (scope, WORLD):
                    continue
                if ref := memory_ref(item.get("id"), short=short):
                    candidates.setdefault(ref, item)
        candidates = {ref: m for ref, m in candidates.items() if m.get("basis") != "calculated"}
        for layer in ("m0:", "m1:"):
            selected = [item for ref, item in candidates.items() if ref.startswith(layer)]
            for mid in reply_only(self.short_term._get_conn(), selected, short=layer == "m0:"):
                candidates.pop(f"{layer}{mid}", None)
        objects = self._include_objects(candidates, set(direct), scope, statements, focus=focus)
        materials = source_subjects.review_materials(self.db._get_conn(), batch, scope, objects, outputs, readings)
        prior = self._prior_sources(candidates, direct, scope, batch)
        # Batches already contain one speaker in one session, including in group chats.
        first = next(m for m in batch["messages"] if m["role"] == "user")
        speaker = speaker_name(self.db._get_conn(), scope, session_id, first["id"])
        prompt = TURN_BATCH_MEMORY_REVIEW_PROMPT.format(
            user_name=speaker or (user_name if owner == person_id else "") or "对方",
            messages=messages_text + source_subjects.review_prompt(materials, turn_labels),
            source_link_review=SOURCE_LINK_REVIEW if materials else "",
            review_objects=subjects.label({"subjects": objects}) or "（无）",
            **self._format_candidates(candidates, set(direct)),
        )
        thought_review = None
        if cognition is not None:
            # Use the scoped material in this batch, not a later chat's current focus.
            refs = [ref for ref, item in candidates.items() if item.get("lookup")]
            refs.extend(f"source:{fid}" for fid in readings.values())
            refs.extend(obj["id"] for obj in objects[:4])
            refs.extend(candidates)
            thought_review = cognition.begin_review(owner, session_id, refs)
            if thought_review is not None:
                prompt += thought_review.prompt()
        with usage_context(category="memory_review", person_id=person_id, session_id=session_id):
            response = self.llm.chat(
                messages=[{"role": "user", "content": prompt}],
                tools=None,
                log_level=logging.DEBUG,
            )
        parsed = self._parse_response(str(getattr(response, "content", "") or ""))
        actions = parsed.get("actions")
        if not isinstance(actions, list):
            raise MemoryReviewProtocolError("memory review response has no actions list")
        changes = parsed.get("changes", [])
        if not isinstance(changes, list):
            raise MemoryReviewProtocolError("memory review changes must be a list")
        links = parsed.get("subject_links", [])
        if not isinstance(links, list):
            raise MemoryReviewProtocolError("memory review subject_links must be a list")
        source_links = parsed.get("source_links", [])
        if not isinstance(source_links, list):
            raise MemoryReviewProtocolError("memory review source_links must be a list")

        allowed_target_ids = {int(ref[3:]) for ref in candidates if ref.startswith("m0:")}
        counts = {
            "added": 0,
            "updated": 0,
            "merged": 0,
            "reinforced": 0,
            "deleted": 0,
            "noop": 0,
            "rejected": 0,
            "rejected_relations": 0,
        }
        memory_ids: list[int] = []
        labels = {
            "ADD": "added",
            "UPDATE": "updated",
            "MERGE": "merged",
            "REINFORCE": "reinforced",
            "DELETE": "deleted",
        }
        pending = []
        for raw in actions:
            if not isinstance(raw, dict):
                counts["rejected"] += 1
                continue
            raw = dict(raw)
            operation = str(raw.get("operation") or raw.get("type") or "ADD").upper()
            if operation == "NOOP":
                counts["noop"] += 1
                continue
            if operation not in labels:
                counts["rejected"] += 1
                if raw.get("related_subject") or raw.get("related_subject_id"):
                    counts["rejected_relations"] += 1
                    logger.warning("[MemoryReview] relation rejected: invalid operation")
                continue
            pending.append(raw)
        # New beliefs and revisions are written together; known pairs can
        # still be reviewed even if this batch contains no new actions.
        local_ids = {a["id"] for a in pending if isinstance(a.get("id"), str)
                     and a["id"] and ":" not in a["id"]}
        inline, existing = [], []
        for change in changes:
            if (isinstance(change, dict) and isinstance(change.get("new"), str)
                    and change["new"] in local_ids):
                inline.append(change)
            else:
                existing.append(change)
        # Similarity ranks candidates for the whole conversation, not individual
        # decisions. Keep ADD separate and resolve local links across this batch.
        results = self.formation.form_actions(
            pending, source="turn_batch_review", user_id=owner, session_id=session_id,
            evidence_by_turn=evidence_by_turn, allowed_target_ids=allowed_target_ids,
            subject_links=links, changes=inline, review_candidates=candidates,
            review_subject_ids={int(obj["id"][2:]) for obj in objects},
            prior_sources=prior,
            review_messages=batch["messages"], review_counts=counts, observations=observations,
            allowed_support_refs={
                ref for ref, item in candidates.items() if item.get("nature") == "event"
            },
            embedder=embedder,
        )
        counts["rejected"] += len(pending) - len(results)
        for result in results:
            counts[labels[result.operation]] += 1
            memory_ids.append(result.memory_id)

        if existing:
            self._apply_changes(existing, candidates, self.formation.local_refs(results),
                                scope, counts)

        conn = self.short_term._get_conn()
        updates, rejected = source_subjects.apply_review(
            conn, scope, batch, materials, objects, source_links,
            evidence_by_turn=evidence_by_turn, observations=observations, readings=readings,
        )
        counts["rejected"] += rejected
        touched = subjects.touched(conn, scope, memory_ids, batch["messages"]) if memory_ids or links else set()
        connected = active_relations(conn, scope, touched, time.time())
        isolated = tuple(f"s:{sid}" for sid in sorted(touched.difference(connected)))
        self.db.advance_memory_review_checkpoint(
            person_id,
            session_id,
            last_message_id=int(batch["max_message_id"]),
            reviewed_turn_count=int(batch["turn_count"]),
        )
        if thought_review is not None:
            # This transient projection must never trigger a retry of committed memory work.
            try:
                thought_review.commit(parsed.get("threads"))
            except Exception:
                logger.exception("[MemoryReview] failed to update transient thought threads")
        result = MemoryReviewResult(
            person_id=person_id,
            session_id=session_id,
            turn_count=int(batch["turn_count"]),
            memory_ids=tuple(memory_ids),
            isolated_subjects=isolated,
            source_link_changes=updates,
            processed=True,
            **counts,
        )
        logger.info(
            "[MemoryReview] person=%s session=%s turns=%d add=%d update=%d "
            "merge=%d reinforce=%d noop=%d rejected=%d rejected_relations=%d "
            "source_link_changes=%d isolated=%d refs=%s",
            person_id,
            session_id,
            result.turn_count,
            result.added,
            result.updated,
            result.merged,
            result.reinforced,
            result.noop,
            result.rejected,
            result.rejected_relations,
            result.source_link_changes,
            len(isolated),
            ",".join(isolated[:12]) or "-",
        )
        return result

    def _apply_changes(
        self, changes: list[Any], candidates: dict[str, dict[str, Any]],
        local: dict[str, str | None], owner: MemoryScope,
        counts: dict[str, int],
    ) -> None:
        # Only the reviewer sees both earlier beliefs and all completed turns.
        allowed = {ref for ref, item in candidates.items() if item.get("nature") == "belief"}
        allowed.update(ref for ref in local.values() if ref)
        conn = self.short_term._get_conn()
        pending = {}
        for change in changes:
            if not isinstance(change, dict):
                counts["rejected"] += 1
                continue
            old, new = change.get("old"), change.get("new")
            if not isinstance(old, str) or not isinstance(new, str):
                counts["rejected"] += 1
                continue
            old, new = local.get(old, old), local.get(new, new)
            if (old == new or not old or not new or old not in allowed or new not in allowed
                    or change.get("relation") not in ("supersedes", "corrects", "conflicts")):
                counts["rejected"] += 1
                continue
            pending.setdefault(new, []).append(Revision(
                old, change.get("relation"), change.get("same_aspect_reason", ""), change.get("reason", "")))
        # Follow explicit A -> B -> C links. Neither message age nor JSON order
        # determines which version succeeds another. A cycle has no first write.
        while pending:
            ready = [ref for ref, updates in pending.items()
                     if all(r.old not in pending for r in updates)]
            if not ready:
                counts["rejected"] += sum(map(len, pending.values()))
                break
            for new in ready:
                updates = pending.pop(new)
                try:
                    with subjects.writing(conn):
                        revise_belief(conn, owner, new, tuple(updates))
                    counts["updated"] += len(updates)
                except subjects.InvalidBinding as exc:
                    logger.info("[MemoryReview] revision rejected: %s", exc)
                    counts["rejected"] += len(updates)

    def _format_batch(
        self, batch: dict[str, Any], outputs: dict, observations: dict, readings: dict[int, int],
    ) -> tuple[str, dict[str, tuple[tuple[str, str], ...]], dict[str, str]]:
        grouped: dict[str, list[dict[str, Any]]] = {turn_id: [] for turn_id in batch["turn_ids"]}
        for message in batch["messages"]:
            turn_id = message["turn_id"]
            if turn_id in grouped:
                grouped[turn_id].append(message)
        statements: list[str] = []
        replies: list[str] = []
        evidence: dict[str, tuple[tuple[str, str], ...]] = {}
        turn_labels = {}
        for number, turn_id in enumerate(batch["turn_ids"], 1):
            # Short, batch-local handles keep the model from copying long opaque IDs.
            # Accept original references for recorded responses without shadowing one.
            label = f"T{number}"
            while label in grouped:
                label = f"_{label}"
            turn_labels[turn_id] = label
            statements.append(f'<turn id="{label}">')
            refs: list[tuple[str, str]] = []
            for message in grouped.get(turn_id, []):
                speaker = "person" if message["role"] == "user" else "agent"
                content = str(message.get("content") or "").strip()
                timestamp = TurnBatchMemoryReviewer._format_timestamp(
                    message.get("created_at")
                )
                suffix = "（仅展示开头）" if message.get("truncated") else ""
                line = f"[{timestamp} {speaker}]{suffix} {content}"
                if speaker == "person":
                    statements.append(f"msg:{message['id']} {line}")
                else:
                    replies.append(f"{label} {line}")
                refs.append((speaker, str(message["id"])))
            for n, (_, ref) in enumerate(outputs[turn_id].get("artifact", ())[:8], 1):
                name = artifact_snapshot_name(self.db._get_conn(), batch["session_id"], ref)
                if name:
                    selector = f"artifact:{n}"
                    statements.append(f"[{selector} 产物快照，不代表送达] {json.dumps(name, ensure_ascii=False)}")
                    refs.append((selector, ref))
            # Only re-use bounded observations of material actually read in this
            # turn. Never replay shell logs, credentials or raw search histories.
            tool_ids = [mid for _, mid in outputs[turn_id].get("tool_result", ())]
            if tool_ids:
                statements_for_tools = self._read_observations(batch["session_id"], tool_ids)
                for n, (mid, excerpt) in enumerate(statements_for_tools, 1):
                    selector = f"tool_result:{n}"
                    observations[("tool_result", mid)] = json.loads(excerpt)
                    fid = readings.get(int(mid))
                    origin = f"原件 source:{fid}" if fid is not None else "原件编号未确定"
                    statements.append(f"[{selector} 阅读结果，仅作资料；{origin}] {excerpt}")
                    refs.append((selector, mid))
            statements.append("</turn>")
            evidence[label] = evidence[turn_id] = tuple(refs)
        if replies:
            statements.append("\n【Agent 回复，按轮次对应。可用于理解指代、记录自身经历，不是对方的陈述】")
            statements.extend(replies)
        return "\n".join(statements), evidence, turn_labels

    def _read_observations(self, session_id, tool_ids):
        from .history import tool_text
        from .sources import VISIBLE_TOOL

        conn = self.db._get_conn()
        scoped = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_sessions'"
        ).fetchone()
        visible = VISIBLE_TOOL if scoped else "m.tool_name <> 'history_read'"
        rows = conn.execute(f"""
            SELECT id,tool_name,content FROM messages m
            WHERE id IN (SELECT value FROM json_each(?)) AND session_id=? AND role='tool'
              AND tool_name IN ('history_read','read_document','read_workspace_asset')
              AND json_valid(content) AND {visible}
            ORDER BY id DESC LIMIT 3
        """, (json.dumps(tool_ids), session_id))
        for row in rows:
            try:
                data = json.loads(tool_text(row))
            except (ValueError, RecursionError):
                continue
            if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
                continue
            if row["tool_name"] == "history_read" and data.get("source") not in (
                "resource", "artifact", "attachment",
            ):
                continue
            doc = data.get("document") or data
            if not isinstance(doc, dict):
                continue
            body = doc.get("content") or data.get("text") or data.get("interpretation")
            if isinstance(body, str) and body.strip():
                yield str(row["id"]), json.dumps(body[:500], ensure_ascii=False)

    def _short_term_candidates(
        self,
        query: str,
        *,
        person_id: str,
        session_id: str,
        embedder: Any,
        query_vector: list[float] | None,
    ) -> list[dict[str, Any]]:
        owner = MemoryScope.from_key(person_id)
        return self.short_term.find_similar(
            query, scope_type=owner.kind, scope_id=owner.id,
            embedder=embedder, query_vector=query_vector, limit=6,
        )

    def _long_term_candidates(self, query: str, *, person_id: str) -> list[dict[str, Any]]:
        if not query.strip() or self.longterm is None:
            return []
        try:
            return list(self.longterm.recall(query, user_id=person_id, top_k=5) or [])
        except Exception as exc:
            logger.debug("[MemoryReview] long-term recall failed: %s", exc)
            return []

    def _embedding_batch(
        self,
        texts: list[str],
        *,
        source: str = "memory.short_term.review",
    ) -> list[list[float]]:
        if self.longterm is None:
            return []
        method = getattr(self.longterm, "_embed_batch", None)
        if not callable(method):
            return []
        try:
            return method(texts, source=source)
        except TypeError:
            return method(texts)

    @staticmethod
    def _format_meaning(item: dict[str, Any]) -> str:
        nature = item.get("nature") or "legacy"
        if nature != "belief":
            return f"nature={nature}"
        return (f'nature=belief subject={item["subject"]} aspect={item["aspect"]} '
                f'basis={item["basis"]} state={item.get("state") or "current"}')

    def _mark_episode_sources(self, direct, owner, batch, evidence_by_turn):
        """Expose the exact turn, never infer the source from rank or wording."""
        conn = self.short_term._get_conn()
        labels = {("message" if speaker in ("person", "agent") else speaker.partition(":")[0], mid):
                  f"{label}/{speaker}" for label, refs in evidence_by_turn.items()
                  if label not in batch["turn_ids"] for speaker, mid in refs}
        messages = {str(m["id"]): m for m in batch["messages"]}
        for ref, item in direct.items():
            if item.get("nature") != "event":
                continue
            sources = episode_sources(conn, owner, ref)
            primary = [(kind, mid) for kind, mid in sources if kind != "context_message"]
            if not primary or any(key not in labels for key in primary):
                continue
            item["source_turn"] = ", ".join(labels[key] for key in primary)
            if not any(kind == "message" and messages[mid].get("truncated")
                       and messages[mid]["role"] == "assistant" for kind, mid in primary):
                item["review_source"] = True
            person_ids = [mid for kind, mid in primary if kind == "message" and messages[mid]["role"] == "user"]
            if len(person_ids) != 1:
                continue
            mid = person_ids[0]
            for kind, previous in sources:
                if kind != "context_message":
                    continue
                prior = self.db.get_user_message(int(previous), batch["session_id"])
                if (prior and prior["user_id"] == messages[mid]["user_id"]
                        and prior["id"] < int(mid)):
                    item["source_context"] = prior["content"][:500]

    def _batch_memories(
        self, batch: dict[str, Any], outputs: dict, owner: MemoryScope,
    ) -> dict[str, dict[str, Any]]:
        """Find what these exact messages/outputs already produced, even outside top K."""
        refs = {("message", str(row["id"])) for row in batch["messages"]}
        for sources in outputs.values():
            for key in ("tool_result", "artifact"):
                refs.update(sources.get(key, ()))

        return self._live_matches(owner, evidence=sorted(refs))

    def _live_matches(self, owner, *, evidence=(), lookups=()):
        """Resolve exact sources or consulted IDs under the same scope and version checks."""
        conn = self.short_term._get_conn()
        # A promotion keeps the original evidence on the consolidated short row.
        # Match both layer and ID; m0:7 and m1:7 are unrelated.
        params = dict(refs=json.dumps(evidence), lookups=json.dumps(list(lookups)),
                      scope=owner.kind, owner=owner.id, now=time.time())
        sql = """
            WITH matched AS (
                SELECT DISTINCT e.memory_layer, e.memory_id
                FROM memory_evidence_links e
                WHERE (e.evidence_type, e.evidence_id) IN (
                    SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]')
                    FROM json_each(:refs)
                )
                UNION
                SELECT CASE substr(value,1,3) WHEN 'm0:' THEN 'short_term' ELSE 'long_term' END,
                       CAST(substr(value,4) AS INTEGER) FROM json_each(:lookups)
            ), short AS (
                SELECT s.* FROM memories0 s JOIN matched e ON e.memory_id=s.id
                WHERE e.memory_layer='short_term' AND s.scope_type=:scope AND s.scope_id=:owner
                  AND (s.scope_type='person' OR s.scope_verified=1)
            )
            SELECT 'm0:' || id AS ref, id, memory_uid, scope_type, scope_id, nature, subject, aspect, basis, state,
                    content, event_time, event_time_end, created_at, evidence_time, evidence_time_end,
                    NULL AS promoted_from
            FROM short WHERE status='active' AND (valid_until IS NULL OR valid_until>:now)
        """
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
            sql += """
                UNION ALL
                SELECT 'm1:' || id, id, memory_uid, scope_type, scope_id, nature, subject, aspect, basis, state,
                       content, event_time, event_time_end, created_at, evidence_time, evidence_time_end,
                       (SELECT 'm0:'||s.id FROM short s WHERE s.status='consolidated'
                          AND s.consolidated_memory_id=memories.id AND s.memory_uid=memories.memory_uid)
                FROM memories WHERE scope_type=:scope AND scope_id=:owner AND status='active'
                  AND (valid_until IS NULL OR valid_until>:now)
                  AND id IN (
                      SELECT memory_id FROM matched WHERE memory_layer='long_term'
                      UNION ALL
                      SELECT p.memory_id FROM short s JOIN memory_evidence_links p
                        ON p.memory_layer='long_term' AND p.memory_id=s.consolidated_memory_id
                       AND p.evidence_type='short_term_memory' AND p.evidence_id=CAST(s.id AS TEXT)
                      WHERE s.status='consolidated'
                  )
            """
        return {row["ref"]: dict(row) for row in conn.execute(sql, params)}

    def _inherit_lookups(self, candidates, scope, focus):
        """An ID is a hint to reload, never authorization or a new piece of evidence."""
        refs = dict.fromkeys([*focus.checked, *focus.returned])
        if not refs:
            return focus.objects, {}
        conn = self.short_term._get_conn()
        rows = self._live_matches(scope, lookups=refs)
        promoted = {m["promoted_from"]: ref for ref, m in rows.items() if m["promoted_from"]}
        for prefix in ("m0:", "m1:"):
            layer = [item for ref, item in rows.items() if ref.startswith(prefix)]
            for mid in reply_only(conn, layer, short=prefix == "m0:"):
                rows.pop(prefix + str(mid), None)
        subjects.describe(conn, list(rows.values()))
        checked, consulted = [], {}
        for original in refs:
            ref = promoted.get(original, original)
            item = rows.get(ref)
            if not item or item.get("basis") == "calculated" or ref in consulted:
                continue
            item["lookup"] = focus.lookup_label(conn, scope, original, ref)
            consulted[ref] = item
            if original in focus.checked:
                item["checked"] = True
                checked.append(item)
            if ref in candidates:
                candidates[ref]["lookup"] = item["lookup"]
        return subjects.ids_for(checked, scope) + focus.objects, consulted

    def _include_objects(self, candidates, direct, scope, statements, *, focus=None):
        """Give the reviewer a bounded set of prior facets, independent of top K."""
        conn = self.short_term._get_conn()
        remaining, limit = 2400, 12  # Dream review keeps its own selection limits.
        focused, consulted = [], {}
        if focus is not None:
            remaining, limit = REVIEW_EXTRA_TOKENS, None
            focused, consulted = self._inherit_lookups(candidates, scope, focus)
        subjects.describe(conn, list(candidates.values()))
        seeds = [m for ref, m in candidates.items() if ref in direct]
        # Only the local name lookup is per statement, not vector search.
        named = [sid for text in statements for sid in subjects.named(conn, scope, text)]
        primary = dict.fromkeys(focused + named + subjects.ids_for(seeds, scope))
        # The first semantic object is useful even for an unnamed follow-up.
        # Do not fan out every unrelated, one-off hit from another session.
        hits = Counter(sid for ref, item in {**candidates, **consulted}.items() if ref not in direct
                       for sid in subjects.ids_for([item], scope))
        extra_ids = [sid for rank, (sid, count) in enumerate(hits.most_common())
                     if rank == 0 or count > 1]
        ids = list(dict.fromkeys([*primary, *extra_ids]))[:subjects.ROOT_LIMIT]
        if not ids and not consulted:
            return []
        query = "\n".join(statements)
        now = time.time()
        pool = [(ref, item) for ref, item in consulted.items() if ref not in candidates]
        for short in (True, False):
            for item in expand(conn, scope, ids, query, [], short=short, now=now, events=bool(named)):
                ref = memory_ref(item["id"], short=short)
                if ref not in candidates and ref not in consulted:
                    pool.append((ref, item))
        subjects.describe(conn, [item for _, item in pool])
        preferred = {f"s:{sid}" for sid in primary}
        pool.sort(key=lambda pair: (
            pair[1].get("checked", False),
            pair[1]["nature"] == "belief",
            any(obj["id"] in preferred for obj in pair[1]["subjects"]),
            pair[0] in consulted,
            pair[1]["state"] == "pending", pair[1].get("score", 0),
        ), reverse=True)
        added = 0
        for ref, item in pool:
            cost = estimate_tokens(self._candidate_line(ref, item))
            if cost > remaining:
                continue
            candidates[ref] = item
            remaining -= cost
            added += 1
            if added == limit:
                break
        return subjects.identities(conn, scope, ids)

    def _prior_sources(self, candidates, direct, scope, batch):
        """No background sweep: revisit at most two related, already recalled episodes."""
        refs = [ref for ref, m in candidates.items() if ref not in direct
                and m.get("nature") == "event" and (m.get("scope_type"), m.get("scope_id")) == scope]
        rows = prior_statements(self.short_term._get_conn(), scope, refs,
                                min(m["id"] for m in batch["messages"]))
        exposed = {}
        remaining = 500  # estimated tokens across all historical quotations
        for ref, row in rows.items():
            cost = estimate_tokens(row["content"])
            if cost > remaining:
                continue
            exposed[ref] = row
            remaining -= cost
            candidates[ref]["prior_quote"] = row["content"]
            if len(exposed) == 2:
                break
        return exposed

    @classmethod
    def _candidate_line(cls, ref, item):
        obj = subjects.label(item)
        identity = f" 对象={obj}" if obj else ""
        if item.get("source_turn"):
            identity += f' 直接来源={item["source_turn"]}'
        if item.get("source_context"):
            identity += f' 指代依据={json.dumps(item["source_context"], ensure_ascii=False)}'
        if item.get("prior_quote"):
            identity += f' 历史原话={json.dumps(item["prior_quote"], ensure_ascii=False)}'
        if item.get("lookup"):
            identity += f' 查阅={item["lookup"]}'
        return (f'- [{ref} {cls._format_meaning(item)} {format_memory_time(item)}{identity}] '
                f'{item.get("content", "")}')

    @classmethod
    def _format_candidates(
        cls, items: dict[str, dict[str, Any]], batch_refs: set[str],
    ) -> dict[str, str]:
        groups = {name: [] for name in ("batch_events", "history_events", "beliefs", "legacy")}
        beliefs = {}
        for ref, item in items.items():
            if item.get("nature") == "event":
                group = "batch_events" if ref in batch_refs else "history_events"
            elif item.get("nature") == "belief":
                # Same-name objects stay separate; a relationship belongs to
                # its primary and still displays its other endpoint inline.
                key = subjects.primary_ref(item)
                beliefs.setdefault(key, []).append(cls._candidate_line(ref, item))
                continue
            else:
                group = "legacy"
            groups[group].append(cls._candidate_line(ref, item))
        for key, lines in beliefs.items():
            groups["beliefs"].append(f"【对象 {key}】" if key else "【未定位主对象，逐条辨认】")
            groups["beliefs"].extend(lines)
        if any(m.get("lookup") for m in items.values()):
            groups["beliefs"].insert(0, "查阅标注只说明当时看过哪些记录，检索候选可能无关。"
                                        "查阅不是新证据；与本批原话和阅读结果逐项对照，自行判断是否有变化。")
        return {key: "\n".join(lines) or "（无）" for key, lines in groups.items()}

    @staticmethod
    def _format_timestamp(value: Any) -> str:
        try:
            return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OSError, OverflowError):
            return "time-unknown"

    @staticmethod
    def _parse_response(content: str) -> dict[str, Any]:
        block = str(content or "").strip()
        candidates = [block]
        fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", block, re.DOTALL)
        if fenced:
            candidates.append(fenced.group(1))
        start = block.find("{")
        end = block.rfind("}")
        if start >= 0 and end > start:
            candidates.append(block[start:end + 1])
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(parsed, dict):
                return parsed
        raise MemoryReviewProtocolError("memory review response is not valid JSON")
