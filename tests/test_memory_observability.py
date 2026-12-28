from xiaomei_brain.memory.observability import (
    build_memory_references,
    list_person_memory_views,
    list_person_short_term_memory_views,
)


def test_memory_reference_projection_is_bounded_and_safe() -> None:
    references = build_memory_references([
        {
            "id": 7,
            "content": "  李白希望先完善独立 Agent。  ",
            "source": "immediate",
            "type": "common",
            "tags": ["产品方向", "desktop"],
            "created_at": 123.5,
            "score": 0.98,
            "effective_strength": 0.9,
            "embedding": [1.0, 2.0],
            "raw_stream": "private",
        },
    ])

    assert references == [{
        "id": "m1:7",
        "summary": "李白希望先完善独立 Agent。",
        "source": "immediate",
        "memory_type": "common",
        "tags": ["产品方向", "desktop"],
        "created_at": 123.5,
        "memory_layer": "long_term",
        "memory_scope": "person",
    }]


def test_memory_reference_projection_marks_short_term_agent_memory() -> None:
    references = build_memory_references([{
        "id": 4,
        "content": "The Agent learned to avoid over-designing settings.",
        "formation_source": "turn_batch_review",
        "kind": "self_insight",
        "scope_type": "agent",
        "created_at": 20,
        "memory_layer": "short_term",
    }])

    assert references[0]["id"] == "m0:4"
    assert references[0]["memory_layer"] == "short_term"
    assert references[0]["memory_scope"] == "agent"


def test_person_memory_projection_is_bounded_and_omits_internal_fields() -> None:
    class FakeMemory:
        def list_person_memories(self, person_id, *, limit, offset):
            assert person_id == "person-1"
            assert (limit, offset) == (2, 3)
            return [
                {
                    "id": 8,
                    "content": "  一条可以展示的长期记忆。 ",
                    "source": "periodic",
                    "type": "common",
                    "tags": ["关系"] * 10,
                    "created_at": 10,
                    "last_accessed": 12,
                    "embedding": [1.0],
                    "user_id": "person-1",
                },
                {
                    "id": 9,
                    "content": "下一条只用于判断是否还有更多。",
                },
            ]

    memories, has_more = list_person_memory_views(
        FakeMemory(),
        "person-1",
        limit=1,
        offset=3,
    )

    assert memories == [{
        "id": "m1:8",
        "summary": "一条可以展示的长期记忆。",
        "source": "periodic",
        "memory_type": "common",
        "tags": ["关系"] * 8,
        "created_at": 10.0,
        "updated_at": 10.0,
        "last_accessed": 12.0,
        "memory_scope": "person",
    }]
    assert has_more is True


def test_short_term_projection_exposes_review_source_and_update_time() -> None:
    class FakeShortTermMemory:
        def list_for_person(self, person_id, *, limit):
            assert person_id == "person-1"
            assert limit == 5
            return [{
                "id": 4,
                "content": "The person prefers concise status updates.",
                "kind": "preference_signal",
                "formation_source": "turn_batch_review",
                "created_at": 10,
                "last_seen_at": 20,
                "expires_at": 30,
                "reinforcement_count": 2,
            }]

    memories = list_person_short_term_memory_views(
        FakeShortTermMemory(),
        "person-1",
        limit=5,
    )

    assert memories == [{
        "id": "m0:4",
        "summary": "The person prefers concise status updates.",
        "source": "turn_batch_review",
        "memory_type": "preference_signal",
        "tags": [],
        "created_at": 10.0,
        "updated_at": 20.0,
        "last_accessed": 20.0,
        "expires_at": 0.0,
        "reinforcement_count": 2,
        "memory_layer": "short_term",
        "memory_scope": "person",
    }]


def test_short_term_projection_marks_agent_self_memory() -> None:
    class FakeShortTermMemory:
        def list_for_person(self, person_id, *, limit):
            return [{
                "id": 9,
                "content": "I should not invent personal history to create rapport.",
                "kind": "self_correction",
                "scope_type": "agent",
                "formation_source": "turn_batch_review",
                "created_at": 10,
                "last_seen_at": 25,
                "expires_at": 30,
            }]

    memory = list_person_short_term_memory_views(
        FakeShortTermMemory(), "person-1", limit=5,
    )[0]
    assert memory["memory_scope"] == "agent"
    assert memory["updated_at"] == 25.0


def test_person_memory_projection_shows_short_memories() -> None:
    class FakeMemory:
        def list_person_memories(self, person_id, *, limit, offset):
            return [{
                "id": 1,
                "content": "已到账",
                "source": "immediate",
                "created_at": 10,
                "last_accessed": 20,
            }]

    memories, has_more = list_person_memory_views(
        FakeMemory(),
        "person-1",
        limit=10,
    )

    assert [m["summary"] for m in memories] == ["已到账"]
    assert has_more is False
