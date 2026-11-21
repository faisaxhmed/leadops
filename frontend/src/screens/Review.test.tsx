import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Enquiry } from "../api/client";
import type { ActionDetail } from "../review/model";
import { action, enquiry, syncRun } from "../test/factories";
import { detail, taskDetail } from "../test/reviewFactories";
import { ReviewScreen } from "./Review";

const MARIA = { displayName: "Maria Holm", reviewerId: "maria.holm" };
const NOW = () => new Date(2026, 10, 21, 20, 0);

const SIGRID = enquiry({
  gmail_id: "m1",
  sender: "sender@example.com",
  contact_name: "Sigrid Testdal",
  company: "Nordlys Testkontor AS",
  subject: "Office cleaning quote request - Nordlys Testkontor AS",
  summary: "Requests a quote for weekly office cleaning of their 400 m² office.",
  received_at: new Date(2026, 10, 21, 18, 34).toISOString(),
  priority: "medium",
  actions: [action({ row_id: 1 }), action({ row_id: 2, kind: "crm.create_followup_task", depends_on: 1 })],
  next_row_id: 1,
});

interface Api {
  enquiry?: Enquiry;
  details?: Record<number, ActionDetail | { status: number; code: string }>;
  failEnquiry?: number | "network";
}

function fakeApi(api: Api) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? "GET"} ${path}`);
      const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
      if (path.startsWith("/api/sync/runs")) return json(200, [syncRun()]);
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

function step(title: string) {
  return screen.getByRole("heading", { name: title }).closest("article")!;
}

describe("Review & actions (read-only)", () => {
  it("shows the enquiry, what the AI read and what the rules decided", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();

    expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(
      "Office cleaning quote request - Nordlys Testkontor AS",
    );
    expect(screen.getByText("Summary written by AI")).toBeInTheDocument();
    expect(screen.getByText("Requests a quote for weekly office cleaning of their 400 m² office.")).toBeInTheDocument();
    expect(screen.getByText("LeadOps keeps only this summary. The full email stays in Gmail.")).toBeInTheDocument();

    const ai = screen.getByRole("heading", { name: "What the AI read from the email" }).closest("section")!;
    expect(within(ai).getByText("Sigrid Testdal")).toBeInTheDocument();
    expect(within(ai).getByText("Asking to buy a service")).toBeInTheDocument();

    const rules = screen.getByRole("heading", { name: "What your rules decided" }).closest("section")!;
    expect(within(rules).getByText(/not by the AI/)).toBeInTheDocument();
    expect(within(rules).getByText("Medium because it asks for a service you offer, with no urgent deadline.")).toBeInTheDocument();
    expect(within(rules).getByText("Office cleaning")).toBeInTheDocument();

    const check = screen.getByRole("heading", { name: "Existing customer check" }).closest("section")!;
    expect(within(check).getByText("No existing customer found")).toBeInTheDocument();
    expect(within(check).getByText("Email domain")).toBeInTheDocument();
    expect(within(check).getByText("nordlys-testkontor.example")).toBeInTheDocument();
    expect(screen.getByText("Approve a new lead and a follow-up task")).toBeInTheDocument();
  });

  it("shows every proposed Salesforce field before anything else, with technical details folded away", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();

    const lead = (await screen.findByRole("heading", { name: "Add a new lead" })).closest("article")!;
    for (const field of detail().fields) {
      expect(within(lead).getAllByText(field.value)[0]).toBeVisible();
    }
    expect(within(lead).getByText("First name")).toBeVisible();
    expect(within(lead).getByText("Waiting for your approval")).toBeVisible();
    expect(within(lead).getByText("The first and last name were split automatically. Check they're right.")).toBeVisible();
    expect(within(lead).getByText(detail().payload_hash)).not.toBeVisible();

    const task = step("Add a follow-up task");
    for (const field of taskDetail().fields) {
      expect(within(task).getAllByText(field.value)[0]).toBeVisible();
    }
    expect(within(task).getByText("The new lead from step 1")).toBeVisible();
    expect(within(task).getByText(/Runs only after step 1 \(the new lead\) has been added/)).toBeVisible();

    await userEvent.click(within(lead).getByText("Technical details"));
    expect(within(lead).getByText(detail().payload_hash)).toBeVisible();
  });

  it("offers no way to approve, reject or execute yet", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();
    await screen.findByRole("heading", { name: "Add a new lead" });

    const names = screen.getAllByRole("button").map((button) => button.textContent ?? "");
    expect(names.filter((name) => /approve|reject|decline|add|execute|retry|check salesforce/i.test(name))).toEqual([]);
    expect(screen.getByText(/Approving isn't available in this version yet/)).toBeInTheDocument();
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

    const card = (await screen.findByRole("heading", { name: "Add a follow-up task" })).closest("article")!;
    expect(within(card).getByText("Added to Salesforce")).toBeVisible();
    expect(within(card).getByText("Their existing record in Salesforce")).toBeVisible();
    expect(within(card).getByText(/Approved by faisa, valid until/)).toBeVisible();
    expect(within(card).getByText("00TjV000001ABCDEFG")).not.toBeVisible();
    expect(screen.getByText("Already a customer")).toBeInTheDocument();
    expect(screen.getByText("Exactly one person in Salesforce has this email address.")).toBeInTheDocument();
  });

  it("explains an enquiry where nothing was prepared, including a possible match", async () => {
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

    expect(await screen.findByText("Possibly an existing customer")).toBeInTheDocument();
    expect(screen.getByText("A company with the same email domain or name exists in Salesforce.")).toBeInTheDocument();
    expect(screen.getByText(/keeps the search details only with a prepared change/)).toBeInTheDocument();
    expect(screen.getByText("LeadOps didn't prepare any change for this enquiry.")).toBeInTheDocument();
    expect(screen.getByText("No new lead, because they may already be in Salesforce.")).toBeInTheDocument();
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

    expect(await screen.findByText(/The AI declined to read this email/)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "What your rules decided" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Existing customer check" })).not.toBeInTheDocument();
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

    expect(await screen.findByRole("heading", { name: "LeadOps couldn't process this enquiry" })).toBeInTheDocument();
    expect(screen.getByText(/tried 3 times without success/)).toBeInTheDocument();
    expect(screen.getByText("TimeoutError")).not.toBeVisible();
  });

  it("shows a change that fails its safety check without its content, and the others normally", async () => {
    fakeApi({ enquiry: SIGRID, details: { 1: { status: 409, code: "integrity_failure" }, 2: taskDetail() } });
    renderReview();

    expect(await screen.findByText("This change can't be shown")).toBeInTheDocument();
    expect(screen.getByText(/failed LeadOps' safety check/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Add a follow-up task" })).toBeInTheDocument();
    expect(screen.queryByText("Testdal")).not.toBeInTheDocument();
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
    expect(await screen.findByRole("heading", { name: "Add a new lead" })).toBeInTheDocument();
  });

  it("reads only: no request changes anything", async () => {
    const calls = fakeApi({ enquiry: SIGRID, details: { 1: detail(), 2: taskDetail() } });
    renderReview();
    await screen.findByRole("heading", { name: "Add a new lead" });

    expect(calls.every((call) => call.startsWith("GET "))).toBe(true);
    expect(calls).toContain("GET /api/actions/1");
    expect(calls).toContain("GET /api/actions/2");
  });

  it("goes back to the enquiry's own tab", async () => {
    fakeApi({ enquiry: { ...SIGRID, stage: "done", next_step: null, resolution: "added" }, details: { 1: detail(), 2: taskDetail() } });
    renderReview();
    await screen.findByRole("heading", { name: "Add a new lead" });

    await userEvent.click(screen.getByRole("link", { name: "Back to Enquiries" }));

    expect(screen.getByTestId("location")).toHaveTextContent("/enquiries?category=done");
  });
});
