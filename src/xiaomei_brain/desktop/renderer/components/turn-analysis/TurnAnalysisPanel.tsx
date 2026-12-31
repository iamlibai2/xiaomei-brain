import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useCoreStore } from "../../store";
import { Icon } from "../ui";
import { formatTokens } from "../../usage";
import { TurnDetail } from "./TurnDetail";
import { Timeline } from "./Timeline";
import { PerformanceView } from "./PerformanceView";
import { WorkView } from "./WorkView";
import { RecallView } from "./RecallView";
import { MemoryAnalysis } from "./MemoryAnalysis";
import type { InsightRoot, Location } from "./memoryTypes";
import { dateTime, elapsed, type Drill, type TurnMark, type TurnReport } from "./types";
import { getTurn, getCall, listMarks, saveMark, deleteMark } from "./data";

const tabs = ["timeline", "memory", "performance", "work", "marks"] as const;
type Tab = typeof tabs[number];
export type TurnTarget = { turnId?: string; tab?: Tab; edit?: boolean; insight?: InsightRoot };

export function TurnAnalysisPanel({ agentId, sessionId, target, onClose }: {
  agentId: string; sessionId: string; target: TurnTarget; onClose: () => void;
}) {
  return target.insight
    ? <MemoryAnalysis key={target.insight} agentId={agentId} initial={{view: target.insight}} onClose={onClose} />
    : <TurnBrowser agentId={agentId} sessionId={sessionId} target={target} onClose={onClose} />;
}

function TurnBrowser({ agentId, sessionId, target, onClose }: {
  agentId: string; sessionId: string; target: TurnTarget; onClose: () => void;
}) {
  const { t } = useTranslation();
  const messages = useCoreStore(s => s.messagesByAgent[agentId]);
  const latest = [...(messages || [])].reverse().find(m => m.turnId && m.role === "agent"
    && !m.tool && !m.streaming && !m.action && !m.interaction && !m.capabilitySetup
    && !m.artifact && !m.serviceError && m.content.trim())?.turnId;
  const [turnId, setTurnId] = useState("");
  const [marks, setMarks] = useState<TurnMark[]>([]);
  const [tab, setTab] = useState<Tab>("timeline");
  const [snapshot, setSnapshot] = useState<TurnMark>();
  const [report, setReport] = useState<TurnReport>();
  const [drill, setDrill] = useState<Drill>();
  const [insight, setInsight] = useState<Location>();
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [edit, setEdit] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef(0);
  const scroller = useRef<HTMLDivElement>(null);
  const mark = snapshot || marks.find(item => item.session_id === sessionId && item.turn_id === turnId);
  const inspect = useCallback(async (id: string, saved?: TurnMark) => {
    const current = ++pending.current;
    setError("");
    setLoading(true);
    setDrill(undefined);
    setReport(undefined);
    setTurnId(id);
    setSnapshot(saved);
    try {
      const data = await getTurn(agentId, saved?.session_id || sessionId, id, saved?.id);
      if (pending.current === current) setReport(data);
    } catch (err) {
      if (pending.current === current) setError(String(err));
    } finally {
      if (pending.current === current) setLoading(false);
    }
  }, [agentId, sessionId]);
  const latestRef = useRef(latest);
  latestRef.current = latest;
  useEffect(() => {
    const id = target.turnId || latestRef.current || "";
    setInsight(undefined);
    setLoading(false);
    setTab(target.tab || "timeline");
    setEdit(Boolean(target.edit));
    setError("");
    setDrill(undefined);
    setSnapshot(undefined);
    setTurnId(id);
    setReport(undefined);
    if (id && target.tab !== "marks") void inspect(id);
    return () => { pending.current++; };
  }, [target, inspect]);

  useEffect(() => {
    let cancelled = false;
    void listMarks(agentId).then(rows => {
      if (!cancelled) setMarks(rows);
    }).catch(err => { if (!cancelled) setError(String(err)); });
    return () => { cancelled = true; };
  }, [agentId, target]);

  useEffect(() => { scroller.current?.scrollTo(0, 0); }, [tab, turnId, edit, snapshot?.id]);

  const viewCall = async (traceId: string, view: "model" | "prompt") => {
    if (!report) return;
    const current = ++pending.current;
    setLoading(true);
    setError("");
    try {
      const trace = await getCall(agentId, report, traceId, snapshot?.id);
      if (current === pending.current) setDrill({ view, trace });
    } catch (err) {
      if (current === pending.current) setError(String(err));
    } finally {
      if (current === pending.current) setLoading(false);
    }
  };

  const save = async (note: string) => {
    if (!report || saving) return;
    const current = pending.current;
    setSaving(true);
    setError("");
    try {
      const item = await saveMark(agentId, report, note, mark?.id);
      setMarks(previous => [item, ...previous.filter(row => row.id !== item.id)]);
      if (current !== pending.current) return;
      if (snapshot?.id === item.id) setSnapshot(item);
      setEdit(false);
    } catch (err) {
      if (current === pending.current) setError(String(err));
    } finally {
      setSaving(false);
    }
  };

  const remove = async (item: TurnMark) => {
    if (!window.confirm(t("turnAnalysis.confirmRemove"))) return;
    const current = pending.current;
    try {
      await deleteMark(agentId, item.id);
      setMarks(previous => previous.filter(row => row.id !== item.id));
      if (current === pending.current && snapshot?.id === item.id) {
        setSnapshot(undefined);
        setReport(undefined);
        setTurnId("");
      }
    } catch (err) { if (current === pending.current) setError(String(err)); }
  };

  const select = (next: Tab) => {
    pending.current++;
    setLoading(false);
    setTab(next);
    setEdit(false);
    setDrill(undefined);
    if (next === "marks") setError("");
    if (next !== "marks" && !report && (turnId || latest)) void inspect(turnId || latest || "", snapshot);
  };
  const question = report?.messages.find(m => m.role === "user");
  const answer = report?.messages.slice().reverse().find(m => m.role === "assistant");
  const duration = question?.time && answer?.time && answer.time >= question.time
    ? (answer.time - question.time) * 1000 : undefined;
  const total = report?.models.reduce((sum, m) => sum + m.total_tokens, 0) ?? 0;
  const latency = report?.models.reduce((sum, m) => sum + m.latency_ms, 0) ?? 0;
  const noTurn = !report && !loading && !error;
  const openMark = (item: TurnMark) => {
    setTab("timeline");
    setEdit(false);
    void inspect(item.turn_id, item);
  };
  const shown = report?.memories.filter(row => row.shown).length || 0;
  return <>
  {insight && report && <MemoryAnalysis agentId={agentId} initial={insight} onClose={onClose}
    report={report} onReturn={() => setInsight(undefined)} />}
  <section className="turn-panel" style={insight && report ? {display: "none"} : undefined}>
    <header className="turn-head">
      <Icon name="chart-bar" size={18} />
      <h2>{t("turnAnalysis.title")}</h2>
      {snapshot && tab !== "marks" && <span>{t("turnAnalysis.snapshot")} · {dateTime(snapshot.created_at)}</span>}
      <div>
        {tab !== "marks" && !snapshot && turnId &&
          <button type="button" disabled={loading} title={t("turnAnalysis.refresh")} aria-label={t("turnAnalysis.refresh")}
            onClick={() => void inspect(turnId)}><Icon name="refresh" /></button>}
        <button type="button" title={t("turnAnalysis.close")} aria-label={t("turnAnalysis.close")} onClick={onClose}>
          <Icon name="x" />
        </button>
      </div>
    </header>
    {drill ? <TurnDetail report={report!} drill={drill} back={() => setDrill(undefined)} /> : <>
      <nav className="turn-tabs">
        {tabs.map(key =>
          <button key={key} type="button" aria-pressed={tab === key} onClick={() => select(key)}>
            {key === "marks" && <Icon name="flag" size={14} />}
            {t(`turnAnalysis.${key}`)}
            {key === "marks" && !!marks.length && <small>{marks.length}</small>}
          </button>)}
      </nav>
      <div className="turn-scroll" ref={scroller} aria-busy={loading}>
        {error && <p className="turn-error" role="alert">{error}</p>}
        {tab === "marks" ? <>
          <p className="turn-caption">{t("turnAnalysis.markHelp")}</p>
          {marks.map(item =>
            <article key={item.id} className="turn-saved">
              <button type="button" onClick={() => openMark(item)}>
                <time>{dateTime(item.created_at)}</time>
                <strong>{item.question || item.turn_id}</strong>
                {item.note && <p>{item.note}</p>}
              </button>
              <button type="button" title={t("turnAnalysis.remove")} aria-label={t("turnAnalysis.remove")}
                onClick={() => void remove(item)}><Icon name="trash" size={15} /></button>
            </article>)}
          {!marks.length && !error && <p className="turn-empty">{t("turnAnalysis.noMarks")}</p>}
        </> : <>
          {loading && <div className="turn-loading" role="status">{t("turnAnalysis.loading")}</div>}
          {noTurn && <p className="turn-empty">{t("turnAnalysis.noTurn")}</p>}
          {report && <>
            <div className="turn-question">
              <div><span>{question?.time ? dateTime(question.time) : t("turnAnalysis.turn")}</span>
                <code title={turnId}>{turnId}</code>
                <button type="button" aria-pressed={!!mark} onClick={() => setEdit(!edit)}>
                  <Icon name="flag" size={15} />{t(mark ? "turnAnalysis.marked" : "turnAnalysis.mark")}
                </button>
              </div>
              <h3>{question?.text || t("turnAnalysis.unavailable")}</h3>
              {tab !== "work" && tab !== "performance" && <div className="turn-metrics">
                {duration != null && <span>{t("turnAnalysis.duration")} <b>{elapsed(duration)}</b></span>}
                <span>{t("turnAnalysis.calls")} <b>{report.models.length}</b></span>
                <span>Tokens <b>{total ? formatTokens(total) : "—"}</b></span>
                <span>{t("turnAnalysis.latency")} <b>{latency ? elapsed(latency) : "—"}</b></span>
                <span>{t("turnAnalysis.inPrompt")} <b>{shown} / {report.memories.length}</b></span>
              </div>}
            </div>
            {edit ? <form className="turn-editor" key={mark?.id || turnId}
              onSubmit={event => { event.preventDefault(); void save(String(new FormData(event.currentTarget).get("note") || "")); }}>
              <label>{t("turnAnalysis.note")}
                <textarea autoFocus name="note" maxLength={2000} defaultValue={mark?.note}
                  placeholder={t("turnAnalysis.placeholder")} />
              </label>
              <p className="turn-caption">{t("turnAnalysis.markHelp")}</p>
              <div className="turn-actions">
                <button type="button" disabled={saving} onClick={() => setEdit(false)}>{t("turnAnalysis.cancel")}</button>
                <button type="submit" disabled={saving}>{t("turnAnalysis.save")}</button>
              </div>
            </form> : mark && <div className="turn-note">
              <Icon name="flag" size={15} />
              <span>{mark.note || t("turnAnalysis.marked")}</span>
              {!snapshot && <button type="button" onClick={() => openMark(mark)}>{t("turnAnalysis.viewMark")}</button>}
            </div>}
            {tab === "performance" ? <PerformanceView report={report} viewCall={viewCall} open={setDrill} /> :
              tab === "work" ? <WorkView report={report} open={setInsight} /> :
              tab === "memory" ? <RecallView report={report} open={setInsight} /> :
              <Timeline report={report} open={setDrill} viewCall={viewCall} recall={() => select("memory")} />}
          </>}
        </>}
      </div>
    </>}
  </section></>;
}
