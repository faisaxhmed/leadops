import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Enquiry, Reply } from "../api/client";
import type { ActionDetail } from "../review/model";
import { action, enquiry, syncRun } from "../test/factories";
import { detail, replyOut, taskDetail } from "../test/reviewFactories";
import { ReviewScreen } from "./Review";

const MARIA = { displayName: "Maria Holm", reviewerId: "maria.holm" };
const NOW = () => new Date(2026, 10, 21, 20, 0);

const SIGRID = enquiry({
  gmail_id: "m1",
  sender: "sigrid.testdal@nordlys-testkontor.example",
  contact_name: "Sigrid Testdal",
  company: "Nordlys Testkontor AS",
  subject: "Office cleaning quote request - Nordlys Testkontor AS",
  summary: "Requests a quote for weekly office cleaning of their 400 m² office.",
  received_at: new Date(2026, 10, 21, 18, 34).toISOString(),
  priority: "medium",
  actions: [action({ row_id: 1 }), action({ row_id: 2, kind: "crm.create_followup_task", depends_on: 1 })],
  next_row_id: 1,
});

type PostAnswer = { status: number; body: unknown } | "network";

interface Api {
  enquiry?: Enquiry;
  details?: Record<number, ActionDetail | { status: number; code: string }>;
  failEnquiry?: number | "network";
  /** The enquiry's recorded status changes, newest first. */
  history?: unknown[];
  /** Answers a state-changing request (and may change what later reads return). */
  onPost?: (path: string, body: unknown) => PostAnswer | Promise<PostAnswer>;
  /** The customer reply; none when absent. */
  reply?: Reply | null;
}

/** The state-changing requests sent, with their bodies. */
function posts(calls: string[]): [string, unknown][] {
  return calls
    .filter((call) => call.startsWith("POST "))
    .map((call) => {
      const [request, body] = call.split(" | ");
      return [request!, JSON.parse(body!)];
    });
}

function fakeApi(api: Api) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string, init?: RequestInit) => {
      const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
      if (init?.method === "POST") {
        calls.push(`POST ${path} | ${String(init.body)}`);
        const answer = (await api.onPost?.(path, JSON.parse(String(init.body)))) ?? { status: 200, body: {} };
        if (answer === "network") throw new TypeError("connection lost");
        return json(answer.status, answer.body);
      }
      calls.push(`GET ${path}`);
      if (path.startsWith("/api/sync/runs")) return json(200, [syncRun()]);
      if (/^\/api\/enquiries\/[^/]+\/activity$/.test(path)) return json(200, api.history ?? []);
      if (/^\/api\/enquiries\/[^/]+\/reply$/.test(path)) return json(200, { reply: api.reply ?? null });
      if (path.startsWith("/api/enquiries/")) {
        if (api.failEnquiry === "network") throw new TypeError("offline");
        if (api.failEnquiry) return json(api.failEnquiry, { error: { code: api.failEnquiry === 404 ? "not_found" : "internal_error" } });
        return json(200, api.enquiry);
      }
      const match = /^\/api\/actions\/(\d+)$/.exec(path);
      if (match) {
        const found = api.details?.[Number(match[1])];
        if (!found) return json(404, { error: { code: "not_found" } });
        if ("code" in found) return json(found.status, { error: { code: found.code } });
        return json(200, found);
      }
      return json(404, { error: { code: "not_found" } });
    }),
  );
  return calls;
}

function Where() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function renderReview(gmailId = "m1") {
  return render(
    <MemoryRouter initialEntries={[`/enquiries/${gmailId}`]}>
      <Routes>
        <Route path="/enquiries/:gmailId" element={<ReviewScreen reviewer={MARIA} now={NOW} />} />
        <Route path="/enquiries" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

function exactChanges() {
  return screen.getByText("View exactly what LeadOps will change");
}

function exactGroup(title: string) {
  return document.querySelector(`.exact__group[aria-label="${title}"]`) as HTMLElement;
}

describe("Review & actions (read-only)", () => {
  it("puts who wrote, what they need and the recommendation first", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();

    expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(
      "Office cleaning quote request - Nordlys Testkontor AS",
    );
    expect(document.querySelector(".review-hero")).not.toHaveTextContent("Requests a quote for weekly office cleaning");
    expect(screen.getByText("Medium priority", { selector: ".priority-tag" })).toBeVisible();
    expect(screen.getByRole("heading", { level: 2, name: "LeadOps is ready to" })).toBeVisible();
    expect(screen.queryByText("Add Sigrid to Salesforce and create a follow-up task.")).toBeNull();
    expect(screen.getByRole("heading", { level: 3, name: "Add Sigrid to Salesforce" })).toBeVisible();
    expect(screen.getByText("Sigrid Testdal · Nordlys Testkontor AS")).toBeVisible();
    expect(screen.getByRole("heading", { level: 3, name: "Create a follow-up task" })).toBeVisible();
    expect(screen.getByText("For Sigrid's new lead record")).toBeVisible();
    expect(screen.getByText("Ready for your approval")).toBeVisible();
    expect(screen.getByText("LeadOps will add Sigrid to Salesforce and create the follow-up task.")).toBeVisible();
    expect(screen.getByText("Nothing has been changed yet.")).toBeVisible();
    expect(screen.queryByText(/recommends/i)).toBeNull();
    expect(screen.queryByText("Waiting for your approval")).toBeNull();
  });

  it("sums up the checks in one line each and folds the explanations away", async () => {
    fakeApi({
      enquiry: { ...SIGRID, priority_reason: "relevant_enquiry", urgency_reason: "no_urgency_found" },
      details: { 1: detail(), 2: taskDetail() },
    });
    renderReview();
    const checks = (await screen.findByRole("heading", { name: "Quick checks" })).closest("section")!;

    expect(within(checks).getByText("New customer")).toBeVisible();
    expect(within(checks).getByText("No matching record found in Salesforce")).toBeVisible();
    expect(within(checks).getByText("Good fit")).toBeVisible();
    expect(within(checks).getByText("Matches the services you offer: office cleaning")).toBeVisible();
    expect(within(checks).getByText("Medium priority")).toBeVisible();
    expect(within(checks).getByText("No urgent deadline identified")).toBeVisible();

    const explanation = "Medium because it asks for a service you offer, with no urgent deadline.";
    expect(screen.getByText(explanation)).not.toBeVisible();
    expect(screen.getByText("nordlys-testkontor.example")).not.toBeVisible();
    expect(screen.getByText("Asking to buy a service")).not.toBeVisible();

    await userEvent.click(screen.getByText("Why this assessment and priority"));
    expect(screen.getByText(explanation)).toBeVisible();
    expect(screen.getByText(/not by the AI/)).toBeVisible();
    await userEvent.click(screen.getByText("How Salesforce was searched"));
    expect(screen.getByText("Email domain")).toBeVisible();
    expect(screen.getByText("nordlys-testkontor.example")).toBeVisible();
    await userEvent.click(screen.getByText("What the AI read from the email"));
    expect(screen.getByText("Asking to buy a service")).toBeVisible();
  });

  it("lets every proposed change be inspected in plain words, with technical keys kept separately", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();

    await screen.findByRole("heading", { name: "Add Sigrid to Salesforce" });
    expect(screen.getAllByText(/View exactly/)).toHaveLength(1);
    for (const element of screen.getAllByText("Open - Not Contacted")) expect(element).not.toBeVisible();
    await userEvent.click(exactChanges());

    const lead = exactGroup("Add a new lead");
    expect(within(lead).getByText("New lead")).toBeVisible();
    expect(within(lead).getByText("Sigrid Testdal")).toBeVisible();
    for (const value of ["Nordlys Testkontor AS", "sigrid.testdal@nordlys-testkontor.example", "Email", "Open - Not Contacted"]) {
      expect(within(lead).getAllByText(value, { selector: "dd" })[0]).toBeVisible();
    }
    const task = exactGroup("Add a follow-up task");
    expect(within(task).getByText("Follow-up task")).toBeVisible();
    for (const value of ["Follow up on enquiry: Office cleaning", "Sigrid Testdal · new lead", "Normal", "Not Started"]) {
      expect(within(task).getByText(value, { selector: "dd" })).toBeVisible();
    }

    const changes = document.querySelector(".exact") as HTMLElement;
    for (const name of ["FirstName", "LeadSource", "LeadOps_Key__c", "LeadOps_Action_Key__c"]) {
      expect(within(changes).queryByText(new RegExp(name))).toBeNull();
    }
    expect(within(changes).queryByText("gmail:m1")).toBeNull();

    await userEvent.click(screen.getByText("Technical details"));
    const technical = screen.getByText("Technical details").closest("details") as HTMLElement;
    for (const field of [...detail().fields, ...taskDetail().fields]) {
      expect(within(technical).getAllByText(field.value)[0]).toBeVisible();
      expect(within(technical).getAllByText(new RegExp(`\\(${field.name}\\)`))[0]).toBeVisible();
    }
  });

  it("shows the enquiry's history in plain words only when the section is opened", async () => {
    const calls = fakeApi({
      enquiry: SIGRID,
      details: { 1: detail(), 2: taskDetail() },
      history: [
        { event_id: 3, row_id: 1, kind: "crm.create_lead", enquiry_id: "m1", from_status: "approved", to_status: "succeeded", actor: "executor", attempt: 1, error_code: null, at: "2026-11-21T19:01:00Z" },
        { event_id: 2, row_id: 1, kind: "crm.create_lead", enquiry_id: "m1", from_status: "proposed", to_status: "approved", actor: "human:maria.holm", attempt: 0, error_code: null, at: "2026-11-21T19:00:00Z" },
        { event_id: 1, row_id: 1, kind: "crm.create_lead", enquiry_id: "m1", from_status: null, to_status: "proposed", actor: "proposer", attempt: 0, error_code: null, at: "2026-11-21T18:35:00Z" },
      ],
    });
    renderReview();
    await screen.findByRole("heading", { level: 1 });
    expect(calls.some((call) => call.endsWith("/activity"))).toBe(false);

    await userEvent.click(screen.getByText("History"));

    const section = screen.getByText("History").closest("details") as HTMLElement;
    const lines = (await within(section).findAllByRole("listitem")).map((item) => item.textContent);
    expect(lines).toHaveLength(3);
    expect(lines[0]).toMatch(/^The new lead was added to Salesforce/);
    expect(lines[1]).toMatch(/^maria\.holm approved the new lead/);
    expect(lines[2]).toMatch(/^LeadOps proposed the new lead/);
    expect(calls).toContain("GET /api/enquiries/m1/activity");
    expect(calls.filter((call) => call.startsWith("POST"))).toEqual([]);
  });

  it("shows the AI summary with what the AI read, not in the header", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();

    const summary = await screen.findByText("Requests a quote for weekly office cleaning of their 400 m² office.");
    expect(summary).not.toBeVisible();
    await userEvent.click(screen.getByText("What the AI read from the email"));
    expect(summary).toBeVisible();
    expect(summary.closest(".fact")).toHaveTextContent(/^Summary/);
  });

  it("keeps risks visible: an automatic name split is shown before approving", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();

    const strip = (await screen.findByRole("heading", { name: "Check before approving" })).closest("section")!;
    expect(
      within(strip).getByText("New lead: The first and last name were split automatically. Check they're right."),
    ).toBeVisible();
  });

  it("shows no risk section when there is nothing to check", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail({ review_flags: [] }), 2: taskDetail() } });
    renderReview();

    await screen.findByRole("heading", { name: "Add Sigrid to Salesforce" });
    expect(screen.queryByRole("heading", { name: "Check before approving" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Worth knowing" })).toBeNull();
  });

  it("approves and runs the whole plan with one request carrying every action's exact hash", async () => {
    const api: Api = {
      enquiry: SIGRID,
      details: { 1: detail(), 2: taskDetail() },
      onPost: () => {
        api.enquiry = { ...SIGRID, stage: "done", next_step: null, next_row_id: null, resolution: "added" };
        api.details = {
          1: detail({ status: "succeeded", attempts: 1, external_id: "00QjV00000NEW1UAA" }),
          2: taskDetail({ status: "succeeded", attempts: 1, dependency: { ...taskDetail().dependency!, status: "succeeded" } }),
        };
        return { status: 200, body: { run_id: 1, outcome: "completed", reports: [], not_attempted: [] } };
      },
    };
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" }));

    expect(posts(calls)).toEqual([
      [
        "POST /api/enquiries/m1/plan/run",
        {
          reviewer_id: "maria.holm",
          actions: [
            { row_id: 1, payload_hash: detail().payload_hash },
            { row_id: 2, payload_hash: taskDetail().payload_hash },
          ],
        },
      ],
    ]);
    const done = (await screen.findByRole("heading", { name: "What LeadOps did" })).closest("section")!;
    expect(within(done).getByText("Lead added to Salesforce")).toBeVisible();
    expect(within(done).getByText("Sigrid Testdal · Nordlys Testkontor AS")).toBeVisible();
    expect(within(done).getByText("Follow-up task created")).toBeVisible();
    expect(within(done).queryByText(/Gmail/)).toBeNull();
    expect(document.querySelector(".approval-area")).toBeNull();
  });

  it("shows that LeadOps is handling it and reads the progress while the plan runs", async () => {
    let finish: (answer: PostAnswer) => void = () => undefined;
    const api: Api = {
      enquiry: SIGRID,
      details: { 1: detail(), 2: taskDetail() },
      onPost: () =>
        new Promise<PostAnswer>((resolve) => {
          finish = resolve;
        }),
    };
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" }));
    expect(await screen.findByText("LeadOps is handling it")).toBeVisible();
    expect(screen.getByRole("button", { name: "LeadOps is working…" })).toBeDisabled();
    const reads = calls.filter((call) => call.startsWith("GET /api/enquiries/m1")).length;
    api.details = { 1: detail({ status: "executing", attempts: 1 }), 2: taskDetail() };
    await waitFor(() =>
      expect(calls.filter((call) => call.startsWith("GET /api/enquiries/m1")).length).toBeGreaterThan(reads),
    { timeout: 2500 });
    expect(await screen.findByText("Being added to Salesforce now")).toBeVisible();

    finish({ status: 200, body: { run_id: 1, outcome: "completed", reports: [], not_attempted: [] } });
    await waitFor(() => expect(screen.queryByText("LeadOps is handling it")).toBeNull());
    expect(posts(calls)).toHaveLength(1);
  });

  it("shows an action being added as progress, not as a problem", async () => {
    fakeApi({
      enquiry: { ...SIGRID, stage: "needs_attention", next_step: "adding_in_progress", next_row_id: 1 },
      details: { 1: detail({ status: "executing", attempts: 1 }), 2: taskDetail() },
    });
    renderReview();

    expect(await screen.findByText("In progress")).toBeVisible();
    expect(screen.queryByText("Needs review")).toBeNull();
  });

  it("lets LeadOps proceed with a single action that was approved elsewhere", async () => {
    const grant = { authorizer_id: "maria.holm", interface: "dashboard", created_at: "2026-11-21T19:00:00Z", expires_at: "2026-11-22T19:00:00Z" };
    const calls = fakeApi({
      enquiry: { ...SIGRID, next_step: "add_to_salesforce" },
      details: { 1: detail({ status: "approved", grant }), 2: taskDetail() },
    });
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Let LeadOps proceed" }));

    expect(posts(calls)).toEqual([
      ["POST /api/actions/1/execute", { payload_hash: detail().payload_hash, reviewer_id: "maria.holm" }],
    ]);
  });

  it("explains why a step can be tried again after Salesforce was checked", async () => {
    const grant = { authorizer_id: "faisa", interface: "dashboard", created_at: "2026-11-21T19:00:00Z", expires_at: "2026-11-22T19:00:00Z" };
    const calls = fakeApi({
      enquiry: { ...SIGRID, next_step: "try_again", next_row_id: 2 },
      details: {
        1: detail({ status: "succeeded", attempts: 1 }),
        2: taskDetail({ status: "retry_allowed", attempts: 1, grant, dependency: { ...taskDetail().dependency!, status: "succeeded" } }),
      },
    });
    renderReview();

    expect(await screen.findByText("Step 2 can be tried again")).toBeVisible();
    expect(screen.getByText(/Salesforce has no record of it, so nothing was added/)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Let LeadOps proceed" }));
    expect(posts(calls)).toEqual([
      ["POST /api/actions/2/execute", { payload_hash: taskDetail().payload_hash, reviewer_id: "maria.holm" }],
    ]);
  });

  it("offers one plan button and no per-step approvals", async () => {
    const calls = fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();

    expect(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: /Approve step/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Let LeadOps proceed" })).toBeNull();
    expect(posts(calls)).toEqual([]);
  });

  it("explains that another run is already handling the enquiry", async () => {
    fakeApi({
      enquiry: SIGRID,
      details: { 1: detail(), 2: taskDetail() },
      onPost: () => ({ status: 409, body: { error: { code: "plan_running" } } }),
    });
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("LeadOps is already handling this enquiry.");
  });

  it("asks before declining, inline, and declines only on confirmation", async () => {
    const api: Api = {
      enquiry: SIGRID,
      details: { 1: detail(), 2: taskDetail() },
      onPost: () => {
        api.enquiry = { ...SIGRID, next_row_id: 2 };
        api.details = {
          1: detail({ status: "rejected" }),
          2: taskDetail({ dependency: { ...taskDetail().dependency!, status: "rejected" } }),
        };
        return { status: 200, body: { row_id: 1, status: "rejected" } };
      },
    };
    const calls = fakeApi(api);
    renderReview();

    const lead = (await screen.findByRole("heading", { name: "Add Sigrid to Salesforce" })).closest("article")!;
    await userEvent.click(within(lead).getByRole("button", { name: "Decline" }));
    expect(within(lead).getByText("Decline this change?")).toBeVisible();
    expect(within(lead).getByText("The follow-up task for this lead can't go ahead without it.")).toBeVisible();
    await userEvent.click(within(lead).getByRole("button", { name: "Cancel" }));
    expect(posts(calls)).toEqual([]);
    expect(screen.queryByText("Decline this change?")).toBeNull();

    await userEvent.click(within(lead).getByRole("button", { name: "Decline" }));
    await userEvent.click(within(lead).getByRole("button", { name: "Yes, decline" }));
    expect(posts(calls)).toEqual([
      ["POST /api/actions/1/reject", { payload_hash: detail().payload_hash, reviewer_id: "maria.holm" }],
    ]);

    expect(await screen.findByText("Step 2 can't go ahead")).toBeVisible();
    expect(screen.getByText("Declined. Nothing was added.")).toBeVisible();
    expect(screen.getByText("Can't be created, because the new lead was declined.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Approve step 2" })).toBeNull();
    expect(screen.getByRole("button", { name: "Decline step 2" })).toBeEnabled();
  });

  it("checks Salesforce after an uncertain outcome instead of claiming nothing was added", async () => {
    const calls = fakeApi({
      enquiry: { ...SIGRID, stage: "needs_attention", next_step: "check_salesforce" },
      details: { 1: detail({ status: "outcome_unknown", attempts: 1 }), 2: taskDetail() },
    });
    renderReview();

    expect(await screen.findByText("Step 1 needs checking")).toBeVisible();
    expect(screen.getByText(/couldn't confirm whether it was saved/)).toBeVisible();
    expect(document.querySelector(".approval-area")).not.toHaveTextContent(/nothing was added/i);
    await userEvent.click(screen.getByRole("button", { name: "Check Salesforce" }));
    expect(posts(calls)).toEqual([["POST /api/actions/1/reconcile", { payload_hash: detail().payload_hash }]]);
  });

  it("shows a partial outcome: the lead was added, the follow-up task was not", async () => {
    const calls = fakeApi({
      enquiry: { ...SIGRID, stage: "needs_attention", next_step: "retry_possible", next_row_id: 2 },
      details: {
        1: detail({ status: "succeeded", attempts: 1 }),
        2: taskDetail({ status: "not_sent", attempts: 1, dependency: { ...taskDetail().dependency!, status: "succeeded" } }),
      },
    });
    renderReview();

    expect(await screen.findByText("Sigrid was added to Salesforce, but the follow-up task was not.")).toBeVisible();
    expect(screen.getByText("Step 2 wasn't added")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(posts(calls)).toEqual([
      ["POST /api/actions/2/retry", { payload_hash: taskDetail().payload_hash, reviewer_id: "maria.holm" }],
    ]);
  });

  it("never claims nothing happened when the answer to an attempt is lost", async () => {
    const grant = { authorizer_id: "maria.holm", interface: "dashboard", created_at: "2026-11-21T19:00:00Z", expires_at: "2026-11-22T19:00:00Z" };
    const api: Api = {
      enquiry: { ...SIGRID, next_step: "add_to_salesforce" },
      details: { 1: detail({ status: "approved", grant }), 2: taskDetail() },
      onPost: () => {
        api.enquiry = { ...SIGRID, stage: "needs_attention", next_step: "check_salesforce" };
        api.details = { 1: detail({ status: "outcome_unknown", grant, attempts: 1 }), 2: taskDetail() };
        return "network";
      },
    };
    fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Let LeadOps proceed" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("LeadOps couldn't confirm what happened. The latest saved state is shown.");
    expect(await screen.findByText("Step 1 needs checking")).toBeVisible();
    expect(screen.getByRole("button", { name: "Check Salesforce" })).toBeEnabled();
  });

  it("explains a refusal and reloads instead of acting on a stale page", async () => {
    const calls = fakeApi({
      enquiry: SIGRID,
      details: { 1: detail(), 2: taskDetail() },
      onPost: () => ({ status: 409, body: { error: { code: "hash_mismatch" } } }),
    });
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("This step changed since you opened it.");
    expect(calls.filter((call) => call.startsWith("GET /api/enquiries/m1")).length).toBeGreaterThanOrEqual(2);
  });

  it("says nothing was sent only when Salesforce could not be reached at all", async () => {
    const grant = { authorizer_id: "maria.holm", interface: "dashboard", created_at: "2026-11-21T19:00:00Z", expires_at: "2026-11-22T19:00:00Z" };
    fakeApi({
      enquiry: { ...SIGRID, next_step: "add_to_salesforce" },
      details: { 1: detail({ status: "approved", grant }), 2: taskDetail() },
      onPost: () => ({ status: 503, body: { error: { code: "crm_unavailable" } } }),
    });
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Let LeadOps proceed" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("couldn't connect to Salesforce, so nothing was sent");
  });

  it("offers no move when Salesforce needs a person's look", async () => {
    fakeApi({
      enquiry: { ...SIGRID, stage: "needs_attention", next_step: "review_in_salesforce" },
      details: { 1: detail({ status: "needs_review", attempts: 1 }), 2: taskDetail() },
    });
    renderReview();

    expect(await screen.findByText("Step 1 couldn't be completed")).toBeVisible();
    expect(screen.getByText(/doesn't match what LeadOps expected/)).toBeVisible();
    expect(document.querySelectorAll(".approval-area button")).toHaveLength(0);
  });

  it("withdraws an approval with one request", async () => {
    const grant = { authorizer_id: "maria.holm", interface: "dashboard", created_at: "2026-11-21T19:00:00Z", expires_at: "2026-11-22T19:00:00Z" };
    const calls = fakeApi({
      enquiry: { ...SIGRID, next_step: "add_to_salesforce" },
      details: { 1: detail({ status: "approved", grant }), 2: taskDetail() },
    });
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Withdraw approval" }));
    expect(posts(calls)).toEqual([
      ["POST /api/actions/1/revoke", { payload_hash: detail().payload_hash, reviewer_id: "maria.holm" }],
    ]);
  });

  it("shows approvals, outcomes and an existing-customer task truthfully", async () => {
    const jonas = enquiry({
      gmail_id: "j1",
      contact_name: "Jonas Berg",
      duplicate_status: "exact_match",
      duplicate_reason: "unique_email_match",
      stage: "done",
      next_step: null,
      next_row_id: null,
      resolution: "added",
      actions: [action({ row_id: 5, kind: "crm.create_followup_task", status: "succeeded" })],
    });
    const task = taskDetail({
      row_id: 5,
      status: "succeeded",
      external_id: "00TjV000001ABCDEFG",
      who: { record_id: "003jV000009XYZ", lead_key: null, lead_action_row: null },
      dependency: null,
      candidate_ids: ["003jV000009XYZ"],
      duplicate_status: "exact_match",
      grant: { authorizer_id: "faisa", interface: "dashboard", created_at: "2026-11-21T18:38:57Z", expires_at: "2026-11-22T18:38:57Z" },
    });
    fakeApi({ enquiry: jonas, details: { 5: task } });
    renderReview("j1");

    const done = (await screen.findByRole("heading", { name: "What LeadOps did" })).closest("section")!;
    expect(screen.getByText("Completed")).toBeVisible();
    expect(screen.getByRole("heading", { level: 2, name: "Follow-up task added" })).toBeVisible();
    expect(within(done).getByText("Follow-up task created")).toBeVisible();
    expect(within(done).getByText("“Follow up on enquiry: Office cleaning”")).toBeVisible();
    expect(within(done).queryByText("Lead added to Salesforce")).toBeNull();
    expect(document.querySelector(".steps")).toBeNull();
    expect(screen.queryByText(/valid until/)).toBeNull();
    await userEvent.click(exactChanges());
    expect(screen.queryByText(/Creates one new/)).toBeNull();
    expect(screen.queryByText("Ready for your approval")).toBeNull();
    expect(document.querySelector(".approval-area")).toBeNull();
    expect(screen.getByText("Existing customer")).toBeVisible();
    expect(screen.getByText("Already found in Salesforce")).toBeVisible();
    expect(screen.getByText("00TjV000001ABCDEFG")).not.toBeVisible();
    await userEvent.click(screen.getByText("How Salesforce was searched"));
    expect(screen.getByText("Exactly one person in Salesforce has this email address.")).toBeVisible();
  });

  it("shows an approval's expiry while the change still waits to be added", async () => {
    const approved = detail({
      status: "approved",
      grant: { authorizer_id: "faisa", interface: "dashboard", created_at: "2026-11-21T18:38:57Z", expires_at: "2026-11-22T18:38:57Z" },
    });
    fakeApi({ enquiry: { ...SIGRID, next_step: "add_to_salesforce" }, details: { 1: approved, 2: taskDetail() } });
    renderReview();

    const footer = (await screen.findByText("Step 1 approved")).closest(".approval-area") as HTMLElement;
    expect(within(footer).getByText(/Approved by faisa, valid until/)).toBeVisible();
    expect(screen.getAllByText(/Approved by faisa/)).toHaveLength(1);
  });

  it("does not claim nothing was added once one step has been added", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail({ status: "succeeded" }), 2: taskDetail() } });
    renderReview();

    const done = (await screen.findByRole("heading", { name: "Done so far" })).closest("section")!;
    expect(within(done).getByText("Lead added to Salesforce")).toBeVisible();
    expect(within(done).queryByText("Follow-up task created")).toBeNull();
    expect(screen.getByRole("heading", { level: 3, name: "Create a follow-up task" })).toBeVisible();
    expect(screen.queryByRole("heading", { level: 3, name: "Add Sigrid to Salesforce" })).toBeNull();
    expect(screen.getByText("The other changes have not been made yet.")).toBeVisible();
    expect(screen.queryByText("Nothing has been changed yet.")).toBeNull();
    expect(screen.getByText("Ready for your approval")).toBeVisible();
  });

  it("does not invite approval while an earlier step needs checking in Salesforce", async () => {
    fakeApi({
      enquiry: { ...SIGRID, stage: "needs_attention", next_step: "check_salesforce" },
      details: { 1: detail({ status: "outcome_unknown", attempts: 1 }), 2: taskDetail() },
    });
    renderReview();

    await screen.findByRole("heading", { name: "Add Sigrid to Salesforce" });
    expect(screen.getByText("Needs review")).toBeVisible();
    expect(screen.getByText("We're not sure it was saved. Check Salesforce before anything else.")).toBeVisible();
    expect(screen.queryByText("Ready for your approval")).toBeNull();
    expect(screen.queryByRole("button", { name: /Approve step/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Check Salesforce" })).toBeEnabled();
  });

  it("explains an enquiry where nothing was prepared and keeps a possible match in view", async () => {
    fakeApi({
      enquiry: enquiry({
        gmail_id: "n1",
        actions: [],
        stage: "needs_attention",
        next_step: "check_possible_match",
        next_row_id: null,
        duplicate_status: "possible_match",
        duplicate_reason: "domain_or_company_match",
        lead_skip: "crm_match_found",
        task_skip: "lead_not_proposed",
      }),
    });
    renderReview("n1");

    const strip = (await screen.findByRole("heading", { name: "Worth knowing" })).closest("section")!;
    expect(
      within(strip).getByText(
        "Possibly an existing customer. A company with the same email domain or name exists in Salesforce.",
      ),
    ).toBeVisible();
    expect(screen.getByText("Needs review")).toBeVisible();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "This may already be a customer. No new lead was prepared; please check.",
      }),
    ).toBeVisible();
    expect(screen.getByText("LeadOps didn't prepare any Salesforce change for this enquiry.")).toBeVisible();
    expect(screen.getByText("No new lead, because they may already be in Salesforce.")).toBeVisible();
    const checks = screen.getByRole("heading", { name: "Quick checks" }).closest("section")!;
    expect(within(checks).getByText("Possible existing customer").closest(".check")).toHaveClass("check--risk");
  });

  it.each([
    ["lookup_failed", "search_failed", "The check failed. Salesforce could not be searched at the time."],
    [
      "incomplete_search",
      "search_truncated",
      "The check couldn't be completed. So many records matched that not all could be checked.",
    ],
    [
      "ambiguous",
      "email_match_company_conflict",
      "More than one possible customer. The email address matches a record that belongs to a different company.",
    ],
  ])("keeps a %s check in view", async (status, reason, text) => {
    fakeApi({
      enquiry: enquiry({
        gmail_id: "r1",
        actions: [],
        stage: "needs_attention",
        next_step: "crm_check_incomplete",
        duplicate_status: status,
        duplicate_reason: reason,
      }),
    });
    renderReview("r1");

    expect(await screen.findByText(text)).toBeVisible();
  });

  it("does not pretend the AI read an email it couldn't", async () => {
    fakeApi({
      enquiry: enquiry({
        gmail_id: "b1",
        extraction_status: "blocked",
        block_reason: "refusal",
        contact_name: null,
        classification: null,
        priority: null,
        actions: [],
        stage: "needs_attention",
        next_step: "read_manually",
        lead_skip: "extraction_blocked",
      }),
    });
    renderReview("b1");

    const strip = (await screen.findByRole("heading", { name: "Worth knowing" })).closest("section")!;
    expect(within(strip).getByText(/The AI declined to read this email/)).toBeVisible();
    expect(screen.getByText("Couldn't be read")).toBeVisible();
    expect(screen.queryByText("New customer")).toBeNull();
    expect(screen.queryByText("Why this assessment and priority")).not.toBeInTheDocument();
    expect(screen.queryByText("How Salesforce was searched")).not.toBeInTheDocument();
  });

  it("explains an enquiry LeadOps couldn't process", async () => {
    fakeApi({
      enquiry: enquiry({
        gmail_id: "f1",
        processing_status: "failed",
        attempts: 3,
        error_code: "TimeoutError",
        contact_name: null,
        company: null,
        subject: null,
        actions: [],
        stage: "needs_attention",
        next_step: "processing_failed",
      }),
    });
    renderReview("f1");

    expect(
      await screen.findByRole("heading", {
        level: 2,
        name: "LeadOps couldn't process this enquiry after several tries. Please read it yourself.",
      }),
    ).toBeVisible();
    expect(screen.getByText("Tried 3 times without success.")).toBeVisible();
    expect(screen.queryByRole("heading", { name: "Quick checks" })).toBeNull();
    expect(screen.getByText("TimeoutError")).not.toBeVisible();
  });

  it("shows a change that fails its safety check without its content, and the others normally", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: { status: 409, code: "integrity_failure" }, 2: taskDetail() } });
    renderReview();

    expect(await screen.findByText("This change can't be shown")).toBeInTheDocument();
    expect(screen.getByText(/failed LeadOps' safety check, so it can't be shown or approved/)).toBeInTheDocument();
    expect(screen.getByText("A proposed Salesforce change failed LeadOps' safety check and can't be shown or approved.")).toBeVisible();
    expect(screen.getByRole("heading", { name: "Create a follow-up task" })).toBeInTheDocument();
    expect(screen.queryByText("Testdal")).not.toBeInTheDocument();
    expect(screen.queryByText("Nothing has been changed yet.")).toBeNull();
  });

  it("says so when the enquiry doesn't exist", async () => {
    fakeApi({ failEnquiry: 404 });
    renderReview("missing1");

    expect(await screen.findByRole("heading", { name: "We couldn't find this enquiry." })).toBeInTheDocument();
  });

  it("offers to try again after a failed load", async () => {
    const api: Api = { failEnquiry: "network", enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } };
    fakeApi(api);
    renderReview();

    expect(screen.getByText("Loading this enquiry…")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("We couldn't load this enquiry.");
    api.failEnquiry = undefined;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Add Sigrid to Salesforce" })).toBeInTheDocument();
  });

  it("reads only: opening every section sends no request that changes anything", async () => {
    const calls = fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();
    await screen.findByRole("heading", { name: "Add Sigrid to Salesforce" });
    for (const summary of document.querySelectorAll("summary")) {
      await userEvent.click(summary);
    }

    expect(calls.every((call) => call.startsWith("GET "))).toBe(true);
    expect(calls).toContain("GET /api/actions/1");
    expect(calls).toContain("GET /api/actions/2");
  });

  it("goes back to the enquiry's own tab", async () => {
    fakeApi({
      enquiry: { ...SIGRID, stage: "done", next_step: null, resolution: "added" },
      details: { 1: detail(), 2: taskDetail() },
    });
    renderReview();
    await screen.findByRole("heading", { name: "Add Sigrid to Salesforce" });

    await userEvent.click(screen.getByRole("link", { name: "Back to Enquiries" }));

    expect(screen.getByTestId("location")).toHaveTextContent("/enquiries?category=done");
  });
});

describe("The plan with a customer reply", () => {
  const REPLY_ACTION = action({ row_id: 3, kind: "mail.create_reply_draft" });
  const WITH_REPLY = enquiry({ ...SIGRID, actions: [...SIGRID.actions, REPLY_ACTION] });
  const REPLY_TEXT =
    "Hi Sigrid,\n\nThank you for your enquiry about weekly office cleaning.\n\nKind regards,\nBrightwell Facility Services";
  const COMPLETED = { status: 200, body: { run_id: 1, outcome: "completed", reports: [], not_attempted: [] } };
  const LEAD_HASH = detail().payload_hash;
  const TASK_HASH = taskDetail().payload_hash;
  const succeededTask = () =>
    taskDetail({ status: "succeeded", attempts: 1, dependency: { ...taskDetail().dependency!, status: "succeeded" } });

  function replyItem() {
    return screen.getByRole("heading", { level: 3, name: "Reply to Sigrid" }).closest("article") as HTMLElement;
  }

  function footer() {
    return document.querySelector(".approval-area") as HTMLElement;
  }

  it("shows every proposal upfront, with the reply as a readable email before any approval", async () => {
    const calls = fakeApi({ enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() });
    renderReview();

    expect(await screen.findByRole("heading", { level: 2, name: "LeadOps is ready to" })).toBeVisible();
    expect(screen.getByRole("heading", { level: 3, name: "Add Sigrid to Salesforce" })).toBeVisible();
    expect(screen.getByRole("heading", { level: 3, name: "Create a follow-up task" })).toBeVisible();
    const item = replyItem();
    const preview = within(item).getByRole("group", { name: "Email preview" });
    expect(within(preview).getByText("sigrid.testdal@nordlys-testkontor.example")).toBeVisible();
    expect(within(preview).getByText("The address the email came from")).toBeVisible();
    expect(within(preview).getByText("Re: Office cleaning quote request - Nordlys Testkontor AS")).toBeVisible();
    expect(preview.querySelector(".mail-preview__text")).toHaveTextContent(/Thank you for your enquiry about weekly office cleaning\./);
    expect(within(preview).getByText("Written by LeadOps and checked")).toBeVisible();
    expect(within(item).queryByRole("textbox")).toBeNull();
    expect(within(item).getByRole("button", { name: "Edit response" })).toBeEnabled();

    // Every proposal is included by default; one approval covers them.
    for (const name of ["Include: Add Sigrid to Salesforce", "Include: Create a follow-up task", "Include: the reply"]) {
      expect(screen.getByRole("checkbox", { name })).toBeChecked();
    }
    expect(within(footer()).getByText(
      "LeadOps will add Sigrid to Salesforce, create the follow-up task and save the reply to your Gmail drafts.",
    )).toBeVisible();
    expect(within(footer()).getByText(/No email is sent: you review and send the reply from Gmail\./)).toBeVisible();
    expect(screen.getAllByRole("button", { name: /^Approve/ })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Approve & let LeadOps handle it" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: /send/i })).toBeNull();
    expect(posts(calls)).toEqual([]);
  });

  it("approves everything with one click: the Salesforce plan, then the exact reply, and shows only what succeeded", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = (path) => {
      if (path.endsWith("/plan/run")) {
        api.details = { 1: detail({ status: "succeeded", attempts: 1 }), 2: succeededTask() };
        api.enquiry = { ...WITH_REPLY, next_step: "review_reply", next_row_id: 3 };
        return COMPLETED;
      }
      api.reply = replyOut({}, { status: "succeeded", draft_id: "r-1", attempts: 1 });
      api.enquiry = { ...WITH_REPLY, stage: "done", next_step: null, next_row_id: null, resolution: "added" };
      return { status: 200, body: {} };
    };
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" }));

    expect(posts(calls)).toEqual([
      [
        "POST /api/enquiries/m1/plan/run",
        { reviewer_id: "maria.holm", actions: [{ row_id: 1, payload_hash: LEAD_HASH }, { row_id: 2, payload_hash: TASK_HASH }] },
      ],
      [
        "POST /api/enquiries/m1/reply/save",
        { row_id: 3, payload_hash: "c".repeat(64), reviewer_id: "maria.holm", acknowledge_warnings: false },
      ],
    ]);
    const done = (await screen.findByRole("heading", { name: "What LeadOps did" })).closest("section")!;
    expect(within(done).getAllByRole("listitem").map((item) => item.querySelector(".outcome__title")?.textContent)).toEqual([
      "Lead added to Salesforce",
      "Follow-up task created",
      "Customer response saved to Gmail drafts",
    ]);
    expect(within(done).getByText("To sigrid.testdal@nordlys-testkontor.example")).toBeVisible();
    const gmail = within(done).getByRole("link", { name: "Open Gmail drafts" });
    expect(gmail).toHaveAttribute("href", "https://mail.google.com/mail/#drafts");
    expect(gmail).toHaveAttribute("target", "_blank");
    expect(within(done).getByText("The response is waiting in your Gmail drafts, ready for you to review and send.")).toBeVisible();
    expect(screen.getByText(REPLY_TEXT.split("\n")[2]!, { exact: false })).not.toBeVisible();
    await userEvent.click(within(done).getByText("View the saved response"));
    expect(done.querySelector(".mail-preview__text")).toBeVisible();
    expect(footer()).toBeNull();
  });

  it("leaves the reply out of the approval when it is unticked, and keeps it waiting", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = () => COMPLETED;
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("checkbox", { name: "Include: the reply" }));
    expect(within(replyItem()).getByText("Left out of this approval")).toBeVisible();
    expect(within(footer()).getByText("LeadOps will add Sigrid to Salesforce and create the follow-up task.")).toBeVisible();
    expect(within(footer()).getByText("Left out: the reply. It stays here for later; nothing is declined.")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Approve & let LeadOps handle it" }));

    expect(posts(calls).map(([request]) => request)).toEqual(["POST /api/enquiries/m1/plan/run"]);
  });

  it("approves only the included Salesforce change on its own when another is left out", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = (path) => {
      if (path.endsWith("/execute")) {
        api.details = { 1: detail({ status: "succeeded", attempts: 1 }), 2: taskDetail({ dependency: { ...taskDetail().dependency!, status: "succeeded" } }) };
        return { status: 200, body: { row_id: 1, status: "succeeded", code: null, record_id: "00Q1", attempt: 1 } };
      }
      if (path.endsWith("/reply/save")) api.reply = replyOut({}, { status: "succeeded", attempts: 1 });
      return { status: 200, body: {} };
    };
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("checkbox", { name: "Include: Create a follow-up task" }));
    expect(within(footer()).getByText(
      "LeadOps will add Sigrid to Salesforce and save the reply to your Gmail drafts.",
    )).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Approve & let LeadOps handle it" }));

    expect(posts(calls)).toEqual([
      ["POST /api/actions/1/approve", { payload_hash: LEAD_HASH, reviewer_id: "maria.holm" }],
      ["POST /api/actions/1/execute", { payload_hash: LEAD_HASH, reviewer_id: "maria.holm" }],
      [
        "POST /api/enquiries/m1/reply/save",
        { row_id: 3, payload_hash: "c".repeat(64), reviewer_id: "maria.holm", acknowledge_warnings: false },
      ],
    ]);
    // The task was never approved: it is still waiting for a decision.
    expect(await screen.findByRole("heading", { name: "Done so far" })).toBeVisible();
    expect(screen.getByRole("heading", { level: 3, name: "Create a follow-up task" })).toBeVisible();
  });

  it("leaves a task out together with the new lead it belongs to", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = () => ({ status: 200, body: {} });
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("checkbox", { name: "Include: Add Sigrid to Salesforce" }));
    const task = screen.getByRole("checkbox", { name: "Include: Create a follow-up task" });
    expect(task).not.toBeChecked();
    expect(task).toBeDisabled();
    expect(screen.getByText("Left out with the new lead it belongs to")).toBeVisible();
    expect(within(footer()).getByText("LeadOps will save the reply to your Gmail drafts.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Approve & save to Gmail drafts" })).toBeEnabled();
    await userEvent.click(screen.getByRole("button", { name: "Approve & save to Gmail drafts" }));

    expect(posts(calls).map(([request]) => request)).toEqual(["POST /api/enquiries/m1/reply/save"]);
  });

  it("offers nothing to approve when every proposal is left out", async () => {
    fakeApi({ enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() });
    renderReview();

    await userEvent.click(await screen.findByRole("checkbox", { name: "Include: Add Sigrid to Salesforce" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Include: the reply" }));
    expect(within(footer()).getByText("Choose at least one proposal to approve.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Approve & let LeadOps handle it" })).toBeDisabled();
  });

  it("still saves the chosen reply when a Salesforce change does not succeed, and says only what was done", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = (path) => {
      if (path.endsWith("/reply/save")) {
        api.reply = replyOut({}, { status: "succeeded", attempts: 1 });
        return { status: 200, body: {} };
      }
      api.details = {
        1: detail({ status: "succeeded", attempts: 1 }),
        2: taskDetail({ status: "not_sent", attempts: 1, dependency: { ...taskDetail().dependency!, status: "succeeded" } }),
      };
      api.enquiry = { ...WITH_REPLY, stage: "needs_attention", next_step: "retry_possible", next_row_id: 2 };
      return { status: 200, body: { run_id: 1, outcome: "stopped", reports: [], not_attempted: [] } };
    };
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" }));

    expect(posts(calls).map(([request]) => request)).toEqual([
      "POST /api/enquiries/m1/plan/run",
      "POST /api/enquiries/m1/reply/save",
    ]);
    const done = (await screen.findByRole("heading", { name: "Done so far" })).closest("section")!;
    expect(within(done).getAllByRole("listitem").map((item) => item.querySelector(".outcome__title")?.textContent)).toEqual([
      "Lead added to Salesforce",
      "Customer response saved to Gmail drafts",
    ]);
    expect(screen.queryByText("Follow-up task created")).toBeNull();
    expect(screen.getByText("Step 2 wasn't added")).toBeVisible();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
  });

  it("withdraws a single approval whose attempt could not start", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = (path) =>
      path.endsWith("/execute") ? { status: 503, body: { error: { code: "crm_unavailable" } } } : { status: 200, body: {} };
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("checkbox", { name: "Include: Create a follow-up task" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve & let LeadOps handle it" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("couldn't connect to Salesforce, so nothing was sent");
    expect(posts(calls)).toEqual([
      ["POST /api/actions/1/approve", { payload_hash: LEAD_HASH, reviewer_id: "maria.holm" }],
      ["POST /api/actions/1/execute", { payload_hash: LEAD_HASH, reviewer_id: "maria.holm" }],
      ["POST /api/actions/1/revoke", { payload_hash: LEAD_HASH, reviewer_id: "maria.holm" }],
      [
        "POST /api/enquiries/m1/reply/save",
        { row_id: 3, payload_hash: "c".repeat(64), reviewer_id: "maria.holm", acknowledge_warnings: false },
      ],
    ]);
  });

  it("reports a reply that wasn't saved after the Salesforce changes were made", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = (path) => {
      if (path.endsWith("/plan/run")) {
        api.details = { 1: detail({ status: "succeeded", attempts: 1 }), 2: succeededTask() };
        return COMPLETED;
      }
      api.reply = replyOut({}, { status: "not_sent", attempts: 1 });
      api.enquiry = { ...WITH_REPLY, stage: "needs_attention", next_step: "retry_possible", next_row_id: 3 };
      return { status: 200, body: {} };
    };
    fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Approve & let LeadOps handle it" }));

    const done = (await screen.findByRole("heading", { name: "Done so far" })).closest("section")!;
    expect(within(done).getByText("Lead added to Salesforce")).toBeVisible();
    expect(within(done).getByText("Follow-up task created")).toBeVisible();
    expect(within(done).queryByText("Customer response saved to Gmail drafts")).toBeNull();
    expect(within(done).queryByRole("link", { name: "Open Gmail drafts" })).toBeNull();
    expect(within(replyItem()).getByText(/The draft wasn't saved: Gmail couldn't be reached/)).toBeVisible();
    expect(within(replyItem()).getByRole("button", { name: "Try again" })).toBeEnabled();
  });

  it("edits the reply as a new version, then needs its warnings confirmed before approving", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = (path) => {
      if (path.endsWith("/reply/revise")) {
        api.reply = replyOut(
          {},
          {
            row_id: 4,
            version: 2,
            source: "edited",
            payload_hash: "d".repeat(64),
            body: "Hi Sigrid,\n\nWe can start on Monday. The price is 4500 NOK.",
            warnings: ["availability_or_commitment", "currency_or_percent"],
          },
        );
        return { status: 200, body: {} };
      }
      if (path.endsWith("/plan/run")) return COMPLETED;
      return { status: 200, body: {} };
    };
    const calls = fakeApi(api);
    renderReview();

    await userEvent.click(await within(await screen.findByRole("article", { name: "Reply to Sigrid" })).findByRole("button", { name: "Edit response" }));
    const box = within(replyItem()).getByRole("textbox", { name: "Message" });
    expect(box).toHaveValue(REPLY_TEXT);
    const approve = screen.getByRole("button", { name: "Approve & let LeadOps handle it" });
    expect(approve).toBeDisabled();
    expect(within(footer()).getByText("Finish editing the reply first: save or cancel your changes.")).toBeVisible();
    await userEvent.clear(box);
    await userEvent.type(box, "Hi Sigrid, we can start on Monday. The price is 4500 NOK.");
    await userEvent.click(within(replyItem()).getByRole("button", { name: "Save changes" }));
    expect(posts(calls)[0]).toEqual([
      "POST /api/enquiries/m1/reply/revise",
      { row_id: 3, payload_hash: "c".repeat(64), body: "Hi Sigrid, we can start on Monday. The price is 4500 NOK.", reviewer_id: "maria.holm" },
    ]);

    expect(await within(replyItem()).findByText("Edited by you · version 2")).toBeVisible();
    expect(within(replyItem()).getByText("commits to availability, a start, a booking or a guarantee")).toBeVisible();
    expect(within(replyItem()).getByText("mentions a price, currency or percentage")).toBeVisible();
    expect(approve).toBeDisabled();
    expect(within(footer()).getByText("Confirm the reply's check points first.")).toBeVisible();
    await userEvent.click(within(replyItem()).getByRole("checkbox", { name: /checked these points/ }));
    await userEvent.click(approve);
    expect(posts(calls).at(-1)).toEqual([
      "POST /api/enquiries/m1/reply/save",
      { row_id: 4, payload_hash: "d".repeat(64), reviewer_id: "maria.holm", acknowledge_warnings: true },
    ]);
  });

  it("cancels an edit without changing anything", async () => {
    const calls = fakeApi({ enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() });
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Edit response" }));
    await userEvent.type(within(replyItem()).getByRole("textbox", { name: "Message" }), " more");
    await userEvent.click(within(replyItem()).getByRole("button", { name: "Cancel" }));

    expect(within(replyItem()).queryByRole("textbox")).toBeNull();
    expect(replyItem().querySelector(".mail-preview__text")).toHaveTextContent(/Kind regards,\s*Brightwell Facility Services$/);
    expect(screen.getByRole("button", { name: "Approve & let LeadOps handle it" })).toBeEnabled();
    expect(posts(calls)).toEqual([]);
  });

  it("explains a security block on an edit and keeps the text", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = () => ({ status: 422, body: { error: { code: "reply_blocked", error_code: "irregular_characters" } } });
    fakeApi(api);
    renderReview();

    await userEvent.click(await screen.findByRole("button", { name: "Edit response" }));
    await userEvent.type(within(replyItem()).getByRole("textbox", { name: "Message" }), " more");
    await userEvent.click(within(replyItem()).getByRole("button", { name: "Save changes" }));
    expect(await within(replyItem()).findByRole("alert")).toHaveTextContent(/invisible or control characters/);
    expect(within(replyItem()).getByRole("textbox", { name: "Message" })).toHaveValue(REPLY_TEXT + " more");
  });

  it("declines the reply on its own, after confirmation", async () => {
    const api: Api = { enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() };
    api.onPost = () => {
      api.reply = replyOut({ can_compose: true }, { status: "rejected" });
      return { status: 200, body: {} };
    };
    const calls = fakeApi(api);
    renderReview();

    const item = await screen.findByRole("article", { name: "Reply to Sigrid" });
    await userEvent.click(within(item).getByRole("button", { name: "Decline" }));
    await userEvent.click(within(item).getByRole("button", { name: "Yes, decline" }));

    expect(posts(calls)).toEqual([
      ["POST /api/actions/3/reject", { payload_hash: "c".repeat(64), reviewer_id: "maria.holm" }],
    ]);
    expect(await within(replyItem()).findByText("Declined. Nothing was saved.")).toBeVisible();
    expect(within(replyItem()).getByRole("button", { name: "Write a reply yourself" })).toBeEnabled();
    // The Salesforce changes are still offered.
    expect(within(footer()).getByText("LeadOps will add Sigrid to Salesforce and create the follow-up task.")).toBeVisible();
  });

  it("makes the reply the primary action of a clarification-only enquiry", async () => {
    const clarify = enquiry({
      ...SIGRID,
      company: null,
      classification: "needs_clarification",
      missing: ["company"],
      actions: [REPLY_ACTION],
      next_step: "review_reply",
      next_row_id: 3,
    });
    const api: Api = { enquiry: clarify, reply: replyOut({ draft_kind: "clarification", required_topics: ["company"] }) };
    api.onPost = () => ({ status: 200, body: {} });
    const calls = fakeApi(api);
    renderReview();

    const item = (await screen.findByRole("heading", { level: 3, name: "Ask Sigrid for their company name" })).closest("article")!;
    expect(within(item).getByText("This reply asks the customer for their company name.")).toBeVisible();
    expect(screen.queryByRole("checkbox", { name: /Include/ })).toBeNull();
    expect(screen.getByText("No Salesforce changes for this enquiry.")).toBeVisible();
    expect(screen.queryByText("LeadOps didn't prepare any Salesforce change for this enquiry.")).toBeNull();
    expect(screen.queryByText("View exactly what LeadOps will change")).toBeNull();
    expect(within(footer()).getByText("LeadOps will save the clarification email to your Gmail drafts.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Approve & let LeadOps handle it" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Approve & save to Gmail drafts" }));
    expect(posts(calls).map(([request]) => request)).toEqual(["POST /api/enquiries/m1/reply/save"]);
  });

  it("gives a clear path to write the reply when the AI draft was blocked, without showing that text", async () => {
    const api: Api = {
      enquiry: WITH_REPLY,
      details: { 1: detail(), 2: taskDetail() },
      reply: replyOut({ ai_draft_status: "blocked", ai_block_reason: "policy_violation", can_compose: true }, null),
    };
    api.onPost = () => ({ status: 200, body: {} });
    const calls = fakeApi(api);
    renderReview();

    const item = (await screen.findByRole("heading", { level: 3, name: "Write a reply to Sigrid" })).closest("article")!;
    expect(within(item).getByText(/didn't pass the safety checks, so it was discarded/)).toBeVisible();
    const box = within(item).getByRole("textbox", { name: "Your reply" });
    expect(box).toHaveValue("");
    // The Salesforce changes can still be approved; the reply isn't part of it yet.
    expect(screen.queryByRole("checkbox", { name: "Include: the reply" })).toBeNull();
    expect(within(footer()).getByText("LeadOps will add Sigrid to Salesforce and create the follow-up task.")).toBeVisible();
    await userEvent.type(box, "Hi Sigrid, thank you for your enquiry.");
    await userEvent.click(within(item).getByRole("button", { name: "Save reply" }));
    expect(posts(calls)).toEqual([
      ["POST /api/enquiries/m1/reply/compose", { body: "Hi Sigrid, thank you for your enquiry.", reviewer_id: "maria.holm" }],
    ]);
  });

  it("names a demo reply as a hand-written example, not AI output", async () => {
    const marker = document.createElement("meta");
    marker.name = "leadops-mode";
    marker.content = "demo";
    document.head.append(marker);
    try {
      fakeApi({ enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() });
      renderReview();
      const item = await screen.findByRole("article", { name: "Reply to Sigrid" });
      expect(within(item).getByText("Hand-written demo example standing in for the AI, checked by LeadOps")).toBeVisible();
      expect(within(item).queryByText("Written by LeadOps and checked")).toBeNull();
    } finally {
      marker.remove();
    }
  });

  it("says the reply will be saved before approval, not that it was", async () => {
    fakeApi({ enquiry: WITH_REPLY, details: { 1: detail(), 2: taskDetail() }, reply: replyOut() });
    renderReview();

    const item = await screen.findByRole("article", { name: "Reply to Sigrid" });
    expect(within(item).getByText("Save to your Gmail drafts for you to review and send.")).toBeVisible();
    expect(within(item).queryByText(/^Saved to your Gmail drafts/)).toBeNull();
  });

  it("names a reply-only, manual-review enquiry without saying nothing was prepared", async () => {
    const manual = enquiry({
      ...SIGRID,
      actions: [REPLY_ACTION],
      stage: "needs_attention",
      next_step: "manual_review",
      next_row_id: null,
    });
    fakeApi({ enquiry: manual, reply: replyOut() });
    renderReview();

    expect(
      await screen.findByRole("heading", {
        level: 2,
        name: "This one needs your judgement. No Salesforce change was prepared; a reply is ready for you to review.",
      }),
    ).toBeVisible();
    expect(screen.queryByText(/didn't prepare any change/)).toBeNull();
    expect(screen.getByText("No Salesforce changes for this enquiry.")).toBeVisible();
  });

  it("offers no editor without a reply address", async () => {
    fakeApi({
      enquiry: WITH_REPLY,
      details: { 1: detail(), 2: taskDetail() },
      reply: replyOut({ recipient: null, recipient_source: null, no_recipient_reason: "no_reply_address" }, null),
    });
    renderReview();

    const item = (await screen.findByRole("heading", { level: 3, name: "Reply to Sigrid" })).closest("article")!;
    expect(within(item).getByText(/came from a no-reply address/)).toBeVisible();
    expect(within(item).queryByRole("textbox")).toBeNull();
    expect(within(item).queryByRole("group", { name: "Email preview" })).toBeNull();
  });

  it("asks to check Gmail after an uncertain outcome", async () => {
    const api: Api = {
      enquiry: WITH_REPLY,
      details: { 1: detail(), 2: taskDetail() },
      reply: replyOut({}, { status: "outcome_unknown", error_code: "transport" }),
    };
    api.onPost = () => ({ status: 200, body: {} });
    const calls = fakeApi(api);
    renderReview();

    const item = await screen.findByRole("article", { name: "Reply to Sigrid" });
    expect(within(item).getByText(/confirmed whether the draft was saved/)).toBeVisible();
    await userEvent.click(within(item).getByRole("button", { name: "Check Gmail" }));
    expect(posts(calls)).toEqual([["POST /api/actions/3/reconcile", { payload_hash: "c".repeat(64) }]]);
  });

  it("lets the reply be approved on its own while a Salesforce change waits to be added", async () => {
    const grant = { authorizer_id: "maria.holm", interface: "dashboard", created_at: "2026-11-21T19:00:00Z", expires_at: "2026-11-22T19:00:00Z" };
    const api: Api = {
      enquiry: { ...WITH_REPLY, next_step: "add_to_salesforce" },
      details: { 1: detail({ status: "approved", grant }), 2: taskDetail() },
      reply: replyOut(),
    };
    api.onPost = () => ({ status: 200, body: {} });
    const calls = fakeApi(api);
    renderReview();

    expect(await screen.findByRole("button", { name: "Let LeadOps proceed" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Approve & let LeadOps handle it" })).toBeNull();
    await userEvent.click(within(replyItem()).getByRole("button", { name: "Approve & save to Gmail drafts" }));
    expect(posts(calls)).toEqual([
      [
        "POST /api/enquiries/m1/reply/save",
        { row_id: 3, payload_hash: "c".repeat(64), reviewer_id: "maria.holm", acknowledge_warnings: false },
      ],
    ]);
  });
});
