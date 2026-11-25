import { useCallback, useEffect, useRef, useState } from "react";

import { api, ApiError, getJson, type Enquiry } from "../api/client";
import type { Activity } from "./model";

export const EVENT_LIMIT = 100;

export interface ActivityData {
  activity: Activity;
  enquiries: Enquiry[];
}

export type ActivityState =
  | { kind: "loading" }
  | { kind: "error"; code: string }
  | { kind: "ready"; data: ActivityData };

/** Recent activity and the enquiries it belongs to; reload() keeps the current data on
 * screen while it refreshes. */
export function useActivityData(): { state: ActivityState; reload: () => Promise<void> } {
  const [state, setState] = useState<ActivityState>({ kind: "loading" });
  const latest = useRef(0);

  const reload = useCallback(async () => {
    const call = ++latest.current;
    setState((current) => (current.kind === "ready" ? current : { kind: "loading" }));
    try {
      const [activity, enquiries] = await Promise.all([
        getJson<Activity>(`/api/activity?limit=${EVENT_LIMIT}`),
        api.enquiries(),
      ]);
      if (call === latest.current) setState({ kind: "ready", data: { activity, enquiries } });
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
