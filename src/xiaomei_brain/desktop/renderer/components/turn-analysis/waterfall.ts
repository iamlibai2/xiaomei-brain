import type { TFunction } from "i18next";
import type { VectorTraceRecord } from "../../types";
import { elapsed, type TurnReport } from "./types";

type Span = {
  label: string;
  kind: "prep" | "model" | "vector" | "tool" | "wait" | "background" | "event";
  at?: number;
  ms?: number;
  estimated?: boolean;
  failed?: boolean;
  detail?: string;
  trace?: VectorTraceRecord;
  modelId?: string;
  first?: number;
  last?: number;
};

export const secondsBetween = (from?: number, to?: number) =>
  from && to && to >= from ? (to - from) * 1000 : undefined;

export function waterfall(report: TurnReport, t: TFunction) {
  const { prep, messages, models, vectors, overlap } = report;
  const asked = messages.find(m => m.role === "user")?.time;
  const answered = messages.slice().reverse().find(m => m.role === "assistant")?.time;
  const calls = models.filter(m => m.category === "conversation");
  const firstRequest = calls[0]?.request_at;
  const firstText = calls.find(m => m.first_text_at)?.first_text_at;
  const spans: Span[] = [];
  if (asked) spans.push({ kind: "event", label: t("turnPerf.question"), at: asked });
  if (prep) {
    spans.push(
      { kind: "prep", label: t("turnPerf.context"), at: prep.started_at, ms: prep.ready_ms },
      { kind: "prep", label: t("turnPerf.discovery"), at: prep.execution_at, ms: prep.execution_ms },
      { kind: "prep", label: t("turnPerf.recall"), at: prep.memory_at, ms: prep.memory_ms },
    );
    if (prep.consciousness_at) spans.push({ kind: "prep", label: t("turnPerf.render"),
      at: prep.consciousness_at, ms: prep.consciousness_ms });
    if (prep.execution_wait_ms) spans.push({ kind: "wait", label: t("turnPerf.join"),
      at: prep.wait_at, ms: prep.execution_wait_ms });
  }
  for (const trace of vectors) {
    const ms = trace.metadata?.total_ms;
    const timed = typeof ms === "number" && ms >= 0;
    const queue = trace.metadata?.queue_ms;
    spans.push({
      kind: "vector", trace, failed: trace.status === "error",
      label: t(trace.phase === "embedding" ? "turnPerf.embed" : "turnPerf.search") + " · " + trace.source,
      at: trace.created_at - (timed ? ms / 1000 : 0), ms: timed ? ms : undefined, estimated: timed,
      detail: typeof queue === "number" ? t("turnPerf.queued", { time: elapsed(queue) }) : undefined,
    });
  }
  models.forEach((m, i) => {
    const at = m.request_at ?? m.created_at;
    spans.push({
      kind: "model", label: (i + 1) + " · " + m.model, modelId: m.id, at, estimated: !m.request_at,
      ms: m.status === "running" ? undefined : m.latency_ms, first: m.first_text_at, last: m.last_text_at,
      failed: m.status !== "completed" && m.status !== "running",
      detail: [m.category, m.status, ...(m.tool_call_names ?? [])].filter(Boolean).join(" · "),
    });
  });
  for (const m of messages) {
    if (m.role !== "tool") continue;
    const obs = m.timing;
    const label = m.name ?? t("turnPerf.tool");
    const executed = obs?.execution_at != null;
    const status = t("turnWork.status." + (m.status ?? "recorded"), {defaultValue: t("turnWork.status.recorded")});
    if (obs?.approval_ms && obs.approval_at) {
      spans.push({ kind: "wait", label: t("turnPerf.approval") + " · " + label,
        at: obs.approval_at, ms: obs.approval_ms });
    }
    spans.push({
      kind: "tool", label: executed ? label : label + " · " + status,
      at: executed ? obs.execution_at : obs?.started_at ?? m.time,
      ms: executed ? obs.execution_ms : !obs?.started_at ? undefined : m.duration_ms,
      failed: !["completed", "recorded"].includes(m.status ?? "recorded"),
      detail: status + (m.duration_ms != null ? " · " + t("turnPerf.whole", { time: elapsed(m.duration_ms) }) : ""),
    });
  }
  if (answered) spans.push({ kind: "event", label: t("turnPerf.answer"), at: answered });
  for (const other of overlap?.slice(0, 50) ?? []) {
    if (!asked || !answered) break;
    const at = Math.max(asked, other.end - other.duration_ms / 1000);
    spans.push({ kind: "background", label: t("turnPerf.other") + " · " + other.category,
      at, ms: secondsBetween(at, Math.min(other.end, answered)), estimated: true,
      detail: t("turnPerf.overlapOnly") });
  }
  spans.sort((a, b) => (a.at ?? Infinity) - (b.at ?? Infinity));
  const origin = spans.find(row => row.at)?.at ?? 0;
  const length = Math.max(1, ...spans.map(row => row.at ? (row.at - origin) * 1000 + (row.ms ?? 0) : 0));
  return { spans, origin, length, total: secondsBetween(asked, answered),
    before: secondsBetween(asked, firstRequest), first: secondsBetween(asked, firstText) };
}
