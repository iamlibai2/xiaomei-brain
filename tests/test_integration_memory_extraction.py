"""Legacy extraction still honors explicit lifetime and exact relation references.

The former global ``extract_periodic`` integration suite was replaced by
``test_memory_review.py`` because reviews are now scoped to Person + Session,
write ``memories0``, preserve evidence and use durable checkpoints.
"""

from unittest.mock import MagicMock

from xiaomei_brain.memory.extractor import MemoryExtractor


def test_legacy_does_not_classify_memories_by_runtime_keywords():
    extractor = object.__new__(MemoryExtractor)
    extractor.ltm = MagicMock()
    extractor.formation_service = None
    extractor.ltm.recall.return_value = []
    extractor.ltm.store.return_value = 9
    text = "已约定：工具不可用时暂时停止发布，路径不存在时通知负责人。"
    ids, mapping = extractor._execute_json_actions(
        {"actions": [{"type": "ADD", "content": text},
                     {"type": "ADD", "content": "只记录这一次", "lifetime": "task"}]},
        source="manual", importance=0.5, user_id="test_user",
    )
    assert ids == [9] and mapping == {text: 9}
    extractor.ltm.store.assert_called_once()


def test_legacy_relations_do_not_link_by_prefix_or_first_vector_hit():
    extractor = object.__new__(MemoryExtractor)
    extractor.ltm = MagicMock()
    extractor.ltm.VALID_RELATION_TYPES = {"contrast"}
    shared = "同一段文字" * 12
    mapping = {shared + "甲": 1, shared + "乙": 2, "丙": 3}
    rel = {"from": shared + "乙", "to": "丙", "type": "contrast"}
    extractor._execute_json_relation(rel, mapping, "test_user")
    assert extractor.ltm.add_relation.call_args.kwargs["source_id"] == 2
    assert extractor.ltm.add_relation.call_args.kwargs["target_id"] == 3
    extractor.ltm.recall.return_value = [{"id": 4, "content": "相似但不同", "user_id": "test_user"}]
    extractor._execute_json_relation(dict(rel, to="丁"), mapping, "test_user")
    extractor.ltm.add_relation.assert_called_once()


def test_numeric_relation_indexes_are_ignored_without_breaking_memory_formation():
    extractor = object.__new__(MemoryExtractor)
    extractor.ltm = MagicMock()

    extractor._execute_json_relation(
        {"from": 0, "to": 1, "type": "contrast"},
        {"已经形成的短期记忆": 42},
        "test_user",
    )

    extractor.ltm.recall.assert_not_called()
    extractor.ltm.add_relation.assert_not_called()


def test_non_object_relation_is_ignored():
    extractor = object.__new__(MemoryExtractor)
    extractor.ltm = MagicMock()

    extractor._execute_json_relation("invalid", {}, "test_user")

    extractor.ltm.recall.assert_not_called()
    extractor.ltm.add_relation.assert_not_called()
