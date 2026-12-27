"""Consolidation is independent of how long a memory is retained."""

from __future__ import annotations


def ready_for_consolidation(item: dict) -> bool:
    return (
        int(item.get("reinforcement_count", 1)) >= 3
        or float(item.get("importance", 0.0)) >= 0.8
        or float(item.get("emotion_intensity", 0.0)) >= 0.85
    )
