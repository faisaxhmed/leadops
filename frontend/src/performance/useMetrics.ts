import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, api } from "../api/client";
import { isMetrics, type Metrics } from "./metrics";

export type MetricsState = { kind: "loading" } | { kind: "error"; code: string } | { kind: "ready"; metrics: Metrics };

/** The operational metrics, loaded on their own: if they fail, the rest of the Overview
 * is unaffected. They load again whenever refreshKey changes (after a Gmail check). */
export function useMetrics(refreshKey = 0): { state: MetricsState; reload: () => Promise<void> } {
  const [state, setState] = useState<MetricsState>({ kind: "loading" });
  const latest = useRef(0);

  const reload = useCallback(async () => {
    const call = ++latest.current;
    try {
      const metrics: unknown = await api.metrics();
      if (call !== latest.current) return;
      setState(isMetrics(metrics) ? { kind: "ready", metrics } : { kind: "error", code: "unexpected_response" });
    } catch (error) {
      if (call === latest.current) {
        setState({ kind: "error", code: error instanceof ApiError ? error.code : "unexpected_response" });
      }
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload, refreshKey]);

  return { state, reload };
}
