import { useCallback, useEffect, useRef, useState } from "react";

import { api, ApiError, type Enquiry, type Overview, type SyncRun } from "../api/client";

export interface OverviewData {
  overview: Overview;
  enquiries: Enquiry[];
  runs: SyncRun[];
}

export type LoadState =
  | { kind: "loading" }
  | { kind: "error"; code: string }
  | { kind: "ready"; data: OverviewData; refreshing: boolean };

/** Loads everything the Overview shows in one go; reload() keeps the current data on
 * screen while it refreshes. */
export function useOverviewData(): { state: LoadState; reload: () => Promise<void> } {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const latest = useRef(0);

  const reload = useCallback(async () => {
    const call = ++latest.current;
    setState((current) => (current.kind === "ready" ? { ...current, refreshing: true } : { kind: "loading" }));
    try {
      const [overview, enquiries, runs] = await Promise.all([api.overview(), api.enquiries(), api.syncRuns()]);
      if (call === latest.current) {
        setState({ kind: "ready", data: { overview, enquiries, runs }, refreshing: false });
      }
    } catch (error) {
      if (call === latest.current) {
        setState({ kind: "error", code: error instanceof ApiError ? error.code : "unexpected_response" });
      }
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  return { state, reload };
}
