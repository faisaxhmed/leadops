import { describe, expect, it } from "vitest";

import { enquiry } from "../test/factories";
import { detail } from "../test/reviewFactories";
import {
  actionStatus,
  classificationWords,
  duplicateWords,
  intentWords,
  orderedFields,
  priorityExplanation,
  skipWords,
  taskTarget,
} from "./model";

describe("priority explanation", () => {
  it.each([
    [{ priority: "high", priority_reason: "urgent_relevant_enquiry", urgency_reason: "within_days", urgency_days: 3 },
      "High because it asks for a service you offer and needs it within 3 days, inside your urgency window."],
    [{ priority: "high", priority_reason: "urgent_relevant_enquiry", urgency_reason: "within_days", urgency_days: 1 },
      "High because it asks for a service you offer and needs it within 1 day, inside your urgency window."],
    [{ priority: "high", priority_reason: "urgent_relevant_enquiry", urgency_reason: "urgent_phrase", urgency_phrase: "asap" },
      'High because it asks for a service you offer and says "asap", one of your urgency phrases.'],
    [{ priority: "medium", priority_reason: "relevant_enquiry", urgency_reason: "no_urgency_found" },
      "Medium because it asks for a service you offer, with no urgent deadline."],
    [{ priority: "medium", priority_reason: "relevant_enquiry", urgency_reason: "negated", urgency_phrase: "urgent" },
      "Medium because it asks for a service you offer; it mentions urgency but says it isn't urgent."],
    [{ priority: "low", priority_reason: "service_fit_uncertain", service_fit: "unknown" },
      "Low because LeadOps couldn't match it clearly to a service you offer."],
    [{ priority: "low", priority_reason: "service_fit_uncertain", service_fit: "out_of_scope" },
      "Low because it asks for something outside the services you offer."],
    [{ priority: "high", priority_reason: null },
      "The reason for this priority wasn't recorded (it was processed before LeadOps kept it)."],
  ])("explains %o from the stored rule outcome", (fields, expected) => {
    expect(priorityExplanation(enquiry(fields))).toBe(expected);
  });

  it("explains nothing without a priority", () => {
    expect(priorityExplanation(enquiry({ priority: null, priority_reason: null }))).toBeNull();
  });
});

describe("plain words for codes", () => {
  it("words the assessment and keeps unknown codes as they are", () => {
    expect(classificationWords(enquiry())).toEqual({
      title: "A sales enquiry with the details needed to act on it",
      reason: "It names what they need, how to reach them and their company.",
    });
    expect(classificationWords(enquiry({ classification: "brand_new", classification_reason: "odd" }))).toEqual({
      title: "brand_new",
      reason: "odd",
    });
    expect(classificationWords(enquiry({ classification: null }))).toBeNull();
    expect(intentWords("sales_enquiry")).toBe("Asking to buy a service");
    expect(intentWords(null)).toBeNull();
  });

  it("describes the existing customer check, including uncertain results", () => {
    expect(duplicateWords("no_match", "nothing_found")).toEqual({
      title: "No existing customer found",
      reason: "Nothing in Salesforce matched.",
    });
    expect(duplicateWords("possible_match", "domain_or_company_match").title).toBe("Possibly an existing customer");
    expect(duplicateWords("ambiguous", "multiple_email_matches").reason).toBe(
      "More than one record in Salesforce has this email address.",
    );
    expect(duplicateWords("lookup_failed", "search_failed").title).toBe("The check failed");
    expect(duplicateWords(null, null).title).toBe("Not checked");
  });

  it("says why nothing was prepared, without repeating the obvious", () => {
    expect(skipWords(enquiry({ lead_skip: "crm_match_found", task_skip: "lead_not_proposed" }))).toEqual([
      "No new lead, because they may already be in Salesforce.",
    ]);
    expect(skipWords(enquiry({ lead_skip: "company_missing", task_skip: "no_followup_recommended" }))).toEqual([
      "No new lead, because no company name was given.",
      "No follow-up task, because no follow-up was needed.",
    ]);
  });
});

describe("proposed changes", () => {
  it.each([
    ["proposed", null, "Waiting for your approval", "waiting"],
    ["expired", null, "The approval expired. It needs approving again.", "waiting"],
    ["approved", null, "Approved, not added yet", "ready"],
    ["retry_allowed", "record_absent", "Ready to try again", "ready"],
    ["executing", null, "Being added to Salesforce now", "ready"],
    ["succeeded", null, "Added to Salesforce", "done"],
    ["rejected", null, "Declined. Nothing was added.", "closed"],
    ["superseded", null, "Replaced by a newer version", "closed"],
    ["outcome_unknown", "timeout", "We're not sure it was saved. Check Salesforce before anything else.", "problem"],
    ["failed", "DUPLICATE_VALUE", "Salesforce says it may already exist. Check Salesforce.", "problem"],
    ["failed", "FIELD_CUSTOM_VALIDATION_EXCEPTION", "Salesforce didn't accept it. Nothing was added.", "problem"],
    ["not_sent", "crm_unavailable", "Not sent. Nothing was added.", "problem"],
    ["needs_review", "crm_changed", "Needs a look in Salesforce. LeadOps won't retry it.", "problem"],
  ])("words status %s (%s)", (status, error_code, text, tone) => {
    expect(actionStatus(detail({ status, error_code }))).toEqual({ text, tone });
  });

  it("orders Lead fields as a person reads them and keeps every field", () => {
    const lead = detail();
    expect(orderedFields(lead).map((field) => field.name)).toEqual([
      "FirstName",
      "LastName",
      "Company",
      "Email",
      "LeadSource",
      "Status",
      "LeadOps_Key__c",
    ]);
    const extra = detail({ fields: [...lead.fields, { name: "Website", value: "x" }] });
    expect(orderedFields(extra).map((field) => field.name)).toContain("Website");
  });

  it("names who a follow-up task is for", () => {
    const steps = new Map([[1, 1]]);
    expect(
      taskTarget(detail({ sobject: "Task", who: { record_id: null, lead_key: "gmail:m1", lead_action_row: 1 } }), steps),
    ).toBe("The new lead from step 1");
    expect(
      taskTarget(detail({ sobject: "Task", who: { record_id: "003xx", lead_key: null, lead_action_row: null } }), steps),
    ).toBe("Their existing record in Salesforce");
    expect(taskTarget(detail(), steps)).toBeNull();
  });
});
