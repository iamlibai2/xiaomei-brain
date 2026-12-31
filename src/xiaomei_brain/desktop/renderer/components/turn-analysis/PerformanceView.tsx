import { useTranslation } from "react-i18next";
import { elapsed, type Drill, type TurnReport } from "./types";
import { secondsBetween, waterfall } from "./waterfall";

const ms = (value?: number) => value == null ? "—" : elapsed(value);

export function PerformanceView({ report, viewCall, open }: {
  report: TurnReport;
  viewCall: (id: string, view: "model") => void;
  open: (drill: Drill) => void;
}) {
  const {t} = useTranslation();
  const {spans, origin, length, total, before, first} = waterfall(report, t);
  const offset = (s: number) => (s - origin) * 1000;
  const percent = (value: number) => Math.max(0, Math.min(100, value / length * 100)) + "%";
  return <section className="turn-perf">
    <dl className="turn-figures">
      <div><dt>{t("turnPerf.before")}</dt><dd>{ms(before)}</dd></div>
      <div><dt>{t("turnPerf.first")}</dt><dd>{ms(first)}</dd></div>
      <div><dt>{t("turnPerf.total")}</dt><dd>{ms(total)}</dd></div>
    </dl>
    <p className="turn-caption">{t("turnPerf.hint")}</p>
    {spans.length ? <>
      <div className="water-row water-ruler">
        <span>{t("turnPerf.stage")}</span>
        <div>{[0, .5, 1].map(x => <span key={x}>{x === 0 ? "0" : ms(length * x)}</span>)}</div>
        <span>{t("turnPerf.duration")}</span>
      </div>
      {spans.map((row, i) => {
        const start = row.at != null ? offset(row.at) : undefined;
        const textDelay = secondsBetween(row.at, row.first);
        const textLength = secondsBetween(row.first, row.last);
        return <details className="water-detail" key={i} data-tone={row.failed ? "error" : row.kind}>
          <summary className="water-row">
            <span title={row.label}>{row.label}</span>
            <span className="water-track" aria-hidden="true">
              {start != null && <i style={{left: "min(" + percent(start) + ", 100% - 3px)", width: percent(row.ms ?? 0)}} />}
              {row.first != null && <b style={{left: percent(offset(row.first))}} />}
            </span>
            <span>{row.estimated ? "≈ " : ""}{ms(row.ms)}</span>
          </summary>
          <div className="water-more">
            <span>{start == null ? t("turnPerf.noStart") :
              (row.at === origin ? t("turnPerf.origin") : "+" + ms(start))}</span>
            {textDelay != null && <span>{t("turnPerf.delay")} {ms(textDelay)}</span>}
            {textLength != null && <span>{t("turnPerf.textSpan")} {ms(textLength)}</span>}
            {row.detail && <span>{row.detail}</span>}
            {row.modelId && <button type="button" className="turn-link" onClick={() => viewCall(row.modelId!, "model")}>
              {t("turnPerf.modelDetail")} ›</button>}
            {row.trace && <button type="button" className="turn-link" onClick={() => open({view: "vector", trace: row.trace!})}>
              {t("turnPerf.vectorDetail")} ›</button>}
          </div>
        </details>;
      })}
      <p className="turn-caption">{t("turnPerf.legend")}</p>
    </> : <p className="turn-empty">{t("turnAnalysis.unavailable")}</p>}
    <p className="turn-caption">{report.overlap == null ? t("turnPerf.unknownOverlap")
      : t("turnPerf.overlap", { n: report.overlap.length > 50 ? "50+" : report.overlap.length })}</p>
  </section>;
}
