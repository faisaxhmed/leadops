import type { ActionSummary, Enquiry, Metrics, Overview, SyncRun } from "../api/client";

export function action(overrides: Partial<ActionSummary> = {}): ActionSummary {
  return {
    row_id: 1,
    kind: "crm.create_lead",
    version: 1,
    status: "proposed",
    attempts: 0,
    depends_on: null,
    enquiry_id: "m1",
    payload_hash: "a".repeat(64),
    error_code: null,
    external_id: null,
    created_at: "2026-11-21T08:00:00.000000Z",
    updated_at: "2026-11-21T08:00:00.000000Z",
    ...overrides,
  };
}

export function enquiry(overrides: Partial<Enquiry> = {}): Enquiry {
  return {
    gmail_id: "m1",
    thread_id: "t1",
    sender: "emma@example.com",
    subject: "Catering for a company lunch",
    received_at: "2026-11-21T07:00:00.000000Z",
    processing_status: "processed",
    attempts: 1,
    error_code: null,
    extraction_status: "ok",
    block_reason: null,
    contact_name: "Emma Larsen",
    company: "Larsen AS",
    intent: "sales_enquiry",
    summary: "Lunch for 40",
    services: ["Office cleaning"],
    classification: "qualified",
    classification_reason: "essentials_present",
    missing: [],
    priority: "medium",
    duplicate_status: "no_match",
    duplicate_reason: "nothing_found",
    recommendations: [],
    lead_skip: null,
    task_skip: null,
    sync_run_id: null,
    first_seen_at: "2026-11-21T07:01:00.000000Z",
    processed_at: "2026-11-21T07:01:00.000000Z",
    priority_reason: "relevant_enquiry",
    service_fit: "in_scope",
    urgency_reason: "no_urgency_found",
    urgency_phrase: null,
    urgency_days: null,
    actions: [action()],
    stage: "to_decide",
    next_step: "approve",
    next_row_id: 1,
    resolution: null,
    ...overrides,
  };
}

export function syncRun(overrides: Partial<SyncRun> = {}): SyncRun {
  return {
    run_id: 1,
    status: "completed",
    requested_by: "maria",
    max_messages: 10,
    listed: 2,
    skipped: 0,
    processed: 2,
    failed: 0,
    deferred: 0,
    error_code: null,
    started_at: "2026-11-21T07:40:00.000000Z",
    updated_at: "2026-11-21T07:42:00.000000Z",
    finished_at: "2026-11-21T07:42:00.000000Z",
    ...overrides,
  };
}

export function overview(toDecide: number, overrides: Partial<Overview> = {}): Overview {
  return {
    actions_by_status: [],
    enquiries_processed: toDecide,
    enquiries_retrying: 0,
    enquiries_given_up: 0,
    enquiries_by_stage: [
      { stage: "to_decide", count: toDecide },
      { stage: "needs_attention", count: 0 },
      { stage: "done", count: 0 },
    ],
    latest_sync: null,
    sync_running: false,
    ...overrides,
  };
}

type WindowMetrics = Metrics["all_time"];

const NO_OUTCOMES = { succeeded: 0, failed: 0, blocked: 0, uncertain: 0, declined: 0, pending: 0 };

export function metricsWindow(overrides: Partial<WindowMetrics> = {}): WindowMetrics {
  return {
    since: null,
    processed: 0,
    retrying: 0,
    given_up: 0,
    latency: { measured: 0, mean_ms: null, median_ms: null },
    cost: {
      enquiries: 0,
      fully_measured: 0,
      partly_measured: 0,
      unmeasured: 0,
      input_tokens: 0,
      output_tokens: 0,
      untracked_calls: 0,
      estimated_cost_usd: null,
      cost_per_enquiry_usd: null,
      priced_enquiries: 0,
      unpriced_enquiries: 0,
      partial: false,
    },
    actions: ["crm.create_lead", "crm.create_followup_task", "mail.create_reply_draft"].map((kind) => ({
      kind,
      ...NO_OUTCOMES,
    })),
    extraction_blocked: 0,
    ai_drafts_blocked: 0,
    ...overrides,
  };
}

export function metrics(overrides: Partial<Metrics> = {}): Metrics {
  return {
    generated_at: "2026-11-21T08:30:00.000000Z",
    price_basis:
      "USD per million tokens (Claude API pricing page, checked 2026-11-26): claude-haiku-5-5 0.1 input / 0.5 output",
    all_time: metricsWindow(),
    last_30_days: metricsWindow({ since: "2026-10-22T08:30:00.000000Z" }),
    ...overrides,
  };
}
