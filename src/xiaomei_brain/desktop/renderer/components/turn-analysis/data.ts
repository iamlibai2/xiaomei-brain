import type { ModelTraceRecord } from "../../types";
import type { TurnMark, TurnReport } from "./types";

type Params = Parameters<typeof window.gateway.turnAnalysis>[0];

async function request<T>(args: Params, key: string): Promise<T> {
  const response = await window.gateway.turnAnalysis(args);
  if (response.error) throw new Error(response.error.message);
  if (response.result?.[key] == null) throw new Error("Missing analysis data");
  return response.result[key] as T;
}

export const getTurn = (agentId: string, sessionId: string, turnId: string, markId?: string) =>
  request<TurnReport>({ action: "turn", agentId, sessionId, turnId, markId }, "report");

export const getCall = (agentId: string, report: TurnReport, traceId: string, markId?: string) =>
  request<ModelTraceRecord>({
    action: "trace", agentId, sessionId: report.session_id, turnId: report.turn_id, traceId, markId,
  }, "trace");

export const listMarks = (agentId: string) =>
  request<TurnMark[]>({ action: "mark.list", agentId }, "marks");

export const saveMark = (agentId: string, report: TurnReport, note: string, markId?: string) =>
  request<TurnMark>({
    action: "mark.save", agentId, sessionId: report.session_id, turnId: report.turn_id, markId, note,
  }, "mark");

export const deleteMark = (agentId: string, markId: string) =>
  request<number>({ action: "mark.delete", agentId, markId }, "removed");
