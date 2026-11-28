import { describe, expect, it } from "vitest";

import type { Enquiry } from "../api/client";
import { action, enquiry } from "../test/factories";
import {
  customerDetail,
  defaultSort,
  groupsFor,
  matchesSearch,
  parseCategory,
  parsePriority,
  parseSort,
  rowLine,
  timeLabel,
  urgencyOf,
} from "./model";

const NOW = new Date(2026, 10, 21, 12, 0); // local time
const local = (day: number, hour: number) => new Date(2026, 10, day, hour, 0).toISOString();
const task = (overrides = {}) => action({ row_id: 2, kind: "crm.create_followup_task", depends_on: 1, ...overrides });

function attention(next_step: string, overrides: Partial<Enquiry> = {}): Enquiry {
  return enquiry({ stage: "needs_attention", next_step, next_row_id: null, actions: [], ...overrides });
}

function done(resolution: string, overrides: Partial<Enquiry> = {}): Enquiry {
  return enquiry({ stage: "done", next_step: null, next_row_id: null, resolution, ...overrides });
}

const options = { priority: "all" as const, query: "", now: NOW };

describe("URL state", () => {
  it("reads categories, priorities and sort orders safely", () => {
    expect(parseCategory(null)).toBe("to-decide");
    expect(parseCategory("done")).toBe("done");
    expect(parseCategory("<script>")).toBe("to-decide");
    expect(parsePriority("high")).toBe("high");
    expect(parsePriority("urgent")).toBe("all");
    expect(defaultSort("to-decide")).toBe("priority");
    expect(defaultSort("needs-attention")).toBe("priority");
    expect(defaultSort("done")).toBe("newest");
    expect(parseSort(null, "done")).toBe("newest");
    expect(parseSort("priority", "done")).toBe("priority");
    expect(parseSort("bogus", "to-decide")).toBe("priority");
  });
});

describe("To decide", () => {
  const list = [
    enquiry({ gmail_id: "low", priority: "low", received_at: local(21, 9) }),
    enquiry({ gmail_id: "high-old", priority: "high", received_at: local(19, 9) }),
    enquiry({ gmail_id: "high-new", priority: "high", received_at: local(21, 8) }),
    enquiry({ gmail_id: "medium", priority: "medium", received_at: local(20, 9) }),
    enquiry({ gmail_id: "none", priority: null, received_at: local(21, 10) }),
    attention("check_salesforce", { gmail_id: "elsewhere" }),
  ];

  it("groups by High, Medium and Low priority, newest first within a group", () => {
    const groups = groupsFor(list, "to-decide", { ...options, sort: "priority" });
    expect(groups.map((group) => [group.label, group.enquiries.map((item) => item.gmail_id)])).toEqual([
      ["High priority", ["high-new", "high-old"]],
      ["Medium priority", ["medium"]],
      ["Low priority", ["low"]],
      ["No priority set", ["none"]],
    ]);
  });

  it("lists newest first without groups when asked", () => {
    const [group] = groupsFor(list, "to-decide", { ...options, sort: "newest" });
    expect(group?.label).toBeNull();
    expect(group?.enquiries.map((item) => item.gmail_id)).toEqual(["none", "low", "high-new", "medium", "high-old"]);
  });

  it("filters by priority and search within the tab", () => {
    const high = groupsFor(list, "to-decide", { ...options, sort: "priority", priority: "high" });
    expect(high.flatMap((group) => group.enquiries.map((item) => item.gmail_id))).toEqual(["high-new", "high-old"]);
    expect(groupsFor(list, "to-decide", { ...options, sort: "priority", query: "nobody" })).toEqual([]);
  });

  it("words the decision truthfully", () => {
    expect(rowLine(enquiry({ actions: [action(), task()] }))).toBe("Approve a new lead and a follow-up task");
    expect(rowLine(enquiry())).toBe("Approve adding Emma as a new lead");
    expect(
      rowLine(enquiry({ duplicate_status: "exact_match", next_row_id: 2, actions: [task()] })),
    ).toBe("Approve a follow-up task on their existing record");
    expect(rowLine(enquiry({ next_step: "add_to_salesforce", actions: [action({ status: "approved" })] }))).toBe(
      "Approved. Ready to add Emma as a new lead",
    );
  });
});

describe("Needs attention", () => {
  it("puts the most urgent problem first, then priority, then newest", () => {
    const list = [
      attention("processing_retrying", { gmail_id: "retrying", priority: "high" }),
      attention("clarify_with_customer", { gmail_id: "clarify-low", priority: "low", received_at: local(21, 9) }),
      attention("clarify_with_customer", { gmail_id: "clarify-high", priority: "high", received_at: local(18, 9) }),
      attention("check_salesforce", { gmail_id: "unsure", priority: "low", next_row_id: 1, actions: [action({ status: "outcome_unknown" })] }),
      attention("not_added", { gmail_id: "refused", priority: "medium", next_row_id: 1, actions: [action({ status: "failed" })] }),
    ];
    const [group] = groupsFor(list, "needs-attention", { ...options, sort: "priority" });
    expect(group?.label).toBe("Most urgent first");
    expect(group?.enquiries.map((item) => item.gmail_id)).toEqual([
      "unsure",
      "refused",
      "clarify-high",
      "clarify-low",
      "retrying",
    ]);
    expect(urgencyOf(attention("something_new"))).toBeGreaterThan(urgencyOf(attention("processing_retrying")));
  });

  it.each([
    ["check_salesforce", { next_row_id: 1, actions: [action({ status: "outcome_unknown" })] }, "We're not sure the new lead was saved. Check Salesforce before anything else."],
    ["check_salesforce", { next_row_id: 2, actions: [task({ status: "failed", error_code: "DUPLICATE_VALUE" })] }, "Salesforce says the follow-up task may already exist. Check Salesforce before anything else."],
    ["review_in_salesforce", { next_row_id: 1, actions: [action({ status: "needs_review" })] }, "Something changed in Salesforce, so the new lead was not added. Please look at it there."],
    ["not_added", { next_row_id: 1, actions: [action({ status: "failed" })] }, "Salesforce didn't accept the new lead. Nothing was added."],
    ["retry_possible", { next_row_id: 1, actions: [action({ status: "not_sent" })] }, "The new lead wasn't added yet. You can try again."],
    ["adding_in_progress", { next_row_id: 1, actions: [action({ status: "executing" })] }, "Adding the new lead to Salesforce now."],
    ["check_possible_match", {}, "This may already be a customer. No new lead was prepared; please check."],
    ["clarify_with_customer", { missing: ["company", "contact"] }, "Some details are missing: their company name and how to reach them. Ask the customer."],
    ["read_manually", {}, "LeadOps couldn't read this enquiry. Please read it yourself."],
    ["processing_failed", {}, "LeadOps couldn't process this enquiry after several tries. Please read it yourself."],
    ["manual_review", {}, "This one needs your judgement. LeadOps didn't prepare any change."],
    ["crm_check_incomplete", {}, "The check for existing customers didn't finish, so nothing was prepared."],
    [
      "manual_review",
      { actions: [action({ kind: "mail.create_reply_draft", status: "proposed" })] },
      "This one needs your judgement. No Salesforce change was prepared; a reply is ready for you to review.",
    ],
    [
      "manual_review",
      { actions: [action({ kind: "mail.create_reply_draft", status: "succeeded" })] },
      "This one needs your judgement. No Salesforce change was prepared; the reply is saved in your Gmail drafts.",
    ],
    [
      "crm_check_incomplete",
      { actions: [action({ kind: "mail.create_reply_draft", status: "proposed" })] },
      "The check for existing customers didn't finish. No Salesforce change was prepared; a reply is ready for you to review.",
    ],
    ["processing_retrying", {}, "LeadOps couldn't process this yet. It will try again at the next sync."],
  ])("explains %s in plain words", (step, overrides, expected) => {
    expect(rowLine(attention(step, overrides as Partial<Enquiry>))).toBe(expected);
  });
});

describe("Done", () => {
  it("groups by Today and Earlier in local time, newest first", () => {
    const list = [
      done("added", { gmail_id: "this-morning", actions: [action({ status: "succeeded", updated_at: local(21, 8) })] }),
      done("declined", { gmail_id: "just-now", actions: [action({ status: "rejected", updated_at: local(21, 11) })] }),
      done("not_a_lead", { gmail_id: "yesterday", actions: [], processed_at: local(20, 23) }),
      done("added", { gmail_id: "last-week", actions: [action({ status: "succeeded", updated_at: local(14, 9) })] }),
    ];
    const groups = groupsFor(list, "done", { ...options, sort: "newest" });
    expect(groups.map((group) => [group.label, group.enquiries.map((item) => item.gmail_id)])).toEqual([
      ["Today", ["just-now", "this-morning"]],
      ["Earlier", ["yesterday", "last-week"]],
    ]);
  });

  it("can be grouped by priority instead", () => {
    const list = [done("added", { gmail_id: "a", priority: "low" }), done("added", { gmail_id: "b", priority: "high" })];
    expect(groupsFor(list, "done", { ...options, sort: "priority" }).map((group) => group.label)).toEqual([
      "High priority",
      "Low priority",
    ]);
  });

  it("never presents declined work as added", () => {
    const lead = action({ status: "succeeded" });
    expect(rowLine(done("added", { actions: [lead] }))).toBe("Added as a new lead");
    expect(rowLine(done("added", { actions: [lead, task({ status: "succeeded" })] }))).toBe(
      "Added as a new lead · Follow-up task added",
    );
    expect(rowLine(done("partly_added", { actions: [lead, task({ status: "rejected" })] }))).toBe(
      "Added as a new lead · follow-up task declined",
    );
    expect(rowLine(done("declined", { actions: [action({ status: "rejected" })] }))).toBe("Declined. Nothing was added.");
    expect(rowLine(done("not_a_lead", { actions: [] }))).toBe("Not a sales enquiry. Nothing to do.");
    expect(rowLine(done("existing_customer", { actions: [] }))).toBe("Already a customer. Nothing to add.");
  });
});

describe("customer line, search and times", () => {
  it("shows the company, else the address, and an exact CRM match", () => {
    expect(customerDetail(enquiry())).toBe("Larsen AS");
    expect(customerDetail(enquiry({ company: null }))).toBe("emma@example.com");
    expect(customerDetail(enquiry({ duplicate_status: "exact_match" }))).toBe("Larsen AS · existing customer");
    expect(customerDetail(enquiry({ contact_name: null, company: "Larsen AS" }))).toBe("emma@example.com");
  });

  it("searches name, company, address and subject, ignoring case", () => {
    expect(matchesSearch(enquiry(), "LARSEN")).toBe(true);
    expect(matchesSearch(enquiry({ company: "Nordlys Arkitekter" }), "arkitekt")).toBe(true);
    expect(matchesSearch(enquiry(), "example.com")).toBe(true);
    expect(matchesSearch(enquiry(), "lunch")).toBe(true);
    expect(matchesSearch(enquiry(), "  ")).toBe(true);
    expect(matchesSearch(enquiry(), "bergen")).toBe(false);
  });

  it("labels times in the local time zone", () => {
    expect(timeLabel(local(21, 8), NOW)).toBe("Today 08:00");
    expect(timeLabel(local(20, 23), NOW)).toBe("Yesterday");
    expect(timeLabel(local(14, 9), NOW)).toBe("14 Nov");
    expect(timeLabel(new Date(2025, 4, 3).toISOString(), NOW)).toBe("3 May 2025");
    expect(timeLabel(null, NOW)).toBe("");
  });

  it("never invents calls, genders or customer types", () => {
    const lines = [
      rowLine(enquiry({ actions: [action(), task()] })),
      rowLine(enquiry({ duplicate_status: "exact_match", next_row_id: 2, actions: [task()] })),
    ].join(" ");
    expect(lines).not.toMatch(/\bcall\b|\bhis\b|\bher\b|private customer/i);
  });
});
