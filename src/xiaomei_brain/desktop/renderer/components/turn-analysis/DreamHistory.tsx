import { useTranslation } from "react-i18next";
import { Icon } from "../ui";
import { dateTime, elapsed } from "./types";
import type { Cycle, Navigate, Step } from "./memoryTypes";
import { MemoryList, SubjectLink } from "./MemoryRows";

function CycleHeader({cycle}: {cycle: Cycle}) {
  const { t } = useTranslation();
  return <div>
    <div className="insight-meta">
      <strong>{dateTime(cycle.started)}</strong>
      <span className={cycle.partial || cycle.status === "failed" ? "insight-warn" : "insight-state"}>
        {t(`memoryAnalysis.states.${cycle.partial && cycle.status === "completed" ? "partial" : cycle.status}`, cycle.status)}
      </span>
    </div>
    <div className="turn-metrics">
      {cycle.ended && <span>{t("memoryAnalysis.duration")} <b>{elapsed((cycle.ended - cycle.started) * 1000)}</b></span>}
      {cycle.calls != null ? <>
        <span>{t("turnAnalysis.calls")} <b>{cycle.calls}</b></span>
        <span>Tokens <b>{cycle.tokens?.toLocaleString()}</b></span>
      </> : <span>{t("memoryAnalysis.unmetered")}</span>}
    </div>
  </div>;
}

function Steps({steps}: {steps: Step[]}) {
  const { t } = useTranslation();
  return <dl className="insight-steps">
    {steps.map((s,i) => {
      const metrics = Object.entries(s.metrics || {}).filter(([key, n]) => n > 0 && !["tokens", "calls"].includes(key));
      return <div key={i}>
        <dt>{t(`memoryAnalysis.steps.${s.name}`, s.name)}</dt>
        <dd>{(s.status !== "completed" || !metrics.length) &&
          <span className={s.status === "failed" ? "insight-warn" : ""}>{t(`memoryAnalysis.states.${s.status}`, s.status)}</span>}
          {metrics.map(([key, n]) => <span key={key}>{t(`memoryAnalysis.metrics.${key}`, key)} <b>{n}</b></span>)}</dd>
      </div>;
    })}
  </dl>;
}

export function DreamHistory({ cycles, detail, open }: {cycles: Cycle[]; detail: boolean; open: Navigate}) {
  const {t} = useTranslation();
  if (!cycles.length) return <p className="turn-empty">{t("memoryAnalysis.empty")}</p>;
  if (!detail) return <><p className="turn-caption">{t("memoryAnalysis.cycleScope")}</p>
    {cycles.map(cycle => <button className="insight-row insight-cycle" key={cycle.id} type="button"
      onClick={() => open({view:"dream", ref:cycle.id})}>
      <CycleHeader cycle={cycle} /><Icon name="chevron-right" size={16} />
    </button>)}</>;
  const [cycle] = cycles;
  const total = cycle.phases?.reduce((n,p) => n + p.elapsed_ms, 0) || 0;
  return <>
    <div className="insight-hero">
      <CycleHeader cycle={cycle} />
      <p className="turn-caption">{t("memoryAnalysis.cycleScope")}</p>
      {total > 0 && <div className="insight-meter" aria-hidden>
        {cycle.phases?.map(p => <span key={p.name} className={p.name} style={{ flexGrow: p.elapsed_ms }} />)}
      </div>}
    </div>
    {cycle.legacy && <Steps steps={cycle.legacy} />}
    {cycle.phases?.map(p => <section key={p.name} className="insight-section insight-phase">
      <h3><i className={p.name} />{t(`memoryAnalysis.phases.${p.name}`)}
        {p.object && <SubjectLink obj={p.object} open={open} />}</h3>
      <div className="turn-metrics">
        <span>{t("memoryAnalysis.duration")} <b>{elapsed(p.elapsed_ms)}</b></span>
        <span>{t("turnAnalysis.calls")} <b>{p.calls}</b></span><span>Tokens <b>{p.tokens.toLocaleString()}</b></span>
      </div>
      <Steps steps={p.steps} />
      {p.errors.map((err,i) => <p className="insight-warn" key={i}>
        {t(`memoryAnalysis.steps.${err.step}`, err.step)} · {err.type}
      </p>)}
      {!!p.lookups?.length && <details className="insight-lookups" open>
        <summary>{t("memoryAnalysis.lookups")} · {p.lookups.length}</summary>
        {p.lookups.map((step,i) => <div key={i} className="insight-links">
          <span>{i+1}. {t(`memoryAnalysis.metrics.${step.tool}`, step.tool)}</span>
          {step.refs.map(ref => <button type="button" key={ref} className="insight-link"
            onClick={() => open({view:"source", ref})}><code>{ref}</code></button>)}
        </div>)}
      </details>}
      {!!p.rows.length && <><h4>{t("memoryAnalysis.committed")} · {p.rows.length}</h4>
        <MemoryList open={open} rows={p.rows} /></>}
    </section>)}
  </>;
}
