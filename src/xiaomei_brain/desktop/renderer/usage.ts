import { useCallback, useEffect, useRef, useState } from "react";
import type { TokenUsageSummary, TokenUsageTotals } from "./types";

export function formatTokens(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(value >= 10_000_000 ? 1 : 2)}M`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(value >= 100_000 ? 0 : 1)}K`;
  return String(Math.max(0, Math.round(value || 0)));
}

export function formatTurnUsage(value: TokenUsageTotals): string {
  const estimate = value.estimated_calls > 0 ? "≈" : "";
  return `${estimate}${formatTokens(value.total_tokens)} tokens · ${value.calls}`;
}

export function useTokenUsage(
  agentId: string,
  sessionId = "",
  enabled = true,
) {
  const [summary, setSummary] = useState<TokenUsageSummary | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const refreshTimer = useRef<number>();
  const requestId = useRef(0);

  const refresh = useCallback(async () => {
    if (!enabled || !agentId) return;
    const id = ++requestId.current;
    setLoading(true);
    try {
      const response = await window.gateway.getUsageSummary({
        agentId,
        sessionId,
        turnLimit: 120,
      });
      if (id !== requestId.current) return;
      if (response.error) throw new Error(response.error.message || "Unable to load token usage");
      setSummary((response.result?.usage || null) as TokenUsageSummary | null);
      setError("");
    } catch (err) {
      if (id === requestId.current) setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  }, [agentId, enabled, sessionId]);

  useEffect(() => {
    setSummary(null);
    setError("");
    setLoading(false);
    if (enabled) void refresh();
    return () => {
      requestId.current++;
      window.clearTimeout(refreshTimer.current);
    };
  }, [enabled, refresh]);

  useEffect(() => {
    if (!enabled || !agentId) return undefined;
    return window.gateway.onEvent((event: { event?: string; agentId?: string }) => {
      if (event.event !== "usage.updated" || event.agentId !== agentId) return;
      window.clearTimeout(refreshTimer.current);
      refreshTimer.current = window.setTimeout(() => void refresh(), 220);
    });
  }, [agentId, enabled, refresh]);

  return { summary, loading, error, refresh };
}
