import type { ActionSummary, Enquiry, Stage } from "../api/client";
import { actionLine, customerName, priorityOf, subjectOf, type Priority } from "../overview/model";
import { REPLY_KIND } from "../api/client";

export type Category = "to-decide" | "needs-attention" | "done";
export type SortOrder = "priority" | "newest";
export type PriorityFilter = Priority | "all";

export const CATEGORIES: { id: Category; stage: Stage; label: string }[] = [
  { id: "to-decide", stage: "to_decide", label: "Ready for action" },
  { id: "needs-attention", stage: "needs_attention", label: "Needs review" },
  { id: "done", stage: "done", label: "Completed" },
];

export function parseCategory(value: string | null): Category {
  return value === "needs-attention" || value === "done" ? value : "to-decide";
}

export function parseSort(value: string | null, category: Category): SortOrder {
  if (value === "priority" || value === "newest") return value;
  return defaultSort(category);
}

export function defaultSort(category: Category): SortOrder {
  return category === "done" ? "newest" : "priority";
}

export function parsePriority(value: string | null): PriorityFilter {
  return value === "high" || value === "medium" || value === "low" ? value : "all";
}

export function stageOf(category: Category): Stage {
  return CATEGORIES.find((entry) => entry.id === category)!.stage;
}

// Needs attention: what to look at first. A change that may or may not have reached
// Salesforce comes first, then other problems with prepared changes, then enquiries a
// person must handle, and last those LeadOps will simply try again.
const URGENCY = [
  "check_salesforce",
  "check_gmail",
  "review_in_salesforce",
  "review_in_gmail",
  "not_added",
  "not_saved",
  "retry_possible",
  "adding_in_progress",
  "saving_in_progress",
  "check_possible_match",
  "clarify_with_customer",
  "read_manually",
  "processing_failed",
  "manual_review",
  "crm_check_incomplete",
  "processing_retrying",
];

export function urgencyOf(enquiry: Enquiry): number {
  const index = URGENCY.indexOf(enquiry.next_step ?? "");
  return index === -1 ? URGENCY.length : index;
}

const PRIORITY_RANK: Record<string, number> = { high: 0, medium: 1, low: 2 };

function priorityRank(enquiry: Enquiry): number {
  return PRIORITY_RANK[enquiry.priority ?? ""] ?? 3;
}

function time(value: string | null | undefined): number {
  return value ? Date.parse(value) : Number.NEGATIVE_INFINITY;
}

/** When the enquiry was finished: its last action change, or when it was processed. */
export function doneAt(enquiry: Enquiry): string {
  const changes = enquiry.actions.map((action) => action.updated_at).sort();
  return changes.at(-1) ?? enquiry.processed_at;
}

/** The time a row shows and is sorted by: when it was finished (Done) or received. */
export function rowTime(enquiry: Enquiry): string | null {
  return enquiry.stage === "done" ? doneAt(enquiry) : enquiry.received_at;
}

function newestFirst(a: Enquiry, b: Enquiry): number {
  return time(rowTime(b)) - time(rowTime(a));
}

export function matchesSearch(enquiry: Enquiry, query: string): boolean {
  const needle = query.trim().toLocaleLowerCase();
  if (!needle) return true;
  return [enquiry.contact_name, enquiry.company, enquiry.sender, enquiry.subject, enquiry.summary].some((value) =>
    value?.toLocaleLowerCase().includes(needle),
  );
}

export interface Group {
  key: string;
  label: string | null;
  tone: Priority | "none" | "plain";
  enquiries: Enquiry[];
}

const PRIORITY_GROUPS: { key: Priority | "none"; label: string }[] = [
  { key: "high", label: "High priority" },
  { key: "medium", label: "Medium priority" },
  { key: "low", label: "Low priority" },
  { key: "none", label: "No priority set" },
];

/** The rows of one tab, filtered, ordered and grouped as the owner chose. */
export function groupsFor(
  enquiries: Enquiry[],
  category: Category,
  options: { priority: PriorityFilter; query: string; sort: SortOrder; now: Date },
): Group[] {
  const rows = enquiries
    .filter((enquiry) => enquiry.stage === stageOf(category))
    .filter((enquiry) => options.priority === "all" || enquiry.priority === options.priority)
    .filter((enquiry) => matchesSearch(enquiry, options.query));

  if (category === "needs-attention" && options.sort === "priority") {
    const ordered = [...rows].sort(
      (a, b) => urgencyOf(a) - urgencyOf(b) || priorityRank(a) - priorityRank(b) || newestFirst(a, b),
    );
    return ordered.length ? [{ key: "urgent", label: "Most urgent first", tone: "plain", enquiries: ordered }] : [];
  }
  if (category === "done" && options.sort === "newest") {
    const ordered = [...rows].sort(newestFirst);
    const today = ordered.filter((enquiry) => isSameLocalDay(rowTime(enquiry), options.now));
    const earlier = ordered.filter((enquiry) => !isSameLocalDay(rowTime(enquiry), options.now));
    return [
      { key: "today", label: "Today", tone: "plain" as const, enquiries: today },
      { key: "earlier", label: "Earlier", tone: "plain" as const, enquiries: earlier },
    ].filter((group) => group.enquiries.length > 0);
  }
  if (options.sort === "newest") {
    const ordered = [...rows].sort(newestFirst);
    return ordered.length ? [{ key: "newest", label: null, tone: "plain", enquiries: ordered }] : [];
  }
  return PRIORITY_GROUPS.map(({ key, label }) => ({
    key,
    label,
    tone: key,
    enquiries: rows.filter((enquiry) => (priorityOf(enquiry) ?? "none") === key).sort(newestFirst),
  })).filter((group) => group.enquiries.length > 0);
}

// Row wording

function isLead(action: ActionSummary | undefined): boolean {
  return action?.kind === "crm.create_lead";
}

const OPEN = new Set(["proposed", "expired", "approved", "retry_allowed"]);
const MISSING: Record<string, string> = {
  business_need: "what they need",
  contact: "how to reach them",
  company: "their company name",
};

function isReply(action: ActionSummary | undefined): boolean {
  return action?.kind === REPLY_KIND;
}

function thing(action: ActionSummary | undefined): string {
  if (isReply(action)) return "the reply draft";
  return isLead(action) ? "the new lead" : "the follow-up task";
}

/** The second line of a row: the next step, a plain explanation, or how it ended. */
export function rowLine(enquiry: Enquiry): string {
  const action = enquiry.actions.find((candidate) => candidate.row_id === enquiry.next_row_id);
  switch (enquiry.stage) {
    case "to_decide": {
      const open = enquiry.actions.filter((candidate) => OPEN.has(candidate.status));
      if (
        enquiry.next_step === "approve" &&
        open.some((candidate) => isLead(candidate) && candidate.status === "proposed") &&
        open.some((candidate) => !isLead(candidate) && candidate.status === "proposed")
      ) {
        return "Approve a new lead and a follow-up task";
      }
      if (enquiry.next_step === "approve" && !isLead(action) && enquiry.duplicate_status === "exact_match") {
        return "Approve a follow-up task on their existing record";
      }
      return actionLine(enquiry);
    }
    case "needs_attention":
      return attentionExplanation(enquiry, action);
    default:
      return doneOutcome(enquiry);
  }
}

function attentionExplanation(enquiry: Enquiry, action: ActionSummary | undefined): string {
  switch (enquiry.next_step) {
    case "check_salesforce":
      return action?.status === "failed"
        ? `Salesforce says ${thing(action)} may already exist. Check Salesforce before anything else.`
        : `We're not sure ${thing(action)} was saved. Check Salesforce before anything else.`;
    case "review_in_salesforce":
      return `Something changed in Salesforce, so ${thing(action)} was not added. Please look at it there.`;
    case "not_added":
      return `Salesforce didn't accept ${thing(action)}. Nothing was added.`;
    case "retry_possible":
      return isReply(action)
        ? "The reply draft wasn't saved in Gmail yet. You can try again."
        : `${capitalise(thing(action))} wasn't added yet. You can try again.`;
    case "check_gmail":
      return "We're not sure the reply draft was saved in Gmail. Check Gmail before anything else.";
    case "review_in_gmail":
      return "The reply draft wasn't saved; something in Gmail needs a look.";
    case "not_saved":
      return "Gmail didn't accept the reply draft. Nothing was saved.";
    case "saving_in_progress":
      return "Saving the reply draft in Gmail now.";
    case "adding_in_progress":
      return `Adding ${thing(action)} to Salesforce now.`;
    case "check_possible_match":
      return "This may already be a customer. No new lead was prepared; please check.";
    case "clarify_with_customer": {
      const missing = enquiry.missing.map((code) => MISSING[code] ?? code);
      return missing.length
        ? `Some details are missing: ${joinWords(missing)}. Ask the customer.`
        : "Some details are missing. Ask the customer.";
    }
    case "read_manually":
      return "LeadOps couldn't read this enquiry. Please read it yourself.";
    case "processing_failed":
      return "LeadOps couldn't process this enquiry after several tries. Please read it yourself.";
    case "manual_review": {
      const reply = replyWords(enquiry);
      return reply
        ? `This one needs your judgement. ${reply}`
        : "This one needs your judgement. LeadOps didn't prepare any change.";
    }
    case "crm_check_incomplete": {
      const reply = replyWords(enquiry);
      return reply
        ? `The check for existing customers didn't finish. ${reply}`
        : "The check for existing customers didn't finish, so nothing was prepared.";
    }
    case "processing_retrying":
      return "LeadOps couldn't process this yet. It will try again at the next sync.";
    default:
      return "Needs a look.";
  }
}

/** When no Salesforce change was prepared but a reply was, say so, so that "nothing was
 * prepared" is said only when there is truly nothing. Null when there is no reply. */
function replyWords(enquiry: Enquiry): string | null {
  const reply = enquiry.actions.find(isReply);
  if (!reply) return null;
  if (reply.status === "succeeded") return "No Salesforce change was prepared; the reply is saved in your Gmail drafts.";
  if (OPEN.has(reply.status)) return "No Salesforce change was prepared; a reply is ready for you to review.";
  return "No Salesforce change was prepared.";
}

function doneOutcome(enquiry: Enquiry): string {
  const crm = enquiry.actions.filter((action) => !isReply(action));
  const added = crm.filter((action) => action.status === "succeeded");
  const declined = crm.filter((action) => action.status === "rejected");
  const parts: string[] = [];
  if (added.some(isLead)) parts.push("Added as a new lead");
  if (added.some((action) => !isLead(action))) parts.push("Follow-up task added");
  if (enquiry.actions.some((action) => isReply(action) && action.status === "succeeded")) {
    parts.push("Reply saved as a Gmail draft");
  }
  switch (enquiry.resolution) {
    case "added":
      return parts.join(" · ");
    case "partly_added":
      return `${parts.join(" · ")} · ${declined.some(isLead) ? "new lead" : "follow-up task"} declined`;
    case "declined":
      return "Declined. Nothing was added.";
    case "not_a_lead":
      return "Not a sales enquiry. Nothing to do.";
    case "existing_customer":
      return "Already a customer. Nothing to add.";
    case "reply_saved":
      return "Reply saved as a Gmail draft. Not sent.";
    default:
      return "Finished.";
  }
}

function capitalise(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function joinWords(words: string[]): string {
  return words.length <= 1 ? (words[0] ?? "") : `${words.slice(0, -1).join(", ")} and ${words.at(-1)}`;
}

/** The line under the customer's name: their company (or address), and whether the
 * CRM check found them as an existing customer. */
export function customerDetail(enquiry: Enquiry): string {
  const name = customerName(enquiry);
  const company = enquiry.company?.trim() ?? "";
  const sender = enquiry.sender?.trim() ?? "";
  let base = "";
  if (company && company !== name) base = company;
  else if (sender && sender !== name) base = sender;
  const parts = [base, enquiry.duplicate_status === "exact_match" ? "existing customer" : ""];
  return parts.filter(Boolean).join(" · ");
}

export { customerName, subjectOf };

// Times, in the browser's own time zone

function isSameLocalDay(value: string | null, now: Date): boolean {
  if (!value) return false;
  const date = new Date(value);
  return date.getFullYear() === now.getFullYear() && date.getMonth() === now.getMonth() && date.getDate() === now.getDate();
}

const CLOCK = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false });
const DAY = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short" });
const DAY_YEAR = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric" });

/** "Today 08:12", "Yesterday", "20 Nov", or "20 Nov 2025" for another year. */
export function timeLabel(value: string | null, now: Date): string {
  if (!value) return "";
  const date = new Date(value);
  if (isSameLocalDay(value, now)) return `Today ${CLOCK.format(date)}`;
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (isSameLocalDay(value, yesterday)) return "Yesterday";
  return date.getFullYear() === now.getFullYear() ? DAY.format(date) : DAY_YEAR.format(date);
}

export const EMPTY_TAB: Record<Category, string> = {
  "to-decide": "Nothing is ready for action right now.",
  "needs-attention": "Nothing needs review.",
  done: "Nothing completed yet.",
};
