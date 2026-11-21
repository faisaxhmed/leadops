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
