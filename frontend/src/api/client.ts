import type { components } from "./schema";

export type Enquiry = components["schemas"]["EnquiryOut"];
export type ActionSummary = components["schemas"]["ActionSummaryOut"];
export type Overview = components["schemas"]["OverviewOut"];
export type SyncRun = components["schemas"]["SyncRunOut"];
export type Stage = Enquiry["stage"];
export type Reply = components["schemas"]["ReplyOut"];
export type ReplyVersion = components["schemas"]["ReplyVersionOut"];
export type SaveReplyResult = components["schemas"]["SaveReplyOut"];
export type Metrics = components["schemas"]["MetricsOut"];

/** The action kind of a customer reply saved as a Gmail draft (never sent). */
export const REPLY_KIND = "mail.create_reply_draft";

/** The header every state-changing request must carry (the API refuses it otherwise). */
export const REQUEST_HEADER = "X-LeadOps-Request";

/** A refused or failed request. code is the API's fixed error code, or "network" /
 * "unexpected_response" when no usable answer arrived. */
export class ApiError extends Error {
  constructor(
    readonly code: string,
    readonly httpStatus: number | null,
    /** The API's error_code detail, when it gave one (for example which check blocked a reply). */
    readonly detail: string | null = null,
  ) {
    super(code);
    this.name = "ApiError";
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, { ...init, credentials: "same-origin" });
  } catch {
    throw new ApiError("network", null);
  }
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // An answer without JSON is handled below.
  }
  if (!response.ok) {
    const error = (body as { error?: { code?: unknown; error_code?: unknown } } | null)?.error;
    const code = error?.code;
    const detail = typeof error?.error_code === "string" ? error.error_code : null;
    throw new ApiError(typeof code === "string" ? code : "unexpected_response", response.status, detail);
  }
  if (body === null) {
    throw new ApiError("unexpected_response", response.status);
  }
  return body as T;
}

export function getJson<T>(path: string): Promise<T> {
  return request<T>(path, { method: "GET", headers: { Accept: "application/json" } });
}

export function postJson<T>(path: string, body: unknown): Promise<T> {
  return request<T>(path, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      [REQUEST_HEADER]: "1",
    },
    body: JSON.stringify(body),
  });
}

export const api = {
  overview: () => getJson<Overview>("/api/overview"),
  metrics: () => getJson<Metrics>("/api/metrics"),
  enquiries: (limit = 200) => getJson<Enquiry[]>(`/api/enquiries?limit=${limit}`),
  syncRuns: (limit = 20) => getJson<SyncRun[]>(`/api/sync/runs?limit=${limit}`),
  syncRun: (runId: number) => getJson<SyncRun>(`/api/sync/runs/${runId}`),
  startSync: (requestedBy: string) => postJson<SyncRun>("/api/sync", { requested_by: requestedBy }),
};
