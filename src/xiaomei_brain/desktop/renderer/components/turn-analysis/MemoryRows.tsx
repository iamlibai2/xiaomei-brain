import { useTranslation } from "react-i18next";
import { Icon } from "../ui";
import { dateTime } from "./types";
import type { Memory, Navigate, Subject } from "./memoryTypes";

type Navigation = { open: Navigate };

export function SubjectLink({ obj, open }: Navigation & {obj: Subject}) {
  return <button className="insight-link" type="button" title={obj.id} onClick={() => open({view: "object", ref: obj.id})}>
    {obj.name}<Icon name="chevron-right" size={13} />
  </button>;
}

export function Label({ row }: {row: Memory}) {
  const { t } = useTranslation();
  return <div className="insight-meta">
    <span className={`insight-state is-${row.section}`}>{t(`memoryAnalysis.${row.section}`)}</span>
    {row.belief_level === "synthesis" && row.section !== "synthesis" && <span>{t("memoryAnalysis.inferred")}</span>}
    {row.state === "pending" && row.section === "synthesis" && <span>{t("memoryAnalysis.pending")}</span>}
    {row.section === "history" && row.state && row.state !== "current" &&
      <span>{t(`memoryAnalysis.states.${row.state}`, row.state)}</span>}
    <code>{row.ref}</code><time>{dateTime(row.created_at)}</time>
    {row.source && <span>{t(`memoryAnalysis.origins.${row.source}`, row.source)}</span>}
  </div>;
}

export function MemoryList({ rows, open, subject }: Navigation & {rows: Memory[]; subject?: string}) {
  return <>{rows.map(row => <article key={row.ref} className="insight-entry">
    <button type="button" className="insight-row" onClick={() => open({view: "item", ref: row.ref})}>
      <div><Label row={row} />
        <p>{row.aspect && <strong>{row.aspect} · </strong>}{row.content}</p>
      </div><Icon name="chevron-right" size={16} />
    </button>
    <div className="insight-links">{row.subjects?.filter(o => o.id !== subject).map(o =>
      <SubjectLink key={o.id} obj={o} open={open} />)}</div>
  </article>)}</>;
}
