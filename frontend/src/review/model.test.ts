import { describe, expect, it } from "vitest";

import { enquiry } from "../test/factories";
import { detail, taskDetail } from "../test/reviewFactories";
import {
  actionStatus,
  classificationWords,
  duplicateWords,
  quickChecks,
  intentWords,
  nextDecision,
  orderedFields,
  partialOutcome,
  priorityExplanation,
  recommendation,
  risks,
  skipWords,
  stepLine,
  stepSummary,
  stepTitle,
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

describe("decision-first summaries", () => {
  const person = enquiry({ contact_name: "Emma Larsen" });

  it("says what LeadOps is ready to do, from the changes still waiting", () => {
    expect(recommendation(person, [detail(), taskDetail()])).toBe("Add Emma to Salesforce and create a follow-up task.");
    expect(recommendation(person, [detail()])).toBe("Add Emma to Salesforce.");
    expect(recommendation(person, [detail({ status: "succeeded" }), taskDetail()])).toBe("Create a follow-up task for Emma.");
    const onRecord = taskDetail({ who: { record_id: "003X", lead_key: null, lead_action_row: null }, dependency: null });
    expect(recommendation(person, [onRecord])).toBe("Create a follow-up task for Emma.");
    expect(recommendation(person, [detail({ status: "rejected" }), taskDetail({ status: "succeeded" })])).toBeNull();
    expect(recommendation(enquiry({ contact_name: null }), [detail()])).toBe("Add Sigrid to Salesforce.");
  });

  it("names each step as work LeadOps does, in the customer's terms", () => {
    const actions = [detail(), taskDetail()];
    expect(stepTitle(person, actions, detail())).toBe("Add Emma to Salesforce");
    expect(stepLine(person, actions, detail())).toBe("Sigrid Testdal · Nordlys Testkontor AS");
    expect(stepTitle(person, actions, taskDetail())).toBe("Create a follow-up task");
    expect(stepLine(person, actions, taskDetail())).toBe("For Emma's new lead record");
    const onRecord = taskDetail({ who: { record_id: "003X", lead_key: null, lead_action_row: null } });
    expect(stepLine(person, [onRecord], onRecord)).toBe("For Emma's existing Salesforce record");
    expect(stepSummary(taskDetail())).toBe("“Follow up on enquiry: Office cleaning”");
  });

  it("words the customer check plainly and marks only uncertain results as risks", () => {
    expect(quickChecks(enquiry({ duplicate_status: "no_match" }))[0]).toEqual({
      topic: "customer",
      title: "New customer",
      detail: "No matching record found in Salesforce",
      tone: "ok",
    });
    expect(quickChecks(enquiry({ duplicate_status: "exact_match" }))[0]?.title).toBe("Existing customer");
    for (const [status, title] of [
      ["possible_match", "Possible existing customer"],
      ["ambiguous", "Unclear customer match"],
      ["incomplete_search", "Customer check incomplete"],
      ["lookup_failed", "Customer check failed"],
    ]) {
      const check = quickChecks(enquiry({ duplicate_status: status }))[0]!;
      expect([check.title, check.tone]).toEqual([title, "risk"]);
    }
  });

  it("claims fit and urgency only from stored evidence", () => {
    const fit = (overrides: Parameters<typeof enquiry>[0]) =>
      quickChecks(enquiry(overrides)).find((check) => check.topic === "fit");
    const priority = (overrides: Parameters<typeof enquiry>[0]) =>
      quickChecks(enquiry(overrides)).find((check) => check.topic === "priority");
    expect(fit({ classification: "qualified", services: ["Office cleaning"] })).toMatchObject({
      title: "Good fit",
      detail: "Matches the services you offer: office cleaning",
    });
    expect(fit({ classification: "needs_clarification", missing: ["company"] })).toMatchObject({
      title: "Details missing",
      detail: "Missing: their company name",
      tone: "risk",
    });
    expect(fit({ classification: "manual_review" })?.title).toBe("Needs your judgement");
    expect(
      priority({ priority: "high", priority_reason: "urgent_relevant_enquiry", urgency_reason: "within_days", urgency_days: 3 }),
    ).toMatchObject({ title: "High priority", detail: "Needed within 3 days" });
    expect(priority({ priority: "high", priority_reason: "urgent_relevant_enquiry", urgency_reason: "urgent_phrase", urgency_phrase: "asap" }))
      .toMatchObject({ detail: "Customer says “asap”" });
    expect(priority({ priority: "low", priority_reason: "service_fit_uncertain", service_fit: "out_of_scope" })?.detail).toBe(
      "Asks for something you don't offer",
    );
    expect(priority({ priority: "medium", priority_reason: null })).toMatchObject({ title: "Medium priority", detail: null });
    expect(priority({ priority: null })).toBeUndefined();
    expect(quickChecks(enquiry({ extraction_status: "blocked" }))).toEqual([
      { topic: "fit", title: "Couldn't be read", detail: "The AI couldn't read this email.", tone: "risk" },
    ]);
  });

  it("lists every risk a person should see before deciding", () => {
    const risky = enquiry({
      duplicate_status: "ambiguous",
      duplicate_reason: "email_match_company_conflict",
      classification_reason: "conflict_service_scope",
      missing: ["company"],
    });
    expect(risks(risky, [{ detail: detail() }, { problem: "integrity_failure" }])).toEqual([
      "More than one possible customer. The email address matches a record that belongs to a different company.",
      "It mentions both services you offer and ones you don't.",
      "Missing from the enquiry: their company name.",
      "New lead: The first and last name were split automatically. Check they're right.",
      "A proposed Salesforce change failed LeadOps' safety check and can't be shown or approved.",
    ]);
  });

  it("lists no risk for a clean enquiry or for flags on finished changes", () => {
    const clean = enquiry({ duplicate_status: "no_match", missing: [] });
    expect(risks(clean, [{ detail: detail({ status: "succeeded" }) }])).toEqual([]);
    expect(risks(enquiry({ duplicate_status: "exact_match", missing: [] }), [])).toEqual([]);
  });

  it("names a failed lookup and an unreadable email as risks", () => {
    expect(risks(enquiry({ duplicate_status: "lookup_failed", duplicate_reason: "search_failed", missing: [] }), [])).toEqual([
      "The check failed. Salesforce could not be searched at the time.",
    ]);
    expect(risks(enquiry({ extraction_status: "blocked", block_reason: "refusal", duplicate_status: null, missing: [] }), [])[0]).toBe(
      "The AI declined to read this email. Please read it in Gmail yourself.",
    );
  });
});

describe("the next decision", () => {
  const grant = { authorizer_id: "faisa", interface: "dashboard", created_at: "2026-11-21T19:00:00Z", expires_at: "2026-11-22T19:00:00Z" };
  const lead = detail();
  const task = taskDetail();
  const on = (next_step: string, next_row_id: number, actions = [lead, task]) =>
    nextDecision(enquiry({ next_step, next_row_id }), actions);

  it("follows the API's next step, one action at a time", () => {
    expect(on("approve", 1)).toMatchObject({ kind: "approve", step: 1, again: false, action: { row_id: 1 } });
    expect(on("approve_again", 1)).toMatchObject({ kind: "approve", again: true });
    expect(on("add_to_salesforce", 1, [detail({ status: "approved", grant }), task])).toMatchObject({ kind: "proceed", step: 1 });
    expect(on("try_again", 1, [detail({ status: "retry_allowed", grant }), task])?.kind).toBe("proceed");
    expect(on("try_again", 1, [detail({ status: "retry_allowed" }), task])).toMatchObject({ kind: "approve", again: true });
    expect(on("retry_possible", 1)?.kind).toBe("retry");
    expect(on("check_salesforce", 1)?.kind).toBe("reconcile");
    expect(on("adding_in_progress", 1)?.kind).toBe("in_progress");
    expect(on("not_added", 1)?.kind).toBe("blocked");
    expect(on("review_in_salesforce", 1)?.kind).toBe("blocked");
    expect(on("check_possible_match", 1)).toBeNull();
    expect(nextDecision(enquiry({ next_step: null, next_row_id: null }), [lead, task])).toBeNull();
  });

  it("never offers to approve or run a task whose lead was declined or isn't added yet", () => {
    const declined = taskDetail({ dependency: { ...task.dependency!, status: "rejected" } });
    expect(on("approve", 2, [detail({ status: "rejected" }), declined])).toMatchObject({ kind: "decline_only", step: 2 });
    expect(on("add_to_salesforce", 2, [detail({ status: "rejected" }), declined])?.kind).toBe("decline_only");
    expect(on("add_to_salesforce", 2, [lead, taskDetail({ status: "approved", grant })])).toBeNull();
  });

  it("states a partial outcome only when the lead was really added", () => {
    const added = detail({ status: "succeeded" });
    const person = enquiry({ contact_name: "Emma Larsen", next_step: "retry_possible", next_row_id: 2 });
    const retry = nextDecision(person, [added, taskDetail({ status: "not_sent" })]);
    expect(partialOutcome(person, [added, taskDetail({ status: "not_sent" })], retry)).toBe(
      "Emma was added to Salesforce, but the follow-up task was not.",
    );
    const unsure = enquiry({ contact_name: "Emma Larsen", next_step: "check_salesforce", next_row_id: 2 });
    const check = nextDecision(unsure, [added, taskDetail({ status: "outcome_unknown" })]);
    expect(partialOutcome(unsure, [added, taskDetail({ status: "outcome_unknown" })], check)).toBe(
      "Emma was added to Salesforce. It isn't confirmed yet whether the follow-up task was saved.",
    );
    expect(partialOutcome(person, [lead, taskDetail({ status: "not_sent" })], retry)).toBeNull();
  });
});
