import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, REPLY_KIND, getJson, type Enquiry, type Reply, type SyncRun } from "../api/client";
import type { ActionDetail } from "./model";

/** One proposed change: its verified detail, or why it can't be shown. */
export type ActionLoad = { row_id: number; detail: ActionDetail } | { row_id: number; problem: string };

export interface ReviewData {
  enquiry: Enquiry;
  /** The Salesforce changes (the customer reply is in reply). */
  actions: ActionLoad[];
  runs: SyncRun[];
  /** The customer reply, or null when the enquiry was not eligible for one. */
  reply: Reply | null;
}

export type ReviewState =
  | { kind: "loading" }
  | { kind: "not_found" }
  | { kind: "error"; code: string }
  | { kind: "ready"; data: ReviewData };

/** The enquiry and the full, verified detail of every action proposed for it. An action
 * that cannot be loaded (for example one that fails its integrity check) is shown as a
 * problem on its own card; the rest of the review still loads. */
export function useReviewData(gmailId: string): { state: ReviewState; reload: (quiet?: boolean) => Promise<void> } {
  const [state, setState] = useState<ReviewState>({ kind: "loading" });
  const latest = useRef(0);

  /** quiet keeps the current page on screen while the fresh state loads (after a change). */
  const reload = useCallback(async (quiet = false) => {
    const call = ++latest.current;
    if (!quiet) setState({ kind: "loading" });
    try {
      const [enquiry, runs, replyBody] = await Promise.all([
        getJson<Enquiry>(`/api/enquiries/${encodeURIComponent(gmailId)}`),
        getJson<SyncRun[]>("/api/sync/runs?limit=20"),
        getJson<{ reply: Reply | null }>(`/api/enquiries/${encodeURIComponent(gmailId)}/reply`),
      ]);
      const actions = await Promise.all(
        enquiry.actions.filter((summary) => summary.kind !== REPLY_KIND).map(async (summary): Promise<ActionLoad> => {
          try {
            return { row_id: summary.row_id, detail: await getJson<ActionDetail>(`/api/actions/${summary.row_id}`) };
          } catch (error) {
            if (error instanceof ApiError && error.code !== "network") {
              return { row_id: summary.row_id, problem: error.code };
            }
            throw error;
          }
        }),
      );
      if (call === latest.current) {
        setState({ kind: "ready", data: { enquiry, actions, runs, reply: replyBody.reply } });
      }
    } catch (error) {
      if (call !== latest.current) return;
      if (error instanceof ApiError && (error.code === "not_found" || error.code === "invalid_request")) {
        setState({ kind: "not_found" });
      } else {
        setState({ kind: "error", code: error instanceof ApiError ? error.code : "unexpected_response" });
      }
    }
  }, [gmailId]);

  useEffect(() => {
    void reload();
  }, [reload]);

  return { state, reload };
}
