import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Icon } from "../ui";
import type { TurnReport } from "./types";
import type { Navigate } from "./memoryTypes";

export function RecallView({ report, open }: { report: TurnReport; open: Navigate }) {
  const { t } = useTranslation();
  const [filter, setFilter] = useState<"all" | "shown" | "omitted" | "unverified">("all");
  const [query, setQuery] = useState("");
  const rows = report.memories;
  const shown = rows.filter(row => row.shown).length;
  const unverified = rows.filter(row => row.reason === "unverified").length;
  const counts = { all: rows.length, shown, omitted: rows.length - shown - unverified, unverified };
  const subjects = new Map(rows.flatMap(row => (row.objects ?? []).map(obj => [obj.id, obj.name] as const)));
  const layers = new Map<string, number>();
  const sections = new Map<string, number>();
  for (const row of rows) {
    const layer = row.kind === "synthesis" || row.kind === "experience" ? row.kind :
      row.id.startsWith("m0:") ? "short" : "long";
    const label = row.section ?? t(`turnAnalysis.kinds.${row.kind || "other"}`, t("turnAnalysis.kinds.other"));
    layers.set(layer, (layers.get(layer) || 0) + 1);
    if (row.shown) sections.set(label, (sections.get(label) || 0) + 1);
  }
  const find = query.trim().toLowerCase();
  const items = rows.filter(row => {
    if (filter !== "all" && filter !== (row.shown ? "shown" : row.reason === "unverified" ? "unverified" : "omitted")) return false;
    return !find || [row.id, row.subject, row.summary, row.aspect, row.source, row.kind, row.section,
      row.objects?.map(obj => obj.id + " " + obj.name).join(" "), row.refs?.join(" ")].join(" ").toLowerCase().includes(find);
  });
  return <div className="turn-recall">
    <p className="turn-caption">{t(report.prep ? "turnAnalysis.recallHelp" : "turnAnalysis.oldRecall")}</p>
    {!!rows.length && <dl className="turn-breakdown">
      {!!subjects.size && <><dt>{t("turnAnalysis.subjects")}</dt><dd>
        {Array.from(subjects, ([id, name]) =>
          <button type="button" key={id} title={id} aria-pressed={query === id}
            onClick={() => setQuery(query === id ? "" : id)}>{name}</button>)}
      </dd></>}
      <dt>{t("turnAnalysis.all")}</dt><dd>{Array.from(layers, ([layer, count]) =>
        <span key={layer}>{t(`turnAnalysis.kinds.${layer}`)} {count}</span>)}</dd>
      {!!shown && <><dt>{t("turnAnalysis.inPrompt")}</dt><dd>{Array.from(sections, ([section, count]) =>
        <span key={section}>{section} {count}</span>)}</dd></>}
    </dl>}
    <div className="turn-filters">
      {(["all", "shown", "omitted", "unverified"] as const).map(key => key === "unverified" && !unverified ? null :
        <button key={key} type="button" aria-pressed={key === filter} onClick={() => setFilter(key)}>
          {t(`turnAnalysis.${key}`)} <b>{counts[key]}</b>
        </button>)}
      <label><Icon name="search" size={15} />
        <input type="search" aria-label={t("turnAnalysis.search")} placeholder={t("turnAnalysis.search")}
          value={query} onChange={event => setQuery(event.target.value)} />
      </label>
    </div>
    {items.map(row => <article className="turn-memory" key={row.id}>
      <div>
        {/^m[01]:\d+$/.test(row.id) ?
          <button className="insight-link" type="button" title={t("memoryAnalysis.item")}
            onClick={() => open({view: "item", ref: row.id})}><code>{row.id}</code><Icon name="chevron-right" size={13} /></button>
          : <code>{row.id}</code>}
        <span>{row.section || (row.kind && t(`turnAnalysis.kinds.${row.kind}`, row.kind))}</span>
        <strong>{[row.subject, row.aspect].filter(Boolean).join(" · ")}</strong>
        <span className={row.shown ? "is-shown" : "is-omitted"}>
          {t(row.shown ? "turnAnalysis.inPrompt" : `turnAnalysis.reason.${row.reason || "unknown"}`)}
        </span>
      </div>
      {row.summary.length > 150 ? <details>
        <summary>{row.summary.slice(0, 120)}…</summary><p>{row.summary}{row.truncated && "…"}</p>
      </details> : <p>{row.summary}</p>}
      <footer>
        {row.paths.map(path => <span key={path}>{t(`turnAnalysis.paths.${path}`, path)}</span>)}
        {row.source && <span>{row.source}</span>}
        {row.basis && <span>{t(`turnAnalysis.basis.${row.basis}`, row.basis)}</span>}
        {row.rank != null && <span>{t("turnAnalysis.rank", { value: row.rank })}</span>}
        {row.window_rank != null && <span>{t("turnAnalysis.order", { value: row.window_rank })}</span>}
        {row.score != null && <span>{t("turnAnalysis.score", { value: row.score.toFixed(3) })}</span>}
      </footer>
      {(row.objects?.length || row.refs?.length || row.via) ? <footer>
        {row.objects?.map(obj => <button type="button" className="insight-link" key={obj.id}
          onClick={() => open({view: "object", ref: obj.id})}>{obj.id} {obj.name}<Icon name="chevron-right" size={13} /></button>)}
        {row.via && <span>{row.via}</span>}
        {!!row.refs?.length && <span>{t("turnAnalysis.evidence")} {row.refs.join(" · ")}</span>}
      </footer> : null}
    </article>)}
    {!items.length && <p className="turn-empty">{t(rows.length ? "turnAnalysis.noMatch" : "turnAnalysis.noRecall")}</p>}
  </div>;
}
