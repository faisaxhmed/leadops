import type { components } from "../api/schema";
import type { Enquiry } from "../api/client";

export type ActionDetail = components["schemas"]["ActionDetailOut"];

// Every code below comes from the API; each is put in plain words. An unknown code is
// shown as it is rather than guessed at.

const INTENT: Record<string, string> = {
  sales_enquiry: "Asking to buy a service",
  support_request: "Asking for help or support",
  partnership: "Proposing a partnership",
  other: "Something else",
};

export function intentWords(intent: string | null): string | null {
  return intent ? (INTENT[intent] ?? intent) : null;
}

const CLASSIFICATION: Record<string, string> = {
  qualified: "A sales enquiry with the details needed to act on it",
  needs_clarification: "A sales enquiry, but some details are missing",
  not_a_lead: "Not a sales enquiry",
  manual_review: "Needs a person to judge",
};

const CLASSIFICATION_REASON: Record<string, string> = {
  essentials_present: "It names what they need, how to reach them and their company.",
  essentials_missing: "Some details needed to add them as a lead are missing.",
  automated_message: "It looks like an automated message.",
  bulk_message: "It looks like a newsletter or bulk message.",
  conflict_bulk_vs_enquiry: "It reads like an enquiry but was sent like a bulk message.",
  support_request: "It asks for support rather than a new service.",
  partnership: "It proposes a partnership rather than buying a service.",
  not_an_enquiry: "It isn't asking for any of your services.",
  conflict_intent_vs_service: "It mentions one of your services but doesn't read like a sales enquiry.",
  out_of_scope_service: "It asks only for services you don't offer.",
  conflict_service_scope: "It mentions both services you offer and ones you don't.",
};

export function classificationWords(enquiry: Enquiry): { title: string; reason: string | null } | null {
  if (!enquiry.classification) return null;
  return {
    title: CLASSIFICATION[enquiry.classification] ?? enquiry.classification,
    reason: enquiry.classification_reason
      ? (CLASSIFICATION_REASON[enquiry.classification_reason] ?? enquiry.classification_reason)
      : null,
  };
}

const MISSING: Record<string, string> = {
  business_need: "what they need",
  contact: "how to reach them",
  company: "their company name",
};

export function missingWords(enquiry: Enquiry): string[] {
  return enquiry.missing.map((code) => MISSING[code] ?? code);
}

/** Why the rules gave this priority, from the stored outcome of the priority rule. */
export function priorityExplanation(enquiry: Enquiry): string | null {
  if (!enquiry.priority) return null;
  switch (enquiry.priority_reason) {
    case "urgent_relevant_enquiry": {
      if (enquiry.urgency_reason === "within_days" && enquiry.urgency_days !== null) {
        const days = enquiry.urgency_days === 1 ? "1 day" : `${enquiry.urgency_days} days`;
        return `High because it asks for a service you offer and needs it within ${days}, inside your urgency window.`;
      }
      if (enquiry.urgency_phrase) {
        return `High because it asks for a service you offer and says "${enquiry.urgency_phrase}", one of your urgency phrases.`;
      }
      return "High because it asks for a service you offer and says it is urgent.";
    }
    case "relevant_enquiry":
      return enquiry.urgency_reason === "negated"
        ? "Medium because it asks for a service you offer; it mentions urgency but says it isn't urgent."
        : "Medium because it asks for a service you offer, with no urgent deadline.";
    case "service_fit_uncertain":
      return enquiry.service_fit === "out_of_scope"
        ? "Low because it asks for something outside the services you offer."
        : "Low because LeadOps couldn't match it clearly to a service you offer.";
    default:
      return "The reason for this priority wasn't recorded (it was processed before LeadOps kept it).";
  }
}

const DUPLICATE_STATUS: Record<string, string> = {
  no_match: "No existing customer found",
  exact_match: "Already a customer",
  possible_match: "Possibly an existing customer",
  ambiguous: "More than one possible customer",
  incomplete_search: "The check couldn't be completed",
  lookup_failed: "The check failed",
};

const DUPLICATE_REASON: Record<string, string> = {
  nothing_found: "Nothing in Salesforce matched.",
  only_partial_company_matches: "Only companies with partly similar names were found, so they were not treated as a match.",
  unique_email_match: "Exactly one person in Salesforce has this email address.",
  domain_or_company_match: "A company with the same email domain or name exists in Salesforce.",
  multiple_email_matches: "More than one record in Salesforce has this email address.",
  email_search_truncated: "So many records matched the email address that not all could be checked.",
  email_match_company_conflict: "The email address matches a record that belongs to a different company.",
  search_truncated: "So many records matched that not all could be checked.",
  nothing_searchable: "The enquiry had nothing LeadOps could search for.",
  search_failed: "Salesforce could not be searched at the time.",
};

export function duplicateWords(status: string | null, reason: string | null): { title: string; reason: string | null } {
  if (!status) {
    return { title: "Not checked", reason: "The check for existing customers did not run for this enquiry." };
  }
  return {
    title: DUPLICATE_STATUS[status] ?? status,
    reason: reason ? (DUPLICATE_REASON[reason] ?? reason) : null,
  };
}

const SEARCH_LABEL: Record<string, string> = {
  email: "Email address",
  email_domain: "Email domain",
  company: "Company name",
  name: "Name",
};

export function searchLabel(criterion: string): string {
  return SEARCH_LABEL[criterion] ?? criterion;
}

const LEAD_SKIP: Record<string, string> = {
  extraction_blocked: "the AI couldn't read the email",
  not_qualified: "it isn't a sales enquiry with all the details needed",
  lookup_not_run: "the check for existing customers didn't run",
  lookup_failed: "the check for existing customers failed",
  lookup_incomplete: "the check for existing customers wasn't complete",
  crm_match_found: "they may already be in Salesforce",
  company_missing: "no company name was given",
  email_not_extracted: "no email address was found in the enquiry",
  contact_name_missing: "no contact name was found",
  plan_mismatch: "the checks didn't line up, so LeadOps stopped to be safe",
  search_not_revalidatable: "the checks couldn't be repeated safely before adding",
  invalid_lead_fields: "some details weren't valid for Salesforce",
  invalid_enquiry_id: "the enquiry's reference wasn't valid",
};

const TASK_SKIP: Record<string, string> = {
  no_followup_recommended: "no follow-up was needed",
  lead_not_proposed: "no new lead was prepared",
  target_not_person: "the existing record isn't a person a task can be linked to",
  lookup_incomplete: "the check for existing customers wasn't complete",
  plan_mismatch: "the checks didn't line up, so LeadOps stopped to be safe",
  search_not_revalidatable: "the checks couldn't be repeated safely before adding",
  invalid_task_fields: "some details weren't valid for Salesforce",
};

export function skipWords(enquiry: Enquiry): string[] {
  const reasons: string[] = [];
  if (enquiry.lead_skip) reasons.push(`No new lead, because ${LEAD_SKIP[enquiry.lead_skip] ?? enquiry.lead_skip}.`);
  if (enquiry.task_skip && enquiry.task_skip !== "lead_not_proposed") {
    reasons.push(`No follow-up task, because ${TASK_SKIP[enquiry.task_skip] ?? enquiry.task_skip}.`);
  }
  return reasons;
}

const BLOCK_REASON: Record<string, string> = {
  refusal: "The AI declined to read this email.",
  attempts_exhausted: "The AI's answer couldn't be used, even after a second try.",
  api_error: "The AI service could not be reached or rejected the request.",
  no_usable_details: "The email didn't contain details the AI could use.",
  enquiry_too_long: "The email is too long for the AI to read.",
};

export function blockWords(reason: string | null): string {
  return reason ? (BLOCK_REASON[reason] ?? reason) : "The AI couldn't read this email.";
}

// Proposed changes

export function actionTitle(action: ActionDetail): string {
  return action.sobject === "Lead" ? "Add a new lead" : "Add a follow-up task";
}

const FIELD_LABEL: Record<string, Record<string, string>> = {
  Lead: {
    FirstName: "First name",
    LastName: "Last name",
    Company: "Company",
    Email: "Email",
    LeadSource: "Lead source",
    Status: "Lead status",
    LeadOps_Key__c: "LeadOps reference",
  },
  Task: {
    Subject: "Subject",
    Priority: "Task priority",
    Status: "Task status",
    LeadOps_Action_Key__c: "LeadOps reference",
  },
};

export function fieldLabel(sobject: string, field: string): string {
  return FIELD_LABEL[sobject]?.[field] ?? field;
}

/** The Lead fields in the order a person reads them; anything else follows as given. */
export function orderedFields(action: ActionDetail): { name: string; value: string }[] {
  const order =
    action.sobject === "Lead"
      ? ["FirstName", "LastName", "Company", "Email", "LeadSource", "Status", "LeadOps_Key__c"]
      : ["Subject", "Priority", "Status", "LeadOps_Action_Key__c"];
  const rank = (name: string) => {
    const index = order.indexOf(name);
    return index === -1 ? order.length : index;
  };
  return [...action.fields].sort((a, b) => rank(a.name) - rank(b.name));
}

export interface StatusWords {
  text: string;
  tone: "waiting" | "ready" | "done" | "problem" | "closed";
}

export function actionStatus(action: ActionDetail): StatusWords {
  switch (action.status) {
    case "proposed":
      return { text: "Waiting for your approval", tone: "waiting" };
    case "expired":
      return { text: "The approval expired. It needs approving again.", tone: "waiting" };
    case "approved":
      return { text: "Approved, not added yet", tone: "ready" };
    case "retry_allowed":
      return { text: "Ready to try again", tone: "ready" };
    case "executing":
      return { text: "Being added to Salesforce now", tone: "ready" };
    case "succeeded":
      return { text: "Added to Salesforce", tone: "done" };
    case "rejected":
      return { text: "Declined. Nothing was added.", tone: "closed" };
    case "superseded":
      return { text: "Replaced by a newer version", tone: "closed" };
    case "outcome_unknown":
      return { text: "We're not sure it was saved. Check Salesforce before anything else.", tone: "problem" };
    case "failed":
      return ["DUPLICATE_VALUE", "key_exists"].includes(action.error_code ?? "")
        ? { text: "Salesforce says it may already exist. Check Salesforce.", tone: "problem" }
        : { text: "Salesforce didn't accept it. Nothing was added.", tone: "problem" };
    case "not_sent":
      return { text: "Not sent. Nothing was added.", tone: "problem" };
    case "needs_review":
      return { text: "Needs a look in Salesforce. LeadOps won't retry it.", tone: "problem" };
    default:
      return { text: action.status, tone: "waiting" };
  }
}

const FLAG: Record<string, string> = {
  name_split_suggested: "The first and last name were split automatically. Check they're right.",
};

export function flagWords(flag: string): string {
  return FLAG[flag] ?? flag;
}

/** Who a follow-up task is for, in words. */
export function taskTarget(action: ActionDetail, steps: Map<number, number>): string | null {
  const who = action.who;
  if (!who) return null;
  if (who.record_id) return "Their existing record in Salesforce";
  const step = who.lead_action_row !== null ? steps.get(who.lead_action_row) : undefined;
  return step !== undefined ? `The new lead from step ${step}` : "The new lead LeadOps prepared";
}

const DATE_TIME = new Intl.DateTimeFormat("en-GB", {
  weekday: "short",
  day: "numeric",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

export function dateTime(value: string | null | undefined): string {
  return value ? DATE_TIME.format(new Date(value)) : "";
}

// Decision-first summaries for the review page

/** Statuses in which a change still waits for a person's decision or for being added. */
export const OPEN_STATUSES = new Set(["proposed", "expired", "approved", "retry_allowed"]);

function field(action: ActionDetail, name: string): string | null {
  return action.fields.find((candidate) => candidate.name === name)?.value ?? null;
}

function fullNameOf(enquiry: Enquiry, actions: ActionDetail[]): string | null {
  const lead = actions.find((action) => action.sobject === "Lead");
  const leadName = lead ? [field(lead, "FirstName"), field(lead, "LastName")].filter(Boolean).join(" ") : "";
  return enquiry.contact_name?.trim() || leadName || null;
}

/** How the plan names the customer: their first name when known. */
export function shortNameOf(enquiry: Enquiry, actions: ActionDetail[]): string {
  return fullNameOf(enquiry, actions)?.split(/\s+/)[0] ?? "this customer";
}

function possessive(name: string): string {
  return name === "this customer" ? "this customer's" : `${name}'s`;
}

/** What LeadOps is ready to do, as one sentence (it follows "LeadOps is ready to"),
 * from the changes still waiting. Null when nothing waits. */
export function recommendation(enquiry: Enquiry, actions: ActionDetail[]): string | null {
  const open = actions.filter((action) => OPEN_STATUSES.has(action.status));
  const lead = open.find((action) => action.sobject === "Lead");
  const task = open.find((action) => action.sobject === "Task");
  const name = shortNameOf(enquiry, actions);
  if (lead && task) return `Add ${name} to Salesforce and create a follow-up task.`;
  if (lead) return `Add ${name} to Salesforce.`;
  if (task) return `Create a follow-up task for ${name}.`;
  return null;
}

/** The plan step's title: what LeadOps will do. */
export function stepTitle(enquiry: Enquiry, actions: ActionDetail[], action: ActionDetail): string {
  return action.sobject === "Lead" ? `Add ${shortNameOf(enquiry, actions)} to Salesforce` : "Create a follow-up task";
}

/** One line under a plan step, in the customer's terms. */
export function stepLine(enquiry: Enquiry, actions: ActionDetail[], action: ActionDetail): string {
  if (action.sobject === "Lead") {
    const name = [field(action, "FirstName"), field(action, "LastName")].filter(Boolean).join(" ");
    return [name, field(action, "Company")].filter(Boolean).join(" · ");
  }
  const name = possessive(shortNameOf(enquiry, actions));
  if (action.who?.record_id) return `For ${name} existing Salesforce record`;
  if (action.who) return `For ${name} new lead record`;
  return "A follow-up task in Salesforce";
}

/** One line that says what a proposed change contains, without field names. */
export function stepSummary(action: ActionDetail): string {
  if (action.sobject === "Lead") {
    const name = [field(action, "FirstName"), field(action, "LastName")].filter(Boolean).join(" ");
    return [name, field(action, "Company"), field(action, "Email")].filter(Boolean).join(" · ");
  }
  const subject = field(action, "Subject");
  return subject ? `“${subject}”` : "A follow-up task";
}

export interface QuickCheck {
  topic: "customer" | "fit" | "priority";
  title: string;
  detail: string | null;
  tone: "ok" | "info" | "risk" | "high" | "medium" | "low";
}

/** The three checks in plain business language, each only as strong as the stored
 * evidence behind it. */
export function quickChecks(enquiry: Enquiry): QuickCheck[] {
  if (enquiry.extraction_status !== "ok") {
    return [{ topic: "fit", title: "Couldn't be read", detail: "The AI couldn't read this email.", tone: "risk" }];
  }
  const checks: QuickCheck[] = [customerQuickCheck(enquiry)];
  const fit = fitQuickCheck(enquiry);
  if (fit) checks.push(fit);
  const priority = priorityQuickCheck(enquiry);
  if (priority) checks.push(priority);
  return checks;
}

function customerQuickCheck(enquiry: Enquiry): QuickCheck {
  const reason = duplicateWords(enquiry.duplicate_status, enquiry.duplicate_reason).reason;
  switch (enquiry.duplicate_status) {
    case "no_match":
      return { topic: "customer", title: "New customer", detail: "No matching record found in Salesforce", tone: "ok" };
    case "exact_match":
      return { topic: "customer", title: "Existing customer", detail: "Already found in Salesforce", tone: "ok" };
    case "possible_match":
      return { topic: "customer", title: "Possible existing customer", detail: reason, tone: "risk" };
    case "ambiguous":
      return { topic: "customer", title: "Unclear customer match", detail: reason, tone: "risk" };
    case "incomplete_search":
      return { topic: "customer", title: "Customer check incomplete", detail: reason, tone: "risk" };
    case "lookup_failed":
      return { topic: "customer", title: "Customer check failed", detail: reason, tone: "risk" };
    case null:
      return { topic: "customer", title: "Customer not checked", detail: null, tone: "info" };
    default:
      return { topic: "customer", title: enquiry.duplicate_status, detail: reason, tone: "info" };
  }
}

function fitQuickCheck(enquiry: Enquiry): QuickCheck | null {
  const services = enquiry.services.join(", ").toLowerCase();
  switch (enquiry.classification) {
    case "qualified":
      return {
        topic: "fit",
        title: "Good fit",
        detail: services ? `Matches the services you offer: ${services}` : "Matches the services you offer",
        tone: "ok",
      };
    case "needs_clarification":
      return { topic: "fit", title: "Details missing", detail: `Missing: ${missingWords(enquiry).join(", ")}`, tone: "risk" };
    case "not_a_lead":
      return { topic: "fit", title: "Not a sales enquiry", detail: classificationWords(enquiry)?.reason ?? null, tone: "info" };
    case "manual_review":
      return { topic: "fit", title: "Needs your judgement", detail: classificationWords(enquiry)?.reason ?? null, tone: "risk" };
    default:
      return null;
  }
}

function priorityQuickCheck(enquiry: Enquiry): QuickCheck | null {
  if (!enquiry.priority) return null;
  const title = `${enquiry.priority.charAt(0).toUpperCase()}${enquiry.priority.slice(1)} priority`;
  let detail: string | null = null;
  switch (enquiry.priority_reason) {
    case "urgent_relevant_enquiry":
      if (enquiry.urgency_reason === "within_days" && enquiry.urgency_days !== null) {
        detail = `Needed within ${enquiry.urgency_days === 1 ? "1 day" : `${enquiry.urgency_days} days`}`;
      } else if (enquiry.urgency_phrase) {
        detail = `Customer says “${enquiry.urgency_phrase}”`;
      } else {
        detail = "Customer says it is urgent";
      }
      break;
    case "relevant_enquiry":
      detail = enquiry.urgency_reason === "negated" ? "Customer says it isn't urgent" : "No urgent deadline identified";
      break;
    case "service_fit_uncertain":
      detail = enquiry.service_fit === "out_of_scope" ? "Asks for something you don't offer" : "Unclear which service they need";
      break;
  }
  const tone = enquiry.priority === "high" ? "high" : enquiry.priority === "low" ? "low" : "medium";
  return { topic: "priority", title, detail, tone };
}

const RISKY_CLASSIFICATION_REASONS = new Set([
  "conflict_bulk_vs_enquiry",
  "conflict_intent_vs_service",
  "conflict_service_scope",
]);

/** What a person should know before deciding: uncertain matches, failed or incomplete
 * checks, conflicts, missing details, automatic guesses and changes that can't be shown.
 * Shown in full, never folded away. */
export function risks(enquiry: Enquiry, loads: ({ detail: ActionDetail } | { problem: string })[]): string[] {
  const found: string[] = [];
  if (enquiry.processing_status !== "failed" && enquiry.extraction_status && enquiry.extraction_status !== "ok") {
    found.push(`${blockWords(enquiry.block_reason)} Please read it in Gmail yourself.`);
  }
  if (enquiry.duplicate_status && !["no_match", "exact_match"].includes(enquiry.duplicate_status)) {
    const words = duplicateWords(enquiry.duplicate_status, enquiry.duplicate_reason);
    found.push(words.reason ? `${words.title}. ${words.reason}` : `${words.title}.`);
  } else if (enquiry.duplicate_reason === "email_match_company_conflict") {
    found.push(DUPLICATE_REASON.email_match_company_conflict ?? enquiry.duplicate_reason);
  }
  if (enquiry.classification_reason && RISKY_CLASSIFICATION_REASONS.has(enquiry.classification_reason)) {
    found.push(CLASSIFICATION_REASON[enquiry.classification_reason] ?? enquiry.classification_reason);
  }
  if (enquiry.missing.length > 0) {
    found.push(`Missing from the enquiry: ${missingWords(enquiry).join(", ")}.`);
  }
  const steps = loads.filter((load) => !("detail" in load) || load.detail.status !== "superseded");
  for (const load of steps) {
    if (!("detail" in load)) {
      found.push("A proposed Salesforce change failed LeadOps' safety check and can't be shown or approved.");
    } else if (OPEN_STATUSES.has(load.detail.status)) {
      const label = load.detail.sobject === "Lead" ? "New lead" : "Follow-up task";
      for (const flag of load.detail.review_flags) found.push(`${label}: ${flagWords(flag)}`);
    }
  }
  return found;
}

// Readable changes: every payload field in plain words, technical keys kept for the
// technical view.

/** Fields that identify the action for LeadOps (idempotency keys). Shown only in the
 * technical view; they are still part of the payload. */
export const TECHNICAL_FIELDS = new Set(["LeadOps_Key__c", "LeadOps_Action_Key__c"]);

const READABLE_LABEL: Record<string, Record<string, string>> = {
  Lead: { Company: "Company", Email: "Email", LeadSource: "Source", Status: "Status" },
  Task: { Priority: "Priority", Status: "Status" },
};

export interface ReadableChange {
  label: string;
  value: string;
}

/** What one action will create, in plain words. Every payload field except the
 * technical keys appears here; first and last name are shown together. */
export function readableChanges(enquiry: Enquiry, actions: ActionDetail[], action: ActionDetail): ReadableChange[] {
  const rows: ReadableChange[] = [];
  const used = new Set<string>();
  if (action.sobject === "Lead") {
    const name = [field(action, "FirstName"), field(action, "LastName")].filter(Boolean).join(" ");
    if (name) rows.push({ label: "Name", value: name });
    used.add("FirstName").add("LastName");
  } else {
    const subject = field(action, "Subject");
    if (subject !== null) rows.push({ label: "Task", value: subject });
    used.add("Subject");
    const person = fullNameOf(enquiry, actions);
    if (action.who?.record_id) {
      rows.push({ label: "For", value: person ? `${person} · existing Salesforce record` : "Their existing Salesforce record" });
    } else if (action.who) {
      rows.push({ label: "For", value: person ? `${person} · new lead` : "The new lead" });
    }
  }
  for (const item of orderedFields(action)) {
    if (used.has(item.name) || TECHNICAL_FIELDS.has(item.name)) continue;
    rows.push({ label: READABLE_LABEL[action.sobject]?.[item.name] ?? fieldLabel(action.sobject, item.name), value: item.value });
  }
  return rows;
}

// The decision the review page asks for next. It follows the enquiry's next step from
// the API (the action it names and what it needs); one move concerns one action.

export type DecisionKind =
  | "approve"
  | "decline_only"
  | "proceed"
  | "retry"
  | "reconcile"
  | "in_progress"
  | "blocked";

export interface Decision {
  kind: DecisionKind;
  action: ActionDetail;
  step: number;
  /** approve: the earlier approval expired. */
  again: boolean;
}

/** The next move for the person, or null when nothing is theirs to do. */
export function nextDecision(enquiry: Enquiry, current: ActionDetail[]): Decision | null {
  const index = current.findIndex((action) => action.row_id === enquiry.next_row_id);
  const action = current[index];
  if (!action) return null;
  const make = (kind: DecisionKind, again = false): Decision => ({ kind, action, step: index + 1, again });
  const dependency = action.dependency?.status;
  switch (enquiry.next_step) {
    case "approve":
    case "approve_again":
      if (dependency === "rejected") return make("decline_only");
      return make("approve", enquiry.next_step === "approve_again");
    case "add_to_salesforce":
      if (dependency === "rejected") return make("decline_only");
      if (dependency !== undefined && dependency !== "succeeded") return null;
      return make("proceed");
    case "try_again":
      return action.grant ? make("proceed") : make("approve", true);
    case "retry_possible":
      return make("retry");
    case "check_salesforce":
      return make("reconcile");
    case "adding_in_progress":
      return make("in_progress");
    case "not_added":
    case "review_in_salesforce":
      return make("blocked");
    default:
      return null;
  }
}

/** When an earlier step was added but a later one was not (or is uncertain), say so. */
export function partialOutcome(enquiry: Enquiry, current: ActionDetail[], decision: Decision | null): string | null {
  if (!decision || decision.action.sobject !== "Task") return null;
  const lead = current.find((action) => action.sobject === "Lead" && action.status === "succeeded");
  if (!lead) return null;
  const name = shortNameOf(enquiry, current);
  switch (decision.kind) {
    case "retry":
      return `${name} was added to Salesforce, but the follow-up task was not.`;
    case "reconcile":
      return `${name} was added to Salesforce. It isn't confirmed yet whether the follow-up task was saved.`;
    case "blocked":
      return decision.action.status === "needs_review"
        ? `${name} was added to Salesforce. The follow-up task needs a look in Salesforce.`
        : `${name} was added to Salesforce, but the follow-up task was not.`;
    default:
      return null;
  }
}

/** Why a move did not go through, in plain words. A lost answer during an attempt is
 * never reported as "nothing happened": the reloaded state is what counts. */
export function decisionError(code: string, attempt: boolean): string {
  switch (code) {
    case "network":
      return attempt
        ? "LeadOps couldn't confirm what happened. The latest saved state is shown."
        : "LeadOps couldn't be reached. Please try again.";
    case "crm_unavailable":
      return "LeadOps couldn't connect to Salesforce, so nothing was sent. Please try again in a moment.";
    case "invalid_reviewer":
      return "Your reviewer name isn't valid. Set it up again and retry.";
    case "plan_running":
      return "LeadOps is already handling this enquiry. The latest state is shown.";
    default:
      return "This step changed since you opened it. The latest state is shown; please review it again.";
  }
}
