import type { ModelTraceRecord, ModelTraceSummary, VectorTraceRecord } from "../../types";

export type RecallRow = {
  id: string;
  summary: string;
  source?: string;
  subject?: string;
  aspect?: string;
  rank?: number;
  score?: number;
  section?: string;
  window_rank?: number;
  objects?: {id: string; name: string; role: string}[];
  refs?: string[];
  basis?: string;
  via?: string;
  truncated?: boolean;
  paths: string[];
  kind?: string;
  shown: boolean;
  reason?: string;
};

export interface Preparation {
  started_at?: number;
  memory_at?: number;
  execution_at?: number;
  consciousness_at?: number;
  consciousness_ms?: number;
  wait_at?: number;
  memory_ms: number;
  execution_ms: number;
  execution_wait_ms: number;
  ready_ms: number;
  mode: string;
}
export type TurnStep = {
  id?: number;
  timing?: {
    started_at?: number; execution_at?: number; execution_ms?: number;
    approval_at?: number; approval_ms?: number;
  };
  role: "user" | "assistant" | "tool";
  text: string;
  time?: number;
  name?: string;
  call_id?: string;
  status?: string;
  duration_ms?: number;
};
export interface TurnReport {
  overlap?: { category: string; end: number; duration_ms: number }[] | null;
  work?: {
    unresolved?: string[];
    files: { ref: string; name: string; kind: string; presented: boolean; archived: boolean; revision: boolean }[];
    reads: { ref: string; name: string; kind: string; section?: string; times: number; memories?: string[] }[];
    checks: { name: string; valid: boolean }[];
    receipts: { status: string; time?: number }[];
  } | null;
  turn_id: string;
  session_id: string;
  messages: TurnStep[];
  models: ModelTraceSummary[];
  vectors: VectorTraceRecord[];
  memories: RecallRow[];
  prep?: Preparation;
  activities: { title: string; summary: string; time: number }[];
}

export type TurnMark = {
  id: string;
  session_id: string;
  turn_id: string;
  created_at: number;
  note: string;
  question: string;
};

export type Drill =
  | { view: "model" | "prompt"; trace: ModelTraceRecord }
  | { view: "vector"; trace: VectorTraceRecord }
  | { view: "execution" };

export const dateTime = (seconds: number) => new Date(seconds * 1000).toLocaleString([], {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
export const elapsed = (ms: number) => ms < 1000 ? Math.round(ms) + " ms" : (ms / 1000).toFixed(2) + " s";
