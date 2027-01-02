"""Short-lived evidence of a conversation's progress, not an intent or a memory."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ..memory.evidence import visible_message_text
from .reply import public_reply

if TYPE_CHECKING:
    from ..consciousness.event_hub import DomainEvent


@dataclass(frozen=True)
class RealtimeTurn:
    person: str
    turn_id: str
    request: str
    presented: tuple[str, ...] = ()
    status: str = "running"
    reply: str = ""
    ended_at: float = 0

    def observe(self, event: DomainEvent, now: float) -> RealtimeTurn:
        if event.name == "artifact.presented":
            name = str(event.payload.get("name") or event.payload.get("id") or "")[:96]
            if name and name not in self.presented:
                return replace(self, presented=(*self.presented, name)[-5:])
            return self
        status = event.payload.get("status")
        text = public_reply(str(event.payload.get("text") or "")) if status == "complete" else ""
        return replace(self, status=status if status in ("complete", "interrupted") else "error",
                       ended_at=now, reply=visible_message_text(text, "assistant").strip()[:800])

    def render(self, progress: dict | None = None) -> str:
        if self.status == "running":
            lines = ["【正在处理的实时对话】尚未结束，下面的输入已在处理，不是无人接手的新任务。"]
        else:
            state = {"complete": "本轮已结束", "interrupted": "本轮已中断", "error": "本轮出错"}
            lines = [f"【最近的对话结果】{state[self.status]}，不等于事情已办妥。"]
        if self.request:
            lines.append("对方输入：" + self.request)
        if self.reply:
            lines.append("当时的回复（节选）：" + self.reply)
        if self.presented:
            lines.append("已登记到会话的产物（不代表对方已查看）：" + "、".join(self.presented))
        if progress and progress.get("turn_id") == self.turn_id:
            if progress.get("status") == "waiting_user":
                lines.append("正在等对方回应或审批。")
            tools = [item for item in progress.get("items", ()) if item.get("type") == "tool"]
            labels = {"running": "执行中", "complete": "已执行", "error": "出错"}
            if tools:
                lines.append("最近工具：" + "；".join(
                    f"{str(t.get('name', ''))[:64]}（{labels.get(t.get('status'), '未知')}）"
                    for t in tools[-6:]
                ))
        return "\n".join(lines)
