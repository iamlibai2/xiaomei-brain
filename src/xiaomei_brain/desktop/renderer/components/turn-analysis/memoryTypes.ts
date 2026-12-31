export const roots = ["timeline", "objects", "dreams"] as const;
export type InsightRoot = typeof roots[number];
export type Location = { view: InsightRoot | "object" | "item" | "dream" | "source"; ref?: string; query?: string; page?: number };
export type Navigate = (to: Location) => void;
export const sections = ["synthesis", "current", "pending", "events", "experience", "history"] as const;
export type Subject = { id: string; name: string; aliases: string[]; role?: string };
export type Memory = {
  ref: string; content: string; aspect: string; created_at: number; valid_until?: number;
  state: string; section: typeof sections[number]; source: string; basis: string; belief_level: string;
  subjects?: Subject[]; originals?: string[]; nature: string; disputed?: boolean;
};
export type Link = Memory & {
  relation: "supersedes" | "corrects" | "supports" | "conflicts"; outgoing: number; changed_at: number;
};
export type Evidence = {
  ref?: string; source?: string; time?: string; updated_at?: string; name?: string; tool?: string;
  text?: string; speaker?: string; purpose?: string; truncated?: boolean;
  attachments?: {ref: string; name: string}[];
};
export type Step = {name: string; status: string; metrics?: Record<string, number>};
export type Phase = {
  name: string; steps: Step[]; calls: number; tokens: number; elapsed_ms: number; errors: {step: string; type: string}[];
  object?: Subject; lookups?: {tool: string; refs: string[]}[]; rows: Memory[];
};
export type Cycle = {
  id: string; status: string; partial: boolean; started: number; ended?: number; calls?: number; tokens?: number;
  phases?: Phase[]; legacy?: Step[];
};
export type Result = {
  rows?: Memory[]; objects?: Subject[]; object?: Subject; more?: boolean; item?: Memory; links?: Link[];
  revisions?: {event: string; created_at: number; old_content: string}[]; sources?: Evidence[];
  truncated?: boolean; cycles?: Cycle[];
  promotions?: {original: string; target: string; promoted_at: number; formed_at: number; source: string}[];
  observed?: {id: string; phase: string; started: number}[];
};
