import { useCallback, useEffect, useRef, useState } from "react";

import { api, ApiError } from "../api/client";

export const SYNC_POLL_MS = 1500;

export type SyncState =
  | { kind: "idle" }
  | { kind: "checking" }
  | { kind: "failed"; reason: "not_configured" | "did_not_finish" | "unavailable" };

/**
 * Sync now: starts one background check of Gmail and follows it until it finishes,
 * without blocking the page. If a check is already running (started here, elsewhere
 * or before the page opened), it is followed instead of starting another.
 * onFinished runs once the check has ended, so the page can reload its data.
 */
export function useSync(
  requestedBy: string,
  onFinished: () => void,
  runningRunId: number | null,
): { state: SyncState; start: () => Promise<void> } {
  const [state, setState] = useState<SyncState>({ kind: "idle" });
  const following = useRef<number | null>(null);
  const mounted = useRef(true);
  const finished = useRef(onFinished);
  finished.current = onFinished;

  const follow = useCallback(async (runId: number) => {
    if (following.current === runId) return;
    following.current = runId;
    setState({ kind: "checking" });
    try {
      while (mounted.current) {
        const run = await api.syncRun(runId);
        if (run.status !== "running") {
          setState(run.status === "completed" ? { kind: "idle" } : { kind: "failed", reason: "did_not_finish" });
          break;
        }
        await new Promise((resolve) => setTimeout(resolve, SYNC_POLL_MS));
      }
    } catch {
      setState({ kind: "failed", reason: "unavailable" });
    } finally {
      following.current = null;
      if (mounted.current) finished.current();
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (runningRunId !== null) void follow(runningRunId);
  }, [runningRunId, follow]);

  const start = useCallback(async () => {
    if (following.current !== null) return;
    setState({ kind: "checking" });
    try {
      const run = await api.startSync(requestedBy);
      await follow(run.run_id);
    } catch (error) {
      if (error instanceof ApiError && error.code === "sync_running") {
        const running = (await api.syncRuns(1).catch(() => [])).find((run) => run.status === "running");
        if (running) {
          await follow(running.run_id);
          return;
        }
      }
      const notConfigured = error instanceof ApiError && error.code === "sync_not_configured";
      setState({ kind: "failed", reason: notConfigured ? "not_configured" : "unavailable" });
    }
  }, [requestedBy, follow]);

  return { state, start };
}
