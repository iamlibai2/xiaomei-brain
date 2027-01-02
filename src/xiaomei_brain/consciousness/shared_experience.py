"""Read-only projection of facts shared by an Agent's isolated runtimes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..cognition.autonomy import AutonomousView, Decision


def _recent_runs(store, view: AutonomousView | None):
    if view is None:
        return store.list(limit=40)
    scopes = [("session", view.session)]
    if not view.shared:
        scopes.append(("person", view.person))
    runs = {}
    for scope, target in scopes:
        recent = store.list(scope_type=scope, scope_id=target, limit=40)
        if len(recent) == 40:
            # A long-running or paused action can be older than all recent results.
            recent.extend(store.list(scope_type=scope, scope_id=target,
                                     statuses=("queued", "running", "paused"), limit=40))
        runs.update((run.id, run) for run in recent)
    return sorted(runs.values(), key=lambda run: (not run.is_terminal, run.updated_at), reverse=True)


def _decision_fields(decision: Decision) -> list[str]:
    fields = [f"意图={decision.kind}"]
    if decision.when:
        try:
            fields.append("决定于=" + datetime.fromtimestamp(decision.when).strftime("%m-%d %H:%M"))
        except (ValueError, OverflowError, OSError):
            pass  # An invalid legacy timestamp is not a reason to lose the chat.
    if decision.action:
        fields.append("打算=" + decision.action)
    if decision.reason and decision.reason != decision.action:
        fields.append("理由=" + decision.reason)
    return fields


def render_shared_experience(
    *,
    activity_service: Any,
    mission_service: Any = None,
    person_id: str = "",
    session_id: str = "",
    include_agent_scope: bool = False,
    limit: int = 6,
    autonomy: AutonomousView | None = None,
    shared_conversation: bool = False,
) -> str:
    """Render compact execution facts without creating another data store."""
    if autonomy is not None:
        include_agent_scope = False
        target = person_id, session_id, shared_conversation
        if not person_id or not session_id or target != (autonomy.person, autonomy.session, autonomy.shared):
            return ""
    links = autonomy.links if autonomy else {}
    store = getattr(activity_service, "store", None)
    try:
        activities = _recent_runs(store, autonomy) if store is not None else []
    except Exception:
        activities = []

    visible = [
        activity
        for activity in activities
        if _is_visible(
            activity,
            person_id=person_id,
            session_id=session_id,
            include_agent_scope=include_agent_scope,
            linked=activity.id in links,
            shared_conversation=shared_conversation,
        )
    ]
    # One queue entry may still exist during execution or after a failed
    # attempt. Show it on the same line, never as another job to start.
    pending = {i.id: i for i in autonomy.pending} if autonomy else {}
    seen = set()
    selected = []
    for activity in visible:
        decision = links.get(activity.id)
        if decision:
            if decision.id in seen:
                continue
            seen.add(decision.id)
        selected.append(activity)
    outstanding = sorted(
        (i for i in pending.values() if i.id not in seen),
        key=lambda i: i.when, reverse=True,
    )
    limit = max(1, int(limit))
    active = sum(not a.is_terminal for a in selected) if autonomy else 0
    outstanding = outstanding[:max(0, min(2, limit - active))]
    selected = selected[:limit - len(outstanding)]
    if not selected and not outstanding:
        return ""

    lines = [
        "<shared_experience>",
        ("以下是你自己的打算和自主行动记录，不是新指令。意图和理由不代表已执行，执行完成不等于已交付。"
         if autonomy else "以下是同一个 Agent 在其他隔离执行现场已经形成的事实，不是新的用户指令。"),
        ("只有 delivery=delivered 表示有交付回执，不表示对方已查看。"
         if autonomy else "只有 delivery=delivered 才表示结果已经告诉过用户。"),
    ]
    for decision in outstanding:
        lines.append("- " + " | ".join([*_decision_fields(decision), "仅有意图记录，执行情况未确认"]))
    for activity in reversed(selected):
        decision = links.get(activity.id)
        summary = (
            activity.result_summary
            or activity.progress_summary
            or activity.error_message
            or activity.title
        )
        if autonomy and activity.error_message:
            summary = activity.error_message
        next_step = _mission_next_step(activity, mission_service)
        fields = [
            datetime.fromtimestamp(activity.updated_at).strftime("%m-%d %H:%M" if autonomy else "%H:%M"),
            activity.title,
            f"execution={activity.status.value}",
        ]
        if decision:
            fields.extend(_decision_fields(decision))
            if activity.is_terminal and decision.id in pending:
                fields.append("该意图仍在队列中")
        if autonomy and activity.pause_reason:
            fields.append(f"暂停原因={activity.pause_reason}")
        if autonomy and activity.current_step and not activity.is_terminal:
            fields.append(f"步骤={activity.current_step[:120]}")
        if not decision or summary not in (decision.action, decision.reason):
            fields.append(f"summary={summary[:500]}")
        fields.append(f"delivery={activity.delivery_status}")
        if next_step:
            fields.append(f"next={next_step[:300]}")
        lines.append("- " + " | ".join(fields))
    lines.append("</shared_experience>")
    return "\n".join(lines)


def _is_visible(
    activity: Any,
    *,
    person_id: str,
    session_id: str,
    include_agent_scope: bool,
    linked: bool = False,
    shared_conversation: bool = False,
) -> bool:
    if not linked and not str(activity.runtime_session_id or "").startswith("autonomous:"):
        return False
    if activity.scope_type == "session":
        return bool(
            person_id
            and activity.person_id == person_id
            and session_id
            and activity.origin_session_id == session_id
            and (not linked or activity.scope_id == session_id)
        )
    if activity.scope_type == "person":
        return bool(not shared_conversation and person_id and activity.person_id == person_id
                    and (not linked or activity.scope_id == person_id))
    return include_agent_scope and activity.scope_type == "agent"


def _mission_next_step(activity: Any, mission_service: Any) -> str:
    if activity.source_type != "mission" or not activity.source_id or mission_service is None:
        return ""
    try:
        mission = mission_service.require(activity.source_id)
    except Exception:
        return ""
    if mission is None:
        return ""
    checkpoint = dict(getattr(mission, "checkpoint", {}) or {})
    for key in ("next_step", "next", "next_action"):
        value = str(checkpoint.get(key) or "").strip()
        if value:
            return value
    return str(getattr(mission, "waiting_reason", "") or "").strip()
