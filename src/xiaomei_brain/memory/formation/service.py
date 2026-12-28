"""Validate and persist memory candidates through one boundary."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

from .models import FormationResult, MemoryCandidate
from .policies import ready_for_consolidation
from ..evidence import artifact_snapshot_name, memory_ref, person_evidence_time, speaker_name
from .. import subjects
from ..evolution import Meaning, Revision, link_support
from ..recall import reply_only
from ..short_term import ShortTermMemoryCandidate, ShortTermMemoryStore
from ..scope import MemoryScope, conversation_owner

logger = logging.getLogger(__name__)


def _matches_excerpt(quote: str, text: str) -> bool:
    if quote in text:
        return True
    # A review can end a clause with a full stop where the speaker continued.
    body = quote.rstrip("。！？!?；;，,").rstrip()
    return bool(body and body != quote and re.search(re.escape(body) + r"(?=[，,。！？!?；;\s]|$)", text))


def _valid_until(day: str, statements: list[str]) -> float:
    """An inclusive local calendar day, not a retention policy or a guessed timestamp."""
    try:
        until = date.fromisoformat(day)
        date_text = rf"(?<!\d){until.year}(?:年0?{until.month}月0?{until.day}日|[-/]0?{until.month}[-/]0?{until.day}(?!\d))"
        if day != until.isoformat() or not any(re.search(date_text, s) for s in statements):
            raise ValueError
        return datetime.combine(until + timedelta(days=1), datetime.min.time()).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        raise subjects.InvalidBinding("unverified validity date") from None


class MemoryFormationService:
    """Own the short-term/long-term persistence decision."""

    VALID_OPERATIONS = {"ADD", "UPDATE", "MERGE", "REINFORCE", "DELETE", "NOOP"}
    VALID_RETENTION = {"short_term", "long_term"}
    LONG_TERM_SOURCES = {"dream", "task_completion", "manual", "insight", "learned"}

    def __init__(self, *, short_term: ShortTermMemoryStore, long_term: Any, conversation_db: Any = None) -> None:
        self.short_term = short_term
        self.long_term = long_term
        self.conversation_db = conversation_db

    def form_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        source: str,
        user_id: str,
        session_id: str = "",
        turn_id: str = "",
        default_importance: float = 0.5,
        evidence_by_turn: dict[str, tuple[tuple[str, str], ...]] | None = None,
        allowed_target_ids: set[int] | None = None,
        allowed_support_refs: set[str] | None = None,
        subject_links: list[dict] | None = None,
        changes: list[dict] | None = None,
        review_candidates: dict[str, dict] | None = None,
        review_subject_ids: set[int] | None = None,
        prior_sources: dict[str, dict] | None = None,
        review_messages: list[dict] | None = None,
        review_counts: dict[str, int] | None = None,
        embedder: Any = None,
    ) -> list[FormationResult]:
        if not isinstance(actions, list):
            return []
        if source == "immediate":
            # Only a review can change what we know about an object.
            subject_links = changes = None
        if not (actions or subject_links or changes):
            return []
        if self.conversation_db is not None and session_id:
            user_id = conversation_owner(self.conversation_db._get_conn(), user_id, session_id)
        if not user_id:
            return []
        results: list[FormationResult] = []
        accepted: list[tuple[dict[str, Any], FormationResult]] = []
        sources = {}
        if evidence_by_turn is None and self.conversation_db and session_id and turn_id:
            include_outputs = any(
                isinstance(raw, dict) and isinstance(raw.get("evidence"), list)
                and any(isinstance(s, str) and s.partition(":")[0] in {"artifact", "tool_result"}
                        for s in raw["evidence"])
                for raw in actions
            )
            try:
                sources = self.conversation_db.get_turn_evidence(
                    session_id, turn_id, user_id, include_outputs=include_outputs,
                )
            except Exception:
                logger.warning("[MemoryFormation] Turn evidence lookup failed", exc_info=True)
        if source == "immediate":
            actions = self._episode_actions(actions, sources)
            if not actions:
                return []
        owner = MemoryScope.from_key(user_id)
        messages = list(review_messages or ())
        links = subject_links if isinstance(subject_links, list) else []
        if evidence_by_turn is None and (source == "immediate" or any(
            isinstance(a, dict) and ("quote" in a or "valid_through" in a or "related_subject" in a)
            for a in actions
        )):
            for ref in sources.get("person", ()):
                message = self.conversation_db.get_user_message(int(ref[1]), session_id)
                if message:
                    messages.append(message)
        person_text = {("message", str(m["id"])): m["content"] or ""
                       for m in messages if m["role"] == "user"}
        # Independent aliases may be the only information in a turn. Resolve them
        # before claims so a new name and its alias refer to the same identity.
        deferred = []
        for link in links:
            if isinstance(link, dict) and "subject_id" not in link and "subject" in link:
                ok = subjects.review_link(self.short_term._get_conn(), owner, link, {}, messages)
                if review_counts is not None:
                    review_counts["updated" if ok else "rejected"] += 1
            else:
                deferred.append(link)
        ids = Counter(a["id"] for a in actions if isinstance(a, dict) and
                      isinstance(a.get("id"), str) and a["id"] and ":" not in a["id"])
        referenced = {ref[1:] for a in actions if isinstance(a, dict)
                      for ref in (a.get("subject_id"), a.get("related_subject_id"))
                      if isinstance(ref, str) and ref.startswith("@")}
        local = {}
        revisions = defaultdict(list)
        for change in changes if isinstance(changes, list) else ():
            if not isinstance(change, dict) or not isinstance(change.get("new"), str):
                continue
            revisions[change["new"]].append(change)
            if isinstance(change.get("old"), str):
                referenced.add(change["old"])
        # Track the last check reached by each proposed edge. An isolated
        # object is not a failure; a rejected relation is, even on an early exit.
        rejected_edges = {}
        for index, raw in enumerate(actions, 1):
            edge = (source == "turn_batch_review" and isinstance(raw, dict)
                    and bool(raw.get("related_subject") or raw.get("related_subject_id")))
            if edge:
                rejected_edges[index] = "invalid relation"
                if raw.get("nature") != "belief" or not raw.get("related_subject"):
                    continue
            if not isinstance(raw, dict) or raw.get("lifetime", "ongoing") != "ongoing":
                continue
            # Legacy calculations stay readable, but are never a new review decision.
            if source == "turn_batch_review" and raw.get("basis") == "calculated":
                continue
            key = raw.get("id") if isinstance(raw.get("id"), str) else ""
            raw = self._resolve_subjects(raw, local, review_candidates, owner, review_subject_ids)
            if raw is None:
                if edge:
                    rejected_edges[index] = "unknown or mismatched subject"
                continue
            if edge:
                rejected_edges[index] = "invalid turn or quote"
            action_session = session_id
            if "prior_event" in raw:
                prior_ref = raw["prior_event"]
                prior = (prior_sources or {}).get(prior_ref) if isinstance(prior_ref, str) else None
                quote = raw.get("quote")
                if edge:
                    rejected_edges[index] = "unverified or obsolete historical relation"
                if (not edge or not prior or raw.get("operation", "ADD") != "ADD"
                        or raw.get("type", "ADD") != "ADD" or raw.get("state", "current") != "current"
                        or raw.get("basis") != "stated" or raw.get("evidence") != ["person"]
                        or not isinstance(quote, str) or not quote.strip()
                        # or quote not in prior["content"]
                        or not _matches_excerpt(quote.strip(), prior["content"])
                        or revisions.get(key) or any(raw.get(k) for k in (
                            # "supersedes",  # Experiment: let the original evidence date decide.
                            "evidence_turn_ids", "context_quote", "corrects", "conflicts"))
                        or not subjects.missing_relation(self.short_term._get_conn(), owner, raw, quote,
                                                         prior["created_at"])):
                    continue
                action_session = prior["session_id"]
                evidence = (("message", str(prior["id"])),)
                person_text[evidence[0]] = prior["content"]
                raw = dict(raw, supported_by=[prior_ref])
            else:
                evidence = self._evidence_for_action(
                    raw, evidence_by_turn=evidence_by_turn, sources=sources,
                )
            if "quote" in raw:
                # A quote can narrow the authorized Turn, never search older messages.
                quote = raw["quote"]
                if not isinstance(quote, str) or not quote.strip():
                    continue
                # matches = {ref for ref in evidence if quote.strip() in person_text.get(ref, "")}
                matches = {ref for ref in evidence if _matches_excerpt(quote.strip(), person_text.get(ref, ""))}
                if len(matches) != 1:
                    logger.warning("[MemoryFormation] quote has no unique person source")
                    continue
                evidence = tuple(r for r in evidence if r not in person_text or r in matches)
            if raw.get("nature") == "event":
                selectors = raw.get("evidence")
                if isinstance(selectors, list) and "person" in selectors and selectors != ["person"]:
                    continue  # Do not attribute our own interpretation to the speaker.
                if source == "immediate" and selectors == ["person"]:
                    if len(evidence) != 1:
                        continue
                    original = person_text.get(evidence[0], "").strip()
                    if not original or ("quote" not in raw and len(original) > 300):
                        continue
                    # Keep a grounded summary. Older quote-only replies are still readable.
                    summary = raw.get("content")
                    if not isinstance(summary, str) or not summary.strip() or "quote" not in raw:
                        summary = f"对方原话：「{raw.get('quote', original).strip()}」"
                    raw = dict(raw, content=summary, structured_value={})
                elif source == "immediate" and selectors == ["agent"] and raw.get("content"):
                    raw = dict(raw, content=f"我当时的回复：{raw['content']}")
            if "context_quote" in raw:
                if (raw.get("nature") not in ("event", "belief")
                        or raw.get("evidence") != ["person"] or "quote" not in raw
                        or len(evidence) != 1 or evidence[0] not in person_text):
                    continue
                context = self._antecedent(session_id, evidence[0][1], raw["context_quote"])
                if not context:
                    continue
                evidence += (("context_message", context),)
            if evidence_by_turn is not None and not evidence:
                logger.warning(
                    "[MemoryFormation] rejected review action without valid evidence turns",
                )
                continue
            candidate = self._candidate_from_action(
                raw,
                source=source,
                user_id=user_id,
                session_id=action_session,
                evidence_refs=evidence,
                default_importance=default_importance,
            )
            if candidate is None:
                if edge:
                    rejected_edges[index] = "invalid relation fields"
                continue
            if edge:
                rejected_edges[index] = "unsupported relation evidence"
            if source == "turn_batch_review" and any(kind == "artifact" for kind, _ in evidence):
                # A snapshot proves only that a particular revision was produced.
                # Use the stored name, not a free-form claim about sending or receipt.
                if (len(evidence) != 1 or not candidate.meaning or candidate.meaning.nature != "event"
                        or candidate.operation != "ADD"):
                    continue
                name = artifact_snapshot_name(self.conversation_db._get_conn(), session_id, evidence[0][1])
                if not name:
                    continue
                candidate = replace(candidate, content=f"生成产物《{name}》，不代表已经送达。")
            if candidate.meaning and candidate.meaning.nature == "belief":
                meaning = candidate.meaning
                original = [r for r in evidence if r in person_text]
                if source == "turn_batch_review" and raw.get("valid_through") is not None:
                    try:
                        until = _valid_until(raw["valid_through"], [person_text[r] for r in original])
                    except subjects.InvalidBinding as exc:
                        logger.warning("[MemoryFormation] skipped unsupported validity date: %s", exc)
                        continue
                    candidate = replace(candidate, valid_until=until)
                if meaning.related_subject:
                    if (meaning.basis != "stated" or len(original) != 1 or owner.kind != "person"
                            or not self._grounded_relation(
                                raw, meaning, owner, original[0][1], person_text[original[0]],
                                session_id=action_session, review=source == "turn_batch_review",
                                events=allowed_support_refs,
                            )):
                        logger.warning("[MemoryFormation] relation needs direct person evidence")
                        continue
                if len(original) == 1:
                    candidate = replace(candidate, meaning=replace(
                        meaning, evidence_id=int(original[0][1])))
            target_memory_id = self._target_memory_id(raw)
            if edge:
                rejected_edges[index] = "invalid update target"
            if target_memory_id is not None and (
                allowed_target_ids is not None
                and target_memory_id not in allowed_target_ids
            ):
                logger.warning(
                    "[MemoryFormation] rejected target outside review candidates: %s",
                    target_memory_id,
                )
                continue
            if candidate.operation in {"UPDATE", "MERGE", "REINFORCE", "DELETE"}:
                if target_memory_id is None:
                    logger.warning(
                        "[MemoryFormation] rejected %s without target_memory_id",
                        candidate.operation,
                    )
                    continue
                if not self._target_is_related(
                    candidate,
                    target_memory_id,
                    embedder=embedder,
                ):
                    logger.warning(
                        "[MemoryFormation] rejected unrelated target #%s for %s",
                        target_memory_id,
                        candidate.operation,
                    )
                    continue
            try:
                linked = revisions.get(key, [])
                updates = self._revisions(linked, local, review_candidates)
                episode = candidate.meaning and candidate.meaning.nature == "event"
                if source == "turn_batch_review":
                    updates += self._inline_revisions(raw, review_candidates, evidence)
                    if not updates:
                        updates = self._scalar_conflicts(candidate, owner, review_candidates)
                if episode and updates and (linked or source != "turn_batch_review"):
                    raise subjects.InvalidBinding("episode corrections must cite the original inline")
                if updates and ((linked and ids[key] != 1) or not candidate.meaning
                                or candidate.operation != "ADD" or candidate.retention != "short_term"):
                    raise subjects.InvalidBinding("revision requires a unique evidenced ADD")
                if len({r.old for r in updates}) != len(updates):
                    raise subjects.InvalidBinding("multiple revisions for one previous belief")
                result = self.form(
                    candidate, source=source, user_id=user_id, session_id=action_session,
                    target_memory_id=target_memory_id, embedder=embedder, revisions=updates,
                )
            except subjects.InvalidBinding as exc:
                if edge:
                    rejected_edges[index] = "binding or revision rejected"
                logger.warning("[MemoryFormation] skipped binding: %s", exc)
                continue
            if result is not None:
                rejected_edges.pop(index, None)
                if ids[key] == 1:
                    result = replace(result, local_id=key)
                    if deferred or key in referenced:
                        conn = self.short_term._get_conn()
                        table = "memories0" if result.layer == "short_term" else "memories"
                        added = conn.execute(f"""SELECT id, memory_uid, scope_type, scope_id, nature
                            FROM {table} WHERE id=? AND scope_type=? AND scope_id=? AND status='active'""",
                                             (result.memory_id, *owner)).fetchone()
                        if added:
                            local[key] = dict(added, ref=memory_ref(result.memory_id, short=table == "memories0"))
                            subjects.describe(conn, [local[key]])
                if review_counts is not None and not episode:
                    review_counts["updated"] += len(updates)
                results.append(result)
                accepted.append((raw, result))
        if rejected_edges:
            if review_counts is not None:
                review_counts["rejected_relations"] = review_counts.get("rejected_relations", 0) + len(rejected_edges)
            for index, reason in rejected_edges.items():
                logger.warning("[MemoryFormation] relation rejected: action=%d reason=%s", index, reason)
        self._link_supports(accepted, owner, allowed_support_refs)
        if deferred:
            available = {**(review_candidates or {}), **local}
            for link in deferred:
                ok = subjects.review_link(self.short_term._get_conn(), owner, link, available, messages,
                                          review_subject_ids=review_subject_ids)
                if review_counts is not None:
                    review_counts["updated" if ok else "rejected"] += 1
        return results

    def _antecedent(self, session_id, message_id, quote):
        """Resolve a separate antecedent without expanding direct Turn evidence."""
        if not isinstance(quote, str) or not quote.strip() or not self.conversation_db:
            return None
        rows = self.conversation_db._get_conn().execute("""
            SELECT prior.id FROM messages current
            JOIN messages prior ON prior.session_id=current.session_id AND prior.user_id=current.user_id
            WHERE current.session_id=? AND current.id=? AND current.role='user'
              AND prior.role='user' AND prior.id<current.id AND instr(prior.content, ?) > 0
            LIMIT 2""", (session_id, message_id, quote.strip())).fetchall()
        return str(rows[0][0]) if len(rows) == 1 else None

    def _grounded_relation(self, raw, meaning, owner, message_id, text, *, session_id, review, events):
        conn = self.short_term._get_conn()
        if "quote" not in raw:
            if not review or raw.get("evidence") != ["person"]:
                return False
            # An exposed episode can point back to the very same person message.
            # Its summary, a neighbouring turn or a guessed memory ID cannot substitute for it.
            refs = raw.get("supported_by")
            if not (events and isinstance(refs, list) and any(
                isinstance(ref, str) and ref in events
                and person_evidence_time(conn, owner.id, ref, {message_id}) is not None
                for ref in refs
            )):
                return subjects.relation_in_statement(conn, owner, meaning, text, str(raw["content"]))
        # A verified antecedent can identify the target, never establish the action.
        target, ref = meaning.related_subject, meaning.related_subject_id
        if subjects.stated_target(conn, owner, target, ref, text):
            return True
        if not review or raw.get("evidence") != ["person"] or "quote" not in raw:
            return False
        if "context_quote" in raw and subjects.stated_target(
                conn, owner, target, ref, raw["context_quote"]):
            return True
        # A direct self-reference need not spell out the author's name. Never
        # treat the group owner, an arbitrary ID, or a UI label as the speaker.
        if ref or not self.conversation_db:
            return False
        name = speaker_name(self.conversation_db._get_conn(), owner, session_id, message_id)
        return bool(name and subjects.name_key(target) == subjects.name_key(name))

    @staticmethod
    def _inline_revisions(raw, candidates, evidence):
        """An ADD can cite existing claims directly, without a generated local id."""
        if raw.get("nature") == "event" and (raw.get("supersedes") or raw.get("conflicts")):
            raise subjects.InvalidBinding("later facts cannot replace an episode")
        if raw.get("nature") == "event" and raw.get("corrects", []) != []:
            refs = raw["corrects"]
            if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], str):
                raise subjects.InvalidBinding("expected one corrected episode")
            old = (candidates or {}).get(refs[0], {})
            if (old.get("nature") != "event" or not old.get("review_source")
                    or [mid for kind, mid in evidence if kind == "message"] != [old["review_source"]]
                    or (raw.get("evidence") == ["person"] and "quote" not in raw)):
                raise subjects.InvalidBinding("episode correction must cite the same reviewed message")
            return (Revision(refs[0], "corrects"),)
        result = []
        for relation in ("corrects", "supersedes", "conflicts"):
            refs = raw.get(relation, [])
            if not isinstance(refs, list):
                raise subjects.InvalidBinding("expected a list of prior belief references")
            for ref in refs:
                if (not isinstance(ref, str) or not ref.startswith(("m0:", "m1:"))
                        or not ref[3:].isdecimal() or candidates is None
                        or candidates.get(ref, {}).get("nature") != "belief"):
                    raise subjects.InvalidBinding("not an exposed prior belief")
                result.append(Revision(ref, relation, raw.get("same_aspect_reason", "")))
        return tuple(result)

    def _scalar_conflicts(self, candidate, owner, candidates):
        """A different single value in the same context warrants review, not replacement."""
        meaning = candidate.meaning
        value = candidate.structured_value
        if (owner.kind != "person" or not candidates or candidate.operation != "ADD" or not meaning
                or meaning.nature != "belief" or meaning.related_subject
                or meaning.basis == "inferred" or value.get("single") is not True
                or type(value.get("value")) not in (str, int, float)):
            return ()
        conn = self.short_term._get_conn()
        sid = subjects.identify(conn, owner, meaning.subject, meaning.subject_id)
        if not sid:
            return ()
        result = []
        for ref, item in candidates.items():
            if (item.get("nature") != "belief" or item.get("state") != "current"
                    or (item.get("scope_type"), item.get("scope_id")) != owner
                    or subjects.primary_ref(item) != f"s:{sid}"
                    or any(obj.get("role") == "related" for obj in item["subjects"])
                    or subjects.name_key(item["aspect"]) != subjects.name_key(meaning.aspect)):
                continue
            previous = item.get("structured_value")
            if not previous and ref.startswith("m1:") and item.get("memory_uid"):
                # Promotion preserves the UID, not a second copy of the structured value.
                row = conn.execute(
                    "SELECT structured_value FROM memories0 WHERE memory_uid=? AND scope_type=? "
                    "AND scope_id=? AND status='consolidated' AND consolidated_memory_id=?",
                    (item["memory_uid"], *owner, item["id"]),
                ).fetchone()
                previous = row[0] if row else None
            if isinstance(previous, str):
                try:
                    previous = json.loads(previous)
                except ValueError:
                    continue
            if (isinstance(previous, dict) and previous.get("single") is True
                    and type(previous.get("value")) in (str, int, float)
                    and isinstance(previous["value"], str) == isinstance(value["value"], str)
                    and previous["value"] != value["value"]
                    and {**previous, "value": value["value"]} == value):
                result.append(Revision(ref, "conflicts"))
        return tuple(result)

    @staticmethod
    def _episode_actions(actions, sources):
        """Reject old belief/edit instructions rather than relabel them as events."""
        episodes = []
        for action in actions:
            if not isinstance(action, dict) or action.get("nature") not in (None, "event"):
                continue
            if str(action.get("operation") or action.get("type") or "ADD").upper() != "ADD":
                continue
            if any(action.get(k, []) != [] for k in ("corrects", "supersedes", "conflicts")):
                continue
            if sources or "evidence" in action:
                # A real turn needs explicit evidence. WORK also uses execute_block
                # but its legacy untyped ADD has no conversation to cite.
                action = dict(action, nature="event")
            episodes.append(action)
        return episodes

    @staticmethod
    def _revisions(changes, local, candidates) -> tuple[Revision, ...]:
        result = []
        for change in changes:
            old = change.get("old")
            if not isinstance(old, str):
                raise subjects.InvalidBinding("missing previous belief")
            if old in local:
                old = local[old]["ref"]
            elif candidates is not None and old not in candidates:
                raise subjects.InvalidBinding("previous belief outside review candidates")
            result.append(Revision(old, change.get("relation"), change.get("same_aspect_reason", "")))
        return tuple(result)

    def _resolve_subjects(self, raw, local, candidates, owner, review_subject_ids=None):
        """A local @id always names the primary of a successful earlier belief."""
        if raw.get("nature") != "belief":
            return raw
        raw = dict(raw)
        for field in ("subject_id", "related_subject_id"):
            ref = raw.get(field, "")
            if ref in ("", "new", "unresolved"):
                continue
            if not isinstance(ref, str):
                return None
            if ref.startswith("@"):
                ref = subjects.primary_ref(local.get(ref[1:], {}))
                if not ref:
                    return None
                raw[field] = ref
            elif (candidates is not None and not any(
                    obj["id"] == ref for m in candidates.values() for obj in m.get("subjects", ()))
                    and not any(ref == f"s:{sid}" for sid in review_subject_ids or ())):
                return None
            # Experiment: a review can reuse a displayed ID without repeating
            # its name verbatim. Keep the generated wording in content and quote.
            name_field = field.removesuffix("_id")
            conn = self.short_term._get_conn()
            if candidates is not None:
                # if not subjects.identify(conn, owner, raw.get(name_field), ref):
                #     return None
                sid = subjects.resolve(conn, owner, ref)
                if sid is None:
                    return None
                raw[name_field] = conn.execute("SELECT name FROM subjects WHERE id=?", (sid,)).fetchone()[0]
            elif not isinstance(raw.get(name_field), str) or not subjects.identify(
                    conn, owner, raw[name_field], ref):
                return None
        return raw

    @staticmethod
    def local_refs(results: list[FormationResult]) -> dict[str, str | None]:
        local: dict[str, str | None] = {}
        for result in results:
            if key := result.local_id:
                local[key] = (memory_ref(result.memory_id, short=result.layer == "short_term")
                              if key not in local else None)
        return local

    def _link_supports(
        self,
        accepted: list[tuple[dict[str, Any], FormationResult]],
        owner: MemoryScope,
        allowed_refs: set[str] | None,
    ) -> None:
        # Resolve local IDs only after the batch; never interpret them as database IDs.
        local = self.local_refs([result for _, result in accepted])
        corrected = {raw["corrects"][0]: memory_ref(result.memory_id, short=True)
                     for raw, result in accepted if raw.get("nature") == "event"
                     and result.operation == "UPDATE" and raw.get("corrects")}
        events = [raw for raw, _ in accepted if raw.get("nature") == "event"
                  and isinstance(raw.get("quote"), str) and raw["quote"].strip()]
        for raw, result in accepted:
            refs = raw.get("supported_by")
            if raw.get("nature") != "belief":
                continue
            # Only infer support for one verified, enclosing person quote.
            # Sharing a Turn alone says nothing about the relationship.
            quote = raw.get("quote")
            if (refs is None and allowed_refs is None and raw.get("evidence") == ["person"]
                    and isinstance(quote, str) and quote.strip()):
                matches = [e for e in events if e.get("evidence") == ["person"]
                           and quote.strip() in e["quote"]]
                if len(matches) == 1:
                    refs = [matches[0].get("id")]
            if not isinstance(refs, list):
                continue
            belief = memory_ref(result.memory_id, short=result.layer == "short_term")
            for key in refs:
                if not isinstance(key, str):
                    continue
                event = key if allowed_refs and key in allowed_refs else local.get(key)
                if event:
                    link_support(self.short_term._get_conn(), owner, corrected.get(event, event), belief)

    def form(
        self,
        candidate: MemoryCandidate,
        *,
        source: str,
        user_id: str,
        session_id: str = "",
        target_memory_id: int | None = None,
        embedder: Any = None,
        revisions: tuple[Revision, ...] = (),
    ) -> FormationResult | None:
        if candidate.operation == "NOOP" or not candidate.content.strip():
            return None
        if MemoryScope.from_key(user_id) != (candidate.scope_type, candidate.scope_id):
            raise ValueError("candidate is outside the current memory scope")
        if candidate.retention == "long_term" and candidate.operation == "ADD":
            memory_id = self.long_term.store(
                content=candidate.content,
                source=source,
                tags=[candidate.tag] if candidate.tag else None,
                importance=candidate.importance,
                user_id=user_id,
                scene_tags=list(candidate.scenes),
                mem_type="common",
                confidence=candidate.confidence,
                event_time=candidate.event_time,
                event_time_end=candidate.event_time_end,
                valid_until=candidate.valid_until,
                meaning=candidate.meaning,
                evidence_refs=candidate.evidence_refs,
            )
            return FormationResult(
                "long_term", memory_id, candidate.operation, candidate.content,
                candidate.scope_type, candidate.scope_id,
            )

        short_candidate = ShortTermMemoryCandidate(
            content=candidate.content,
            kind=candidate.tag or "event",
            scope_type=candidate.scope_type,
            scope_id=candidate.scope_id,
            person_id=user_id if candidate.scope_type == "person" else "",
            session_id=session_id,
            confidence=candidate.confidence,
            importance=candidate.importance,
            emotion_intensity=candidate.emotion_intensity,
            structured_value=candidate.structured_value,
            meaning=candidate.meaning,
            revisions=revisions,
            evidence_refs=candidate.evidence_refs,
            formation_source=source,
            event_time=candidate.event_time,
            event_time_end=candidate.event_time_end,
            valid_until=candidate.valid_until,
        )
        short_id = self.short_term.apply_action(
            short_candidate,
            operation=candidate.operation,
            target_memory_id=target_memory_id,
            embedder=embedder or self._short_term_embedder,
        )
        corrected = revisions and candidate.meaning and candidate.meaning.nature == "event"
        return FormationResult(
            "short_term", short_id, "UPDATE" if corrected else candidate.operation, candidate.content,
            candidate.scope_type, candidate.scope_id,
        )

    def _short_term_embedder(
        self,
        texts: list[str],
        *,
        source: str = "memory.short_term.write",
    ) -> list[list[float]]:
        method = getattr(self.long_term, "_embed_batch", None)
        if not callable(method):
            return []
        try:
            return list(method(texts, source=source) or [])
        except TypeError:
            return list(method(texts) or [])

    def consolidate_for_dream(self, *, cutoff: float | None = None) -> dict[str, Any]:
        """Consolidate stable memories, retaining all other candidates.

        The cutoff freezes the memory set seen by one dream. New memories that
        arrive while dreaming remain untouched until the next dream.
        """
        import time

        dream_cutoff = time.time() if cutoff is None else float(cutoff)
        rows = self.short_term._get_conn().execute(
            """SELECT * FROM memories0
               WHERE status = 'active' AND created_at <= ?
                 AND (valid_until IS NULL OR valid_until > ?)
                 AND scope_type IN ('person', 'agent', 'workspace', 'world')
                 AND (scope_type = 'person' OR scope_verified = 1)
               ORDER BY created_at ASC""",
            (dream_cutoff, dream_cutoff),
        ).fetchall()
        consolidated = 0
        created = 0
        reused = 0
        retained = 0
        material: list[str] = []
        self_citations = reply_only(self.short_term._get_conn(), [dict(r) for r in rows], short=True)
        for raw in rows:
            item = dict(raw)
            if item["id"] in self_citations:
                retained += 1
                continue
            owner = MemoryScope(item["scope_type"], item["scope_id"])
            try:
                owner.checked()
            except ValueError:
                retained += 1
                continue
            if not ready_for_consolidation(item):
                retained += 1
                if (
                    float(item.get("importance", 0.0)) >= 0.65
                    or float(item.get("emotion_intensity", 0.0)) >= 0.6
                ) and owner.kind in {"agent", "world"} and len(material) < 20:
                    material.append(str(item.get("content") or ""))
                continue
            user_id = owner.key
            meaning = Meaning.parse(item)
            # A typed memory keeps its own identity across tiers. Same text at a
            # different point in time is not evidence of the same occurrence.
            try:
                existing = self.long_term._get_conn().execute(
                    """SELECT id FROM memories
                       WHERE scope_type = ? AND scope_id = ? AND status = 'active' AND valid_until IS ?
                         AND (memory_uid = ?
                           OR (? IS NULL AND nature IS NULL AND TRIM(content) = TRIM(?)))
                       ORDER BY created_at ASC LIMIT 1""",
                    (*owner, item["valid_until"], item["memory_uid"], item["memory_uid"], item["content"]),
                ).fetchone()
                if existing:
                    memory_id = int(existing["id"])
                    conn = self.short_term._get_conn()
                    with subjects.writing(conn):
                        changed = conn.execute(
                            """UPDATE memories
                               SET importance = MAX(importance, ?),
                                   confidence = MAX(COALESCE(confidence, 0), ?),
                                   strength = MIN(0.95, strength + 0.1 * (1.0 - strength)),
                                   last_strengthen = ?
                               WHERE id = ? AND scope_type = ? AND scope_id = ? AND status = 'active'
                                 AND valid_until IS ? AND memory_uid IS ?""",
                            (
                                float(item.get("importance", 0.5)),
                                float(item.get("confidence", 0.7)),
                                dream_cutoff,
                                memory_id, *owner, item["valid_until"], item["memory_uid"],
                            ),
                        )
                        if not changed.rowcount:
                            raise subjects.InvalidBinding("target changed during consolidation")
                        self.short_term.finish_promotion(conn, item, memory_id)
                    reused += 1
                else:
                    memory_id = self.long_term.store(
                        content=item["content"],
                        source="dream",
                        tags=[item.get("kind") or "event"],
                        importance=float(item.get("importance", 0.5)),
                        user_id=user_id,
                        mem_type="common",
                        confidence=float(item.get("confidence", 0.7)),
                        event_time=item.get("event_time"),
                        event_time_end=item.get("event_time_end"),
                        meaning=meaning,
                        memory_uid=item["memory_uid"],
                        valid_from=item["valid_from"],
                        valid_until=item["valid_until"], promote_from=item,
                    )
                    created += 1
            except subjects.InvalidBinding:
                # A concurrent correction or promotion won. Never revive the snapshot.
                retained += 1
                continue
            consolidated += 1
            if owner.kind in {"agent", "world"} and len(material) < 20:
                material.append(str(item.get("content") or ""))
        return {
            "consolidated": consolidated,
            "created": created,
            "reused": reused,
            "retained": retained,
            "expired": 0,
            "material": material,
        }

    def _candidate_from_action(
        self,
        raw: dict[str, Any],
        *,
        source: str,
        user_id: str,
        session_id: str,
        evidence_refs: tuple[tuple[str, str], ...],
        default_importance: float,
    ) -> MemoryCandidate | None:
        if not isinstance(raw, dict):
            return None
        operation = str(raw.get("operation") or raw.get("type") or "ADD").upper()
        if operation not in self.VALID_OPERATIONS:
            return None
        content = str(raw.get("content") or "").strip()
        if operation == "NOOP" or not content:
            return None
        if len("".join(content.split())) < 6 and not (
            raw.get("nature") == "belief" and any(c.isalnum() for c in content)
        ):
            logger.warning(
                "[MemoryFormation] rejected incomplete memory fragment: %r",
                content,
            )
            return None

        requested_scope = str(raw.get("scope_type") or "").strip().lower()
        if requested_scope == "session":
            logger.info(
                "[MemoryFormation] ignored session context; conversation history owns it: %s",
                content[:80],
            )
            return None
        # "self" describes participation. Generated text has no publication rights.
        scope_type, scope_id = MemoryScope.from_key(user_id)

        retention = str(raw.get("retention") or "").strip().lower()
        if source == "turn_batch_review" or (source == "immediate" and raw.get("nature") == "event"):
            retention = "short_term"
        elif retention not in self.VALID_RETENTION:
            retention = "long_term" if source in self.LONG_TERM_SOURCES else "short_term"
        confidence = self._clamp(raw.get("confidence"), 0.7)
        importance = self._clamp(raw.get("importance"), default_importance)
        emotion = self._clamp(raw.get("emotion_intensity"), 0.0)
        scenes = raw.get("scenes") if isinstance(raw.get("scenes"), list) else []
        structured = raw.get("structured_value")
        if not isinstance(structured, dict):
            structured = {}
        try:
            meaning = Meaning.parse(raw)
        except ValueError as exc:
            logger.warning("[MemoryFormation] rejected invalid meaning: %s", exc)
            return None
        if meaning and (not raw.get("evidence") or not evidence_refs):
            return None
        if meaning and meaning.nature == "belief":
            # A reply can document our own words, but cannot independently
            # establish an external fact, calculation or observation.
            selectors = raw["evidence"]
            if all(ref == "agent" for ref in selectors):
                return None
            if meaning.basis == "stated" and "person" not in selectors:
                return None
            if meaning.basis == "inferred" and source != "turn_batch_review":
                return None
        event_time, event_time_end = self._evidence_time_range(evidence_refs, session_id)
        return MemoryCandidate(
            content=content,
            operation=operation,
            tag=str(raw.get("kind") or raw.get("tag") or "event").strip(),
            retention=retention,
            scope_type=scope_type,
            scope_id=scope_id,
            confidence=confidence,
            importance=importance,
            emotion_intensity=emotion,
            scenes=tuple(str(item).strip() for item in scenes if str(item).strip())[:3],
            structured_value=structured,
            meaning=meaning,
            evidence_refs=evidence_refs,
            event_time=event_time,
            event_time_end=event_time_end,
        )

    @staticmethod
    def _target_memory_id(raw: dict[str, Any]) -> int | None:
        value = raw.get("target_memory_id") if isinstance(raw, dict) else None
        if isinstance(value, str):
            value = value.removeprefix("m0:")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _evidence_for_action(
        raw: dict[str, Any],
        *,
        evidence_by_turn: dict[str, tuple[tuple[str, str], ...]] | None,
        sources: dict[str, list[tuple[str, str]]],
    ) -> tuple[tuple[str, str], ...]:
        """The model selects sources; only server-resolved references can be stored."""
        requested = raw.get("evidence")
        if "evidence" in raw and (
            not isinstance(requested, list)
            or not all(isinstance(s, str) and s for s in requested)
        ):
            return ()
        if evidence_by_turn is not None:
            turns = raw.get("evidence_turn_ids")
            if not isinstance(turns, list) or not turns or any(
                not isinstance(t, str) or t not in evidence_by_turn for t in turns
            ):
                return ()
            if len(turns) != 1 and any(s.startswith("artifact:") for s in (requested or ())):
                return ()
            sources = {}
            for turn in turns:
                for speaker, mid in evidence_by_turn[turn]:
                    kind = "artifact" if speaker.startswith("artifact:") else "message"
                    sources.setdefault(speaker, []).append((kind, mid))
        if requested is None:
            # Legacy actions: dialogue provenance only, never all tools or files.
            refs = [r for kind in ("person", "agent", "message") for r in sources.get(kind, ())]
        else:
            refs = []
            for selector in requested:
                matches = sources.get(selector, ())
                # A bare output kind is unambiguous only with one candidate.
                if not matches or (selector not in {"person", "agent"} and len(matches) != 1):
                    return ()
                refs.extend(matches)
        return tuple(dict.fromkeys(refs))

    def _target_is_related(
        self,
        candidate: MemoryCandidate,
        target_memory_id: int,
        *,
        embedder: Any = None,
    ) -> bool:
        existing = self.short_term.get_active(target_memory_id)
        if not existing:
            return False
        if (
            existing.get("scope_type") != candidate.scope_type
            or existing.get("scope_id") != candidate.scope_id
        ):
            return False
        # The legacy UPDATE/MERGE path rewrites the full text in place. Never
        # repurpose an existing evidence or support link for a different claim.
        previous = Meaning.parse(existing)
        if previous or candidate.meaning:
            if (candidate.operation != "REINFORCE" or not previous
                    or previous.nature != "belief" or candidate.meaning != previous):
                return False
            if (not candidate.evidence_refs or self.short_term.has_evidence(
                    target_memory_id, candidate.evidence_refs)
                    or not candidate.meaning.matches_binding(
                        self.short_term._get_conn(), MemoryScope(candidate.scope_type, candidate.scope_id),
                        existing["memory_uid"])):
                return False
            return self.short_term.normalize_content(candidate.content) == existing["normalized_content"]
        if candidate.operation == "DELETE":
            return True
        old_content = str(existing.get("content") or "")
        if candidate.operation == "REINFORCE" and not candidate.content.strip():
            return True
        try:
            if callable(embedder):
                vectors = embedder([old_content, candidate.content])
                if len(vectors) == 2:
                    score = self.short_term._cosine_similarity(vectors[0], vectors[1])
                    threshold = 0.68 if candidate.operation == "REINFORCE" else 0.42
                    return score >= threshold
        except Exception:
            pass
        old_chars = set(self.short_term.normalize_content(old_content))
        new_chars = set(self.short_term.normalize_content(candidate.content))
        lexical = len(old_chars & new_chars) / max(1, len(old_chars | new_chars))
        threshold = 0.35 if candidate.operation == "REINFORCE" else 0.18
        return lexical >= threshold

    @staticmethod
    def _clamp(value: Any, default: float) -> float:
        try:
            return max(0.0, min(float(value), 1.0))
        except (TypeError, ValueError):
            return default

    def _evidence_time_range(
        self,
        evidence_refs: tuple[tuple[str, str], ...],
        session_id: str,
    ) -> tuple[float | None, float | None]:
        """Derive event time only from trusted sources.

        Model-written dates are deliberately ignored: a memory may summarize
        several messages, so its factual time is the source range, while
        ``created_at`` remains the later formation time.
        """
        if self.conversation_db is None:
            return None, None
        timestamps: list[float] = []
        getter = getattr(self.conversation_db, "get_message_created_at", None)
        if not callable(getter):
            return None, None
        for evidence_type, evidence_id in evidence_refs:
            try:
                if evidence_type == "artifact":
                    value = self.conversation_db.get_artifact_evidence_time(evidence_id, session_id)
                elif evidence_type in {"message", "tool_result"}:
                    value = getter(int(evidence_id), session_id)
                else:
                    continue
            except Exception as exc:
                logger.debug(
                    "[MemoryFormation] evidence timestamp lookup failed for %s: %s",
                    evidence_id,
                    exc,
                )
                value = None
            if value is not None:
                timestamps.append(float(value))
        if not timestamps:
            return None, None
        return min(timestamps), max(timestamps)
