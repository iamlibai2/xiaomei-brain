import { useState } from "react";
import { useTranslation } from "react-i18next";
import { groupByTurn, ModelTraceDetail } from "../ModelContextDialog";
import { PromptTraceDetail } from "../PromptAnalysisPanel";
import { groupByTurn as groupExecution, TurnExecution } from "../ExecutionAnalysisPanel";
import { TraceDetail } from "../VectorTracePanel";
import { Icon } from "../ui";
import type { Drill, TurnReport } from "./types";

export function TurnDetail({ report, drill, back }: {report: TurnReport; drill: Drill; back: () => void}) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const records = [...report.models].reverse();
  const title = { model: "menu.modelContext", prompt: "menu.promptAnalysis", execution: "menu.executionAnalysis", vector: "menu.vectorTrace" }[drill.view];
  return (
    <section className="turn-drill">
      <header>
        <button type="button" onClick={back} autoFocus><Icon name="chevron-left" />{t("turnAnalysis.title")}</button>
        <strong>{t(title)}</strong>
      </header>
      {drill.view === "model" &&
        <main className="model-trace-detail">
          <ModelTraceDetail selected={drill.trace} selectedGroup={groupByTurn(records)[0] ?? null} />
        </main>}
      {drill.view === "prompt" &&
        <main className={`prompt-analysis-body${expanded ? " is-text-expanded" : ""}`}>
          <PromptTraceDetail trace={drill.trace} textExpanded={expanded} setTextExpanded={setExpanded} />
        </main>}
      {drill.view === "vector" &&
        <main className="vector-trace-detail"><TraceDetail trace={drill.trace} /></main>}
      {drill.view === "execution" && records.length > 0 &&
        <main className="execution-analysis-detail"><TurnExecution turn={groupExecution(records)[0]} /></main>}
    </section>
  );
}
