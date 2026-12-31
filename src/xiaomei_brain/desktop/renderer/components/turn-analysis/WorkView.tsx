import { useTranslation } from "react-i18next";
import type { Location } from "./memoryTypes";
import { dateTime, elapsed, type TurnReport } from "./types";

export function WorkView({report, open}: {report: TurnReport; open: (item: Location) => void}) {
  const {t} = useTranslation();
  const {work, messages} = report;
  const files = work?.files ?? [];
  const reads = work?.reads ?? [];
  const checks = work?.checks ?? [];
  const receipts = work?.receipts ?? [];
  const steps = messages.filter(m => m.role === "tool");
  const outputs = files.filter(f => f.kind === "artifact");
  const inputs = files.filter(f => f.kind !== "artifact");
  const source = (ref: string) => <button type="button" className="turn-link" title={ref}
    onClick={() => open({view:"source", ref})}>{t("turnWork.source")} ›</button>;
  const kind = (key: string) => t("turnWork.types." + key, {defaultValue: t("turnWork.types.other")});
  const heading = (key: string, n: number) => <h4>{t("turnWork." + key)} <small>{n}</small></h4>;
  return <section className="turn-work">
    <p className="turn-caption">{t(work ? "turnWork.hint" : "turnWork.missing")}</p>
    {!!outputs.length && <>
      {heading("outputs", outputs.length)}
      {outputs.map(f => <div className="work-row" key={f.ref}>
        <div><strong>{f.name}</strong><small>{f.ref} · {t(f.revision ? "turnWork.updated" : "turnWork.created")}</small></div>
        <span data-ok={f.presented}>{t(f.presented ? "turnWork.presented" : "turnWork.registered")}</span>
        {f.archived && source(f.ref)}
      </div>)}
    </>}
    {receipts.map((r, i) => <div className="work-row" key={i}>
      <div>{t("turnWork.receipt")} {r.time ? dateTime(r.time) : null}</div>
      <span>{t(r.status === "delivered" ? "turnWork.delivered" : "turnWork.notDelivered")}</span>
    </div>)}
    {work && <>
      {heading("reads", reads.length)}
      {work.unresolved?.map(ref => <div key={ref} className="work-row">
        <div>{report.memories.find(m => m.id === ref)?.summary || ref}</div>
        <span data-ok={false}>{t("turnWork.pending")}</span>
        <button type="button" className="turn-link" onClick={() => open({view:"item", ref})}>
          {t("turnWork.linked")} {ref} ›</button>
      </div>)}
      {!reads.length && <p className="turn-caption">{t("turnWork.noReads")}</p>}
      {reads.map((r, i) => <div className="work-row" key={i}>
        <div><strong>{r.name || kind(r.kind)}</strong>
          <small>{[r.ref, r.section, r.times > 1 && t("turnWork.times", {n: r.times})].filter(Boolean).join(" · ")}</small>
          {r.memories?.map(ref => <button type="button" key={ref} className="turn-link"
            onClick={() => open({view:"item", ref})}>{t("turnWork.linked")} {ref} ›</button>)}
        </div>
        {r.name && <span>{kind(r.kind)}</span>}
        {r.ref && source(r.ref)}
      </div>)}
      {!!inputs.length && <>
        {heading("inputs", inputs.length)}
        {inputs.map(f => <div className="work-row" key={f.ref}>
          <div>{f.name}<small>{f.ref} · {kind(f.kind)}</small></div>
          <span>{t(reads.some(r => r.ref === f.ref) ? "turnWork.read" : "turnWork.received")}</span>
          {f.archived && source(f.ref)}
        </div>)}
      </>}
      {!!checks.length && <>
        {heading("checks", checks.length)}
        {checks.map((c, i) => <div className="work-row" key={i}>
          <div>{c.name || t("turnWork.types.document")}</div>
          <span data-ok={c.valid}>{t(c.valid ? "turnWork.valid" : "turnWork.invalid")}</span>
        </div>)}
        <p className="turn-caption">{t("turnWork.checkHint")}</p>
      </>}
    </>}
    {heading("steps", steps.length)}
    {!steps.length && <p className="turn-caption">{t("turnWork.noSteps")}</p>}
    {steps.map((step, i) => <div className="work-row" key={i}>
      <em>{String(i+1).padStart(2,"0")}</em>
      <div>{t("turnWork.actions." + step.name, {defaultValue: step.name || t("turnPerf.tool")})}</div>
      <span data-ok={step.status === "completed" || undefined}>
        {t("turnWork.status." + step.status, {defaultValue: t("turnWork.status.recorded")})}
      </span>
      <time>{step.duration_ms == null ? "—" : elapsed(step.duration_ms)}</time>
    </div>)}
    {!!(outputs.length || receipts.length) && <p className="turn-caption">{t("turnWork.receiptHint")}</p>}
  </section>;
}
