import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Icon } from "../ui";
import { dateTime, type TurnReport } from "./types";
import { roots, sections, type Location, type Navigate, type Result, type Subject } from "./memoryTypes";
import { DreamHistory } from "./DreamHistory";

import { Label, MemoryList, SubjectLink } from "./MemoryRows";

type Navigation = { open: Navigate };

function OriginalEvidence({ data, open }: Navigation & {data: Result}) {
  const { t } = useTranslation();
  return <section className="insight-section">
    <h3>{t("memoryAnalysis.evidence")} <small>{data.sources?.length || 0}</small></h3>
    {!data.sources?.length && <p className="turn-caption">{t("memoryAnalysis.noEvidence")}</p>}
    {data.sources?.map((source, i) => <article className="insight-source" key={i}>
      <div className="insight-meta">
        <b>{source.speaker || source.tool || t(`memoryAnalysis.who.${source.source}`, source.source || "—")}</b>
        <code>{source.ref}</code><time>{source.time || source.updated_at}</time>
        {source.purpose && <span>{source.purpose}</span>}
      </div>
      <p>{source.text || source.name}{source.truncated && "…"}</p>
      {source.attachments?.map(file => <button key={file.ref} type="button" className="insight-link"
        onClick={() => open({view: "source", ref: file.ref})}>{file.name} · {file.ref}</button>)}
    </article>)}
    {data.truncated && <p className="turn-caption">{t("memoryAnalysis.limited")}</p>}
  </section>;
}

function MemoryDetail({ data, open }: Navigation & {data: Result}) {
  const { t } = useTranslation();
  const row = data.item!;
  return <>
    <div className="insight-hero">
      <Label row={row} />
      <h3>{row.aspect || t("memoryAnalysis.item")}</h3>
      <p>{row.content}</p>
      <div className="insight-links">
        {row.disputed && <span className="insight-warn">{t("memoryAnalysis.disputed")}</span>}
        {row.basis && <span>{t(`turnAnalysis.basis.${row.basis}`, row.basis)}</span>}
        {row.valid_until != null && <span>{t("memoryAnalysis.until")} {dateTime(row.valid_until)}</span>}
        {row.subjects?.map(o => <SubjectLink key={o.id} obj={o} open={open} />)}
      </div>
    </div>
    {data.observed?.map(stage => <div className="insight-meta insight-promotion" key={stage.id+stage.phase}>
      <span>{t("memoryAnalysis.dreamWrite")}</span>
      <button type="button" className="insight-link" onClick={() => open({view: "dream", ref: stage.id})}>
        {dateTime(stage.started)} · {t(`memoryAnalysis.phases.${stage.phase}`)}<Icon name="chevron-right" size={14} />
      </button>
    </div>)}
    {data.promotions?.map(p => <div key={p.original} className="insight-meta insight-promotion">
      <span>{t("memoryAnalysis.formed")} {dateTime(p.formed_at)} · {t(`memoryAnalysis.origins.${p.source}`, p.source)}</span>
      <code>{p.original} → {p.target}</code>
      <span>{t("memoryAnalysis.promoted")} {dateTime(p.promoted_at)}</span>
    </div>)}
    {!!data.links?.length && <section className="insight-section">
      <h3>{t("memoryAnalysis.evolution")}</h3>
      {data.links.map((link, i) => <button key={i} className="insight-row insight-change" type="button"
        onClick={() => open({view: "item", ref: link.ref})}>
        <div><div className="insight-meta">
          <strong>{t(`memoryAnalysis.${link.relation}.${link.outgoing ? "out" : "in"}`)}</strong>
          <code>{link.ref}</code><time>{dateTime(link.changed_at)}</time></div>
          <p>{link.content}</p>
        </div><Icon name="chevron-right" size={15} />
      </button>)}
      {data.more && <p className="turn-caption">{t("memoryAnalysis.limited")}</p>}
    </section>}
    {!!data.revisions?.length && <section className="insight-section">
      <h3>{t("memoryAnalysis.edits")}</h3>
      {data.revisions.map((rev, i) => <details key={i}><summary>{dateTime(rev.created_at)} · {rev.event}</summary>
        <p>{rev.old_content}</p></details>)}
    </section>}
    <OriginalEvidence data={data} open={open} />
  </>;
}

function ObjectView({ data, open, report }: Navigation & { data: Result; report?: TurnReport }) {
  const { t } = useTranslation();
  const obj = data.object!;
  const rows = data.rows || [];
  const related = new Map<string, Subject>();
  for (const row of rows) {
    if (row.section === "history" || !row.subjects?.some(s => s.role === "related")) continue;
    for (const neighbor of row.subjects) if (neighbor.id !== obj.id) related.set(neighbor.id, neighbor);
  }
  const then = report?.memories.filter(m => m.objects?.some(o => o.id === obj.id));
  const question = report?.messages.find(m => m.role === "user");
  const now = <div>
    {sections.map(key => {
      const list = rows.filter(row => row.section === key);
      return list.length ? <section key={key} className="insight-section">
        <h3>{t(`memoryAnalysis.${key}`)} <small>{list.length}</small></h3>
        <MemoryList rows={list} open={open} subject={obj.id} />
      </section> : null;
    })}
    {!rows.length && <p className="turn-empty">{t("memoryAnalysis.empty")}</p>}
  </div>;
  return <>
    <div className="insight-hero">
      <div className="insight-meta"><code>{obj.id}</code>{obj.aliases.map(a => <span key={a}>{a}</span>)}</div>
      <h3>{obj.name}</h3>
      {!!related.size && <div className="insight-links">{t("memoryAnalysis.connected")}
        {Array.from(related.values(), o => <SubjectLink key={o.id} obj={o} open={open} />)}
      </div>}
      {data.more && <p className="turn-caption">{t("memoryAnalysis.paged")}</p>}
    </div>
    {then ? <div className="insight-compare">
      <div><h3>{t("memoryAnalysis.then")}</h3>
        {question && <p className="turn-caption">{question.text}</p>}
        {!then.length && <p className="turn-caption">{t("memoryAnalysis.absent")}</p>}
        {then.map(m => <div className="insight-source" key={m.id}>
          <div className="insight-meta"><code>{m.id}</code>
            <strong>{t(m.shown ? "turnAnalysis.inPrompt" : `turnAnalysis.reason.${m.reason || "unknown"}`)}</strong>
          </div>
          <p>{m.summary}{m.truncated && "…"}</p>
        </div>)}
      </div>
      <div><h3>{t("memoryAnalysis.now")}</h3>{now}</div>
    </div> : now}
  </>;
}

export function MemoryAnalysis({ initial, agentId, report, onClose, onReturn }: {
  initial: Location; agentId: string; report?: TurnReport; onClose: () => void; onReturn?: () => void;
}) {
  const {t} = useTranslation();
  const [stack, setStack] = useState<Location[]>([initial]);
  const [data, setData] = useState<Result>();
  const [error, setError] = useState(false);
  const loc = stack[stack.length - 1];
  const {view, page = 0, query = ""} = loc;
  const scroll = useRef<HTMLDivElement>(null);
  const positions = useRef(new WeakMap<Location, number>());
  const push: Navigate = to => {
    positions.current.set(loc, scroll.current?.scrollTop || 0);
    setStack(old => [...old, to]);
  };
  const replace: Navigate = to => setStack(old => [...old.slice(0, -1), to]);
  const back = stack.length > 1 ? () => setStack(old => old.slice(0, -1)) : onReturn;
  const root = view === "object" ? "objects" : view === "dream" ? "dreams"
    : view === "item" || view === "source" ? "timeline" : view;
  const searchable = view === "timeline" || view === "objects" || view === "object";
  useEffect(() => {
    let current = true;
    setData(undefined);
    setError(false);
    void window.gateway.memoryAnalysis({agentId, ...loc}).then(response => {
      if (!current) return;
      if (response.error || !response.result) setError(true);
      else setData(response.result as Result);
    }).catch(() => { if (current) setError(true); });
    return () => { current = false; };
  }, [agentId, loc]);
  useEffect(() => {
    if (data && scroll.current) scroll.current.scrollTop = positions.current.get(loc) || 0;
  }, [data, loc]);
  const loading = !data && !error;
  const refresh = () => replace({...loc});
  return <section className="turn-panel insight-panel">
    <header className="turn-head">
      <Icon name="chart-bar" size={18} />
      <h2>{t("memoryAnalysis.title")}</h2>
      <span>{t("memoryAnalysis.personOnly")}</span>
      <div>{(["refresh", "close"] as const).map(action => <button key={action} type="button"
        disabled={action === "refresh" && loading}
        title={t(`turnAnalysis.${action}`)} aria-label={t(`turnAnalysis.${action}`)}
        onClick={action === "refresh" ? refresh : onClose}>
        <Icon name={action === "refresh" ? "refresh" : "x"} />
      </button>)}</div>
    </header>
    <nav className="turn-tabs">
      {roots.map(key => <button key={key} type="button" aria-pressed={root === key}
        onClick={() => setStack([{view: key}])}>{t(`memoryAnalysis.${key}`)}</button>)}
    </nav>
    <div className="turn-scroll" ref={scroll} aria-busy={loading}>
      <div className="insight-content">
        <div className="insight-toolbar">
          {back && <button type="button" className="insight-link" onClick={back}><Icon name="chevron-left" size={16} />
            {t(stack.length > 1 ? "memoryAnalysis.back" : "memoryAnalysis.backTurn")}</button>}
          {searchable && <form key={view + query + (loc.ref || "")} className="turn-filters" onSubmit={event => {
            event.preventDefault();
            replace({...loc, page: 0, query: String(new FormData(event.currentTarget).get("query") || "").trim()});
          }}>
            <label><Icon name="search" size={15} /><input type="search" name="query" maxLength={200}
              defaultValue={query} aria-label={t("memoryAnalysis.search")}
              placeholder={t(view === "objects" ? "memoryAnalysis.findObject" : "memoryAnalysis.findMemory")}
              onChange={event => { if (!event.target.value && query) replace({...loc, query: "", page: 0}); }} /></label>
            <button type="submit">{t("memoryAnalysis.search")}</button>
          </form>}
        </div>
        {error ? <p className="turn-empty">{t("memoryAnalysis.unavailable")}</p> :
          loading ? <p className="turn-empty">{t("memoryAnalysis.loading")}</p> : data && <>
            {view === "objects" && data.objects?.map(obj =>
              <button type="button" key={obj.id} className="insight-row insight-object"
                onClick={() => push({view: "object", ref: obj.id})}>
                <div><strong>{obj.name}</strong><span>{obj.aliases.join(" · ")}</span></div>
                <code>{obj.id}</code><Icon name="chevron-right" size={16} />
              </button>)}
            {view === "object" && <ObjectView open={push} data={data} report={report} />}
            {view === "timeline" && <MemoryList open={push} rows={data.rows || []} />}
            {view === "item" && <MemoryDetail data={data} open={push} />}
            {view === "source" && <OriginalEvidence data={data} open={push} />}
            {(view === "dream" || view === "dreams") &&
              <DreamHistory cycles={data.cycles || []} detail={view === "dream"} open={push} />}
            {((view === "timeline" && !data.rows?.length) || (view === "objects" && !data.objects?.length)) &&
              <p className="turn-empty">{t("memoryAnalysis.empty")}</p>}
            {view !== "item" && (page > 0 || data.more) && <div className="turn-actions insight-pages">
              <button type="button" disabled={!page} onClick={() => replace({...loc, page: page - 1})}>
                {t("memoryAnalysis.prev")}</button><span>{page + 1}</span>
              <button type="button" disabled={!data.more} onClick={() => replace({...loc, page: page + 1})}>
                {t("memoryAnalysis.next")}</button>
            </div>}
          </>}
      </div>
    </div>
  </section>;
}
