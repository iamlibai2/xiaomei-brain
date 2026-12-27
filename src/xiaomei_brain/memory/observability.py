"""Safe, transport-neutral projections of memories used during a turn."""

from __future__ import annotations

from typing import Any, Iterable

from .evidence import memory_ref


def build_memory_references(
    memories: Iterable[dict[str, Any]],
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return public references for memories made available to one answer.

    The projection excludes embeddings, ranking internals, private narratives,
    and model reasoning.  It contains only memory text already injected into
    the conversational context and a small amount of provenance.
    """
    references: list[dict[str, Any]] = []
    seen: set[str] = set()
    for memory in memories:
        if not isinstance(memory, dict):
            continue
        content = _clean_text(memory.get("content"), 280)
        if not content:
            continue
        memory_layer = (
            "short_term" if memory.get("memory_layer") == "short_term" else "long_term"
        )
        memory_id = memory_ref(memory.get("id"), short=memory_layer == "short_term")
        identity = f"{memory_layer}:{memory_id or _normalized_text(content)}"
        if identity in seen:
            continue
        seen.add(identity)
        references.append({
            "id": memory_id,
            "summary": content,
            "source": _clean_text(
                memory.get("source") or memory.get("formation_source"), 40,
            ),
            "memory_type": _clean_text(memory.get("type") or memory.get("kind"), 40),
            "tags": [
                cleaned
                for tag in (memory.get("tags") or [])
                if (cleaned := _clean_text(tag, 40))
            ][:5],
            "created_at": _number(memory.get("created_at")),
            "memory_layer": memory_layer,
            "memory_scope": (
                "agent"
                if memory.get("memory_scope") == "agent"
                or memory.get("scope_type") == "agent"
                else "person"
            ),
        })
        if len(references) >= max(1, limit):
            break
    return references


def _normalized_text(value: Any) -> str:
    return "".join(str(value or "").strip().lower().split())


def list_person_memory_views(
    longterm_memory: Any,
    person_id: str,
    *,
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """Return bounded, public long-term memory cards for one Person."""
    rows = longterm_memory.list_person_memories(
        person_id,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(rows) > limit
    memories = []
    for row in rows[:limit]:
        summary = _card_summary(row)
        if not _is_complete_memory_summary(summary):
            continue
        memories.append({
            "id": memory_ref(row.get("id")),
            "summary": summary,
            "source": _clean_text(row.get("source"), 40),
            "memory_type": _clean_text(row.get("type"), 40),
            "tags": [
                cleaned
                for tag in (row.get("tags") or [])
                if (cleaned := _clean_text(tag, 40))
            ][:8],
            "created_at": _number(row.get("created_at")),
            "updated_at": _number(row.get("created_at")),
            "last_accessed": _number(row.get("last_accessed")),
            "memory_scope": (
                "agent" if row.get("memory_scope") == "agent" else "person"
            ),
        })
    return memories, has_more


def list_person_short_term_memory_views(
    short_term_memory: Any,
    person_id: str,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return the active memories0 projection visible to one Person."""
    memories: list[dict[str, Any]] = []
    for row in short_term_memory.list_for_person(person_id, limit=limit):
        summary = _card_summary(row)
        if not _is_complete_memory_summary(summary):
            continue
        memories.append({
            "id": memory_ref(row.get("id"), short=True),
            "summary": summary,
            "source": _clean_text(row.get("formation_source"), 40) or "short_term",
            "memory_type": _clean_text(row.get("kind"), 40),
            "tags": [],
            "created_at": _number(row.get("created_at")),
            # Short-term last_seen changes only on formation, merge or
            # reinforcement; unlike long-term last_accessed, recall does not
            # mutate it. It is therefore a truthful content update time.
            "updated_at": _number(row.get("last_seen_at")),
            "last_accessed": _number(row.get("last_seen_at")),
            "expires_at": _number(row.get("valid_until")),
            "reinforcement_count": int(row.get("reinforcement_count") or 1),
            "memory_layer": "short_term",
            "memory_scope": (
                "agent" if row.get("scope_type") == "agent" else "person"
            ),
        })
    return memories


def _card_summary(row: dict) -> str:
    content = _clean_text(row.get("content"), 500)
    if (content and not _is_complete_memory_summary(content) and row.get("nature") == "belief"
            and row.get("subject") and row.get("aspect")):
        return _clean_text(f'{row["subject"]} · {row["aspect"]}：{content}', 500)
    return content


def _clean_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").replace("\x00", "").split())
    return text[:limit]


def _is_complete_memory_summary(value: str) -> bool:
    """Keep UI cards useful without encoding language-specific phrases.

    Very short fragments such as an isolated subject and verb are extraction
    debris rather than independently understandable memories. Six visible
    characters still allows concise facts while rejecting those fragments.
    """
    compact = "".join(str(value or "").split())
    return len(compact) >= 6


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0
