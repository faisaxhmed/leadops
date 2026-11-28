import type { ActionSummary, Enquiry, SyncRun } from "../api/client";
import { REPLY_KIND } from "../api/client";

/** How many enquiries awaiting a decision the Overview lists; the rest are under "See all". */
export const MAX_ATTENTION_CARDS = 3;
/** How many recently completed enquiries the Overview lists. */
export const MAX_COMPLETED_ROWS = 4;

export type Priority = "high" | "medium" | "low";

const PRIORITY_RANK: Record<string, number> = { high: 0, medium: 1, low: 2 };

export function priorityOf(enquiry: Enquiry): Priority | null {
  return enquiry.priority === "high" || enquiry.priority === "medium" || enquiry.priority === "low"
    ? enquiry.priority
    : null;
}

/** The customer as the owner knows them: the person, else the company, else the address. */
export function customerName(enquiry: Enquiry): string {
  return enquiry.contact_name?.trim() || enquiry.company?.trim() || enquiry.sender?.trim() || "Unknown sender";
}

export function subjectOf(enquiry: Enquiry): string {
  return enquiry.subject?.trim() || enquiry.summary?.trim() || "(no subject)";
}

function personFirstName(enquiry: Enquiry): string | null {
  return enquiry.contact_name?.trim().split(/\s+/)[0] || null;
}

function nextAction(enquiry: Enquiry): ActionSummary | undefined {
  return enquiry.actions.find((action) => action.row_id === enquiry.next_row_id);
}

function isLead(action: ActionSummary | undefined): boolean {
  return action?.kind === "crm.create_lead";
}

function taskTopic(enquiry: Enquiry): string {
  const service = enquiry.services[0];
  return service ? `a follow-up task about ${service.toLowerCase()}` : "a follow-up task";
}

/** The next action in plain language. Only describes what LeadOps does: a person
 * approves a prepared change, then adds it; nothing happens without them. */
export function actionLine(enquiry: Enquiry): string {
  const action = nextAction(enquiry);
  const lead = isLead(action);
  const who = personFirstName(enquiry) ?? "this contact";
  switch (enquiry.next_step) {
    case "approve":
      return lead ? `Approve adding ${who} as a new lead` : `Approve ${taskTopic(enquiry)}`;
    case "approve_again":
      return lead
        ? `Approval expired. Approve adding ${who} as a new lead again`
        : `Approval expired. Approve ${taskTopic(enquiry)} again`;
    case "add_to_salesforce":
      return lead ? `Approved. Ready to add ${who} as a new lead` : `Approved. Ready to add ${taskTopic(enquiry)}`;
    case "try_again":
      if (action?.kind === REPLY_KIND) return `Ready to try saving the reply to ${who} again`;
      return lead ? `Ready to try adding ${who} as a new lead again` : `Ready to try adding ${taskTopic(enquiry)} again`;
    case "review_reply":
      return `Review the reply to ${who}`;
    case "save_reply":
      return `Approved. Ready to save the reply to ${who} as a Gmail draft`;
    case "write_reply":
      return `Write a reply to ${who}`;
    default:
      return "Open to review";
  }
}

function receivedTime(enquiry: Enquiry): number {
  return enquiry.received_at ? Date.parse(enquiry.received_at) : Number.NEGATIVE_INFINITY;
}

/** Enquiries awaiting the owner's decision: highest priority first, then newest. */
export function awaitingDecision(enquiries: Enquiry[]): Enquiry[] {
  return enquiries
    .filter((enquiry) => enquiry.stage === "to_decide")
    .sort((a, b) => {
      const byPriority = (PRIORITY_RANK[a.priority ?? ""] ?? 3) - (PRIORITY_RANK[b.priority ?? ""] ?? 3);
      return byPriority !== 0 ? byPriority : receivedTime(b) - receivedTime(a);
    });
}

export interface CompletedRow {
  gmailId: string;
  customer: string;
  subject: string;
  outcome: string;
  completedAt: string;
}

/** Enquiries with something actually added (rejected proposals are not completed work),
 * newest completion first. */
export function recentlyCompleted(enquiries: Enquiry[], limit = MAX_COMPLETED_ROWS): CompletedRow[] {
  const rows: CompletedRow[] = [];
  for (const enquiry of enquiries) {
    const succeeded = enquiry.actions.filter((action) => action.status === "succeeded");
    if (succeeded.length === 0) continue;
    const outcomes: string[] = [];
    if (succeeded.some((action) => action.kind === "crm.create_lead")) outcomes.push("Added as a new lead");
    if (succeeded.some((action) => action.kind === "crm.create_followup_task")) outcomes.push("Follow-up task added");
    if (succeeded.some((action) => action.kind === REPLY_KIND)) outcomes.push("Reply saved as a Gmail draft");
    const completedAt = succeeded.map((action) => action.updated_at).sort().at(-1) ?? "";
    rows.push({
      gmailId: enquiry.gmail_id,
      customer: customerName(enquiry),
      subject: subjectOf(enquiry),
      outcome: outcomes.join(" · "),
      completedAt,
    });
  }
  return rows.sort((a, b) => b.completedAt.localeCompare(a.completedAt)).slice(0, limit);
}

/** Next steps that are a request for the person's authorization. Approved actions waiting
 * to be carried out, and retries, are ready for action but no longer await approval. */
const APPROVAL_STEPS = new Set(["approve", "approve_again", "review_reply", "write_reply"]);

export function awaitingApproval(enquiries: Enquiry[]): Enquiry[] {
  return awaitingDecision(enquiries).filter((enquiry) => APPROVAL_STEPS.has(enquiry.next_step ?? ""));
}

/** Ready for action, but already approved (or allowed to retry): waiting to be carried out. */
export function readyToCarryOut(enquiries: Enquiry[]): Enquiry[] {
  return awaitingDecision(enquiries).filter((enquiry) => !APPROVAL_STEPS.has(enquiry.next_step ?? ""));
}

export function approvalSentence(count: number): { strong: string; rest: string } | null {
  if (count === 0) return null;
  return count === 1
    ? { strong: "1 enquiry", rest: " is awaiting your approval." }
    : { strong: `${count} enquiries`, rest: " are awaiting your approval." };
}

/** "N approved, ready to carry out"; null when there are none. */
export function readyLine(count: number): string | null {
  if (count === 0) return null;
  return count === 1 ? "1 approved, ready to carry out" : `${count} approved, ready to carry out`;
}

/** Enquiries with a problem or an uncertain outcome that a person should look into. */
export function reviewLine(count: number): string | null {
  if (count === 0) return null;
  return count === 1 ? "1 enquiry needs review" : `${count} enquiries need review`;
}

/** Where the attention line leads: the Enquiries screen, opened on that category. */
export const NEEDS_ATTENTION_PATH = "/enquiries?category=needs-attention";

export const REVIEW_BUTTON_LABEL = "Review enquiries";

export function greetingWord(now: Date): string {
  const hour = now.getHours();
  if (hour < 12) return "Morning";
  if (hour < 18) return "Afternoon";
  return "Evening";
}

const WEEKDAY = new Intl.DateTimeFormat("en-GB", { weekday: "long" });
const DAY_MONTH = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "long" });
const TIME = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false });
const SHORT_DATE = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short" });

/** "Saturday, 21 November" */
export function longDate(now: Date): string {
  return `${WEEKDAY.format(now)}, ${DAY_MONTH.format(now)}`;
}

function sameDay(a: Date, b: Date): boolean {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

/** "Last checked 08:42", with the date when it was not today; null when never checked. */
export function lastCheckedLabel(runs: SyncRun[], now: Date): string | null {
  const completed = runs.find((run) => run.status === "completed" && run.finished_at);
  if (!completed?.finished_at) return null;
  const at = new Date(completed.finished_at);
  return sameDay(at, now)
    ? `Last checked ${TIME.format(at)}`
    : `Last checked ${SHORT_DATE.format(at)}, ${TIME.format(at)}`;
}

/** True when the newest run ended without finishing its check. */
export function lastCheckFailed(runs: SyncRun[]): boolean {
  const newest = runs[0];
  return newest !== undefined && (newest.status === "failed" || newest.status === "interrupted");
}
