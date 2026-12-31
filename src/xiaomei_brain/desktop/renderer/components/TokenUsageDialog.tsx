import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useCoreStore } from "../store";
import type { TokenUsageBreakdown, TokenUsageTotals } from "../types";
import { formatTokens, useTokenUsage } from "../usage";
import { Icon } from "./ui";

type Period = "today" | "seven_days" | "month";
type View = "byCategory" | "byModel" | "inputComposition";
type Slice = {
  id: string;
  name: string;
  note?: string;
  tokens: number;
  usage?: TokenUsageBreakdown;
  phases?: Slice[];
};

const format = new Intl.NumberFormat().format;
const dreamOrder = ["dream0", "dream1", "dream2", "dream"];
const colors = ["#12b390", "#7688d9", "#efb462", "#55b6d0", "#de897e", "#92a2b6", "#b893cf", "#84b975"];
const color = (index: number) => colors[index] ?? `hsl(${index * 137.5} 48% 56%)`;

function share(tokens: number, total: number) {
  const percent = total > 0 ? 100 * tokens / total : 0;
  if (percent > 0 && percent < 0.1) return "<0.1%";
  return `${Number(percent.toFixed(1))}%`;
}

function byActivity(rows: TokenUsageBreakdown[], label: (key: string) => string, dreamName: string) {
  const phases: Slice[] = [];
  const items: Slice[] = [];
  for (const usage of rows) {
    const id = usage.category || "other";
    const target = dreamOrder.includes(id) ? phases : items;
    target.push({ id, name: label(id), tokens: usage.total_tokens, usage });
  }
  if (phases.length) {
    phases.sort((a, b) => dreamOrder.indexOf(a.id) - dreamOrder.indexOf(b.id));
    const sum = { calls: 0, input_tokens: 0, output_tokens: 0, total_tokens: 0 };
    for (const { usage } of phases) {
      if (!usage) continue;
      sum.calls += usage.calls;
      sum.input_tokens += usage.input_tokens;
      sum.output_tokens += usage.output_tokens;
      sum.total_tokens += usage.total_tokens;
    }
    items.push({ id: "dreamTotal", name: dreamName, tokens: sum.total_tokens, usage: sum, phases });
  }
  return items.sort((a, b) => b.tokens - a.tokens);
}

function byInput(totals: TokenUsageTotals, label: (key: string) => string): Slice[] {
  const components: [string, number][] = [
    ["messages", totals.message_input_tokens],
    ["system", totals.system_input_tokens],
    ["tools", totals.tool_input_tokens],
    ["skills", totals.skill_input_tokens],
    ["workspace", totals.workspace_input_tokens],
  ];
  const missing = totals.input_tokens - components.reduce((sum, [, value]) => sum + value, 0);
  if (missing > 0) components.push(["unknown", missing]);
  return components.map(([id, tokens]) => ({ id, name: label(id), tokens })).sort((a, b) => b.tokens - a.tokens);
}

function UsageRing({ rows, total, calls, active, onHover }: {
  rows: Slice[]; total: number; calls?: number; active?: string; onHover: (id?: string) => void;
}) {
  const { t } = useTranslation();
  const selected = rows.find(row => row.id === active);
  const pieces = rows.filter(row => row.tokens > 0).length;
  let offset = 0;
  return (
    <div className="usage-ring" aria-hidden="true">
      <svg viewBox="0 0 220 220" onMouseLeave={() => onHover(undefined)}>
        {!total && <circle cx="110" cy="110" r="92" fill="none" stroke="var(--ui-bg-tertiary)" strokeWidth="24" />}
        {rows.map((row, index) => {
          if (!row.tokens || !total) return null;
          const ratio = row.tokens / total;
          const start = offset;
          offset += ratio;
          const gap = pieces > 1 ? Math.min(0.005, ratio / 6) : 0;
          const dim = selected && selected !== row;
          return (
            <circle key={row.id} cx="110" cy="110" r="92" fill="none" pathLength="1"
              transform="rotate(-90 110 110)" stroke={color(index)} opacity={dim ? 0.28 : 1}
              strokeWidth={selected === row ? 30 : 24} strokeDasharray={`${ratio - gap} 1`}
              strokeDashoffset={-start - gap / 2} onMouseEnter={() => onHover(row.id)} />
          );
        })}
      </svg>
      <div>
        <strong>{selected ? share(selected.tokens, total) : calls == null ? formatTokens(total) : format(calls)}</strong>
        <span>{selected?.name ?? (calls == null ? t("usage.inputTokens") : t("usage.modelCalls"))}</span>
      </div>
    </div>
  );
}

function Breakdown({ rows, total, calls, detailed }: {
  rows: Slice[]; total: number; calls?: number; detailed: boolean;
}) {
  const { t } = useTranslation();
  const [active, setActive] = useState<string>();
  const [expanded, setExpanded] = useState(false);

  const hasCalls = calls != null;

  function line(row: Slice, index: number, nested = false) {
    const open = Boolean(row.phases && (expanded || detailed));
    return (
      <div key={row.id} className={nested ? "usage-phase" : ""}>
        <div className={`usage-row${active === row.id ? " is-current" : ""}`}
          onMouseEnter={() => setActive(nested ? "dreamTotal" : row.id)}
          onMouseLeave={() => setActive(undefined)}>
          <span className="usage-row-name">
            {!nested && <i style={{ backgroundColor: color(index) }} />}
            {row.phases && !detailed ? (
              <button type="button" aria-expanded={open} onClick={() => setExpanded(!expanded)}>
                {row.name}<Icon name={open ? "chevron-down" : "chevron-right"} size={15} />
              </button>
            ) : <span title={row.name}>{row.name}{row.note && <small>{row.note}</small>}</span>}
          </span>
          {row.usage && <span>{format(row.usage.calls)}</span>}
          {row.usage && detailed && <>
            <span>{format(row.usage.input_tokens)}</span>
            <span>{format(row.usage.output_tokens)}</span>
          </>}
          <strong>{format(row.tokens)}</strong>
          <span>{share(row.tokens, total)}</span>
        </div>
        {open && row.phases?.map((phase, i) => line(phase, i, true))}
      </div>
    );
  }

  return (
    <div className={`usage-distribution${detailed ? " is-detailed" : ""}${hasCalls ? "" : " is-input"}`}>
      {!detailed && <UsageRing rows={rows} total={total} calls={calls} active={active} onHover={setActive} />}
      <div className="usage-legend">
        <div className="usage-row usage-row-header">
          <span>{t("usage.item")}</span>
          {hasCalls && <span>{t("usage.calls")}</span>}
          {hasCalls && detailed && <><span>{t("usage.input")}</span><span>{t("usage.output")}</span></>}
          <span>Tokens</span>
          <span>{t("usage.share")}</span>
        </div>
        {rows.map((row, index) => line(row, index))}
      </div>
    </div>
  );
}

function Overview({ totals }: { totals: TokenUsageTotals }) {
  const { t } = useTranslation();
  return (
    <div className="usage-overview">
      <div className="usage-total">
        <div>{t("usage.total")}<span>{t("usage.subtitle")}</span></div>
        <strong>{format(totals.total_tokens)}</strong> <span>Tokens</span>
        <p>{t("usage.estimatedNotice", { reported: format(totals.exact_calls), estimated: format(totals.estimated_calls) })}</p>
      </div>
      <div className="usage-flow">
        <div>
          <span>{t("usage.input")} <strong>{format(totals.input_tokens)}</strong></span>
          <span>{t("usage.output")} <strong>{format(totals.output_tokens)}</strong></span>
        </div>
        <div className="usage-split" aria-hidden="true">
          <i style={{ flexGrow: totals.input_tokens }} />
          <i style={{ flexGrow: totals.output_tokens }} />
        </div>
        <p>{t("usage.cached")} <strong>{format(totals.cached_input_tokens)}</strong>
          {totals.input_tokens > 0 && <span>{t("usage.cacheShare", { value: share(totals.cached_input_tokens, totals.input_tokens) })}</span>}
        </p>
      </div>
    </div>
  );
}

export function TokenUsageDialog({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation();
  const [period, setPeriod] = useState<Period>("today");
  const [view, setView] = useState<View>("byCategory");
  const [details, setDetails] = useState(false);
  const activeAgentId = useCoreStore(state => state.activeAgentId || "");
  const activeAgent = useCoreStore(state => state.agents.find(item => item.id === state.activeAgentId));
  const sessionId = useCoreStore(state => state.activeSessionByAgent[state.activeAgentId || ""] || "");
  const { summary, loading, error, refresh } = useTokenUsage(activeAgentId, sessionId);
  const totals = summary?.periods[period];
  const breakdown = summary?.breakdowns?.[period] ?? (period === "today" ? summary : null);
  const session = summary?.current_session;
  const firstRecorded = summary?.first_recorded_at ? new Date(summary.first_recorded_at * 1000).toLocaleString() : "";
  const isInput = view === "inputComposition";
  const items = isInput && totals
    ? byInput(totals, id => t(`usage.component.${id}`))
    : view === "byModel"
      ? (breakdown?.models || []).map(usage => ({
          id: `${usage.provider}/${usage.model}`, name: usage.model || usage.provider || t("usage.category.other"),
          note: usage.model ? usage.provider : undefined, tokens: usage.total_tokens, usage,
        }))
      : byActivity(breakdown?.categories || [], id => t(`usage.category.${id}`, id), t("usage.dreamTotal"));

  return (
    <div className="usage-dialog-backdrop" onMouseDown={onClose}>
      <section className="usage-dialog" role="dialog" aria-modal="true" aria-labelledby="usage-title"
        onMouseDown={event => event.stopPropagation()}
        onKeyDown={event => { if (event.key === "Escape") onClose(); }}>
        <header className="usage-dialog-header">
          <div className="usage-heading">
            <h2 id="usage-title">{t("usage.title")}</h2>
            <span>{activeAgent?.name || t("usage.agent")}</span>
          </div>
          <div className="usage-period-tabs">
            {(["today", "seven_days", "month"] as const).map(item => (
              <button key={item} type="button" aria-pressed={period === item} onClick={() => setPeriod(item)}>
                {t(`usage.period.${item}`)}
              </button>
            ))}
          </div>
          <div className="usage-dialog-header-actions">
            <button type="button" disabled={loading} onClick={() => void refresh()} title={t("common.refresh")} aria-label={t("common.refresh")}>
              <Icon name="refresh" size={16} />
            </button>
            <button type="button" autoFocus onClick={onClose} title={t("common.close")} aria-label={t("common.close")}>
              <Icon name="x" size={18} />
            </button>
          </div>
        </header>

        <div className="usage-dialog-body" aria-busy={loading}>
          {loading && !summary && <div className="usage-dialog-state" role="status">{t("usage.loading")}</div>}
          {error && <div className="usage-dialog-state is-error" role="alert">{error}</div>}
          {totals && (
            <>
              <Overview totals={totals} />
              <div className="usage-views">
                {(["byCategory", "byModel", "inputComposition"] as const).map(item => (
                  <button type="button" key={item} aria-pressed={view === item} onClick={() => setView(item)}>
                    {t(`usage.${item}`)}
                  </button>
                ))}
                {isInput ? <span>{t("usage.inputHint")}</span> :
                  <button className="usage-show-details" type="button" onClick={() => setDetails(!details)}>
                    <Icon name={details ? "chart-bar" : "file-text"} size={15} />
                    {t(details ? "usage.showChart" : "usage.showDetails")}
                  </button>}
              </div>
              {totals.calls && items.length ? (
                <Breakdown key={`${activeAgentId}:${view}:${period}`} rows={items}
                  total={isInput ? totals.input_tokens : totals.total_tokens}
                  calls={isInput ? undefined : totals.calls} detailed={!isInput && details} />
              ) : <div className="usage-dialog-state">{t("usage.empty")}</div>}
            </>
          )}
        </div>

        {summary && (
          <footer className="usage-footer">
            {sessionId && session && (
              <div className="usage-session" title={t("usage.sessionHint")}>
                <span>{t("usage.currentSession")}</span>
                <strong>{format(session.total_tokens)} Tokens</strong>
                <span>{t("usage.callCount", { count: session.calls })}</span>
                {session.estimated_calls > 0 && <span>{t("usage.sessionEstimate", { count: session.estimated_calls })}</span>}
              </div>
            )}
            <span>{firstRecorded ? t("usage.since", { value: firstRecorded }) : t("usage.noRecords")}</span>
          </footer>
        )}
      </section>
    </div>
  );
}
