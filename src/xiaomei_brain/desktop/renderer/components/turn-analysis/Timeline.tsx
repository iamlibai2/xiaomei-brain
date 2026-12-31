import { useTranslation } from "react-i18next";
import type { ReactNode } from "react";
import { formatTokens } from "../../usage";
import { Icon } from "../ui";
import type { Drill, TurnReport } from "./types";
import { elapsed } from "./types";

interface Point {
  time?: number;
  title: string;
  value?: string;
  state?: "warn" | "neutral";
  body?: ReactNode;
}

function TextPreview({ text }: { text: string }) {
  if (!text) return null;
  if (text.length <= 130) return <p>{text}</p>;
  return <details><summary>{text.slice(0, 110)}…</summary><pre>{text}</pre></details>;
}

export function Timeline({ report, open, viewCall, recall }: {
  report: TurnReport;
  open: (value: Drill) => void;
  viewCall: (id: string, view: "model" | "prompt") => void;
  recall: () => void;
}) {
  const { t } = useTranslation();
  const { prep, models, activities, messages, vectors } = report;
  const first = messages.find(m => m.role === "user");
  const points: Point[] = [];
  if (prep || report.memories.length || vectors.length) {
    points.push({
      time: undefined, title: t("turnAnalysis.prepare"),
      value: prep ? elapsed(prep.ready_ms) : undefined,
      body: <>
        {prep && <div className="turn-metrics">
          <span>{t("turnAnalysis.memoryTime")} <b>{elapsed(prep.memory_ms)}</b></span>
          <span>{t("turnAnalysis.parallel")} <b>{elapsed(prep.execution_ms)}</b></span>
          <span>{t("turnAnalysis.wait")} <b>{elapsed(prep.execution_wait_ms)}</b></span>
        </div>}
        <div className="turn-actions">
          <button type="button" onClick={recall}>{t("turnAnalysis.memory")} · {report.memories.filter(row => row.shown).length}
            <Icon name="chevron-right" size={14} /></button>
          {models.length > 0 && <button type="button" onClick={() => open({ view: "execution" })}>{t("menu.executionAnalysis")}</button>}
        </div>
      </>,
    });
  }
  const events: Point[] = [];
  models.forEach((model, index) => {
    events.push({
      time: model.created_at,
      title: t("turnAnalysis.call", { number: index + 1, model: model.model || model.provider }),
      value: model.latency_ms ? elapsed(model.latency_ms) : undefined,
      state: model.status === "failed" || model.error ? "warn" : undefined,
      body: <>
        <div className="turn-metrics">
          <span>{t(`usage.category.${model.category || "other"}`, model.category)}</span>
          <span>{t(`modelTrace.status.${model.status}`, model.status)}</span>
          {model.total_tokens > 0 && <span>{formatTokens(model.total_tokens)} Tokens</span>}
          {model.tool_call_names.length > 0 && <span>{t("turnAnalysis.requested")} {model.tool_call_names.join(" · ")}</span>}
        </div>
        {model.error && <TextPreview text={model.error} />}
        <div className="turn-actions">
          <button type="button" onClick={() => viewCall(model.id, "model")}>{t("menu.modelContext")}</button>
          <button type="button" onClick={() => viewCall(model.id, "prompt")}>{t("menu.promptAnalysis")}</button>
        </div>
      </>,
    });
  });
  for (const message of messages) {
    const tool = message.role === "tool";
    if (message === first) continue;
    events.push({
      time: message.time,
      title: tool ? t("turnAnalysis.tool", { name: message.name || message.call_id || "—" }) :
        t(message.role === "assistant" ? "turnAnalysis.answer" : "turnAnalysis.followup"),
      value: message.duration_ms != null ? elapsed(message.duration_ms) : undefined,
      state: tool ? ["completed", "recorded"].includes(message.status ?? "recorded") ? "neutral" : "warn" : undefined,
      body: <>
        {tool && <span className="turn-caption">{t("turnWork.status." + message.status,
          { defaultValue: t("turnWork.status.recorded") })}</span>}
        <TextPreview text={message.text} />
      </>,
    });
  }
  for (const item of activities) {
    events.push({ time: item.time, title: item.title, body: <TextPreview text={item.summary} /> });
  }
  // Model timestamps record request start, message timestamps record storage.
  points.push(...events.sort((a, b) => (a.time ?? Infinity) - (b.time ?? Infinity)));
  return <>
    {!models.length && <p className="turn-caption">{t("turnAnalysis.noModel")}</p>}
    {!prep && !!models.length && <button type="button" className="turn-link" onClick={() => open({ view: "execution" })}>
      {t("menu.executionAnalysis")}<Icon name="chevron-right" size={14} /></button>}
    <ol className="turn-timeline">
      {points.map((point, index) =>
        <li key={index} className={point.state ? "is-" + point.state : ""}>
          <time>{point.time ? new Date(point.time * 1000).toLocaleTimeString([], { hour12: false }) : "—"}</time>
          <div>
            <header><strong>{point.title}</strong>{point.value && <span>{point.value}</span>}</header>
            {point.body}
          </div>
        </li>)}
    </ol>
    {vectors.length > 0 && <details className="turn-vectors">
      <summary>{t("menu.vectorTrace")} · {vectors.length}</summary>
      {vectors.map(item => <button type="button" key={item.id} onClick={() => open({ view: "vector", trace: item })}>
        <span>{t(`vectorTrace.source.${item.source.replaceAll(".", "_")}`, item.source)}</span>
        <span>{item.query || item.phase}</span><Icon name="chevron-right" size={14} />
      </button>)}
    </details>}
  </>;
}
