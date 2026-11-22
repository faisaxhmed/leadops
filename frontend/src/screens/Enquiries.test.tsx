import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation, useParams } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Enquiry, Overview } from "../api/client";
import { action, enquiry, overview, syncRun } from "../test/factories";
import { EnquiriesScreen } from "./Enquiries";

const MARIA = { displayName: "Maria Holm", reviewerId: "maria.holm" };
const NOW = () => new Date(2026, 10, 21, 12, 0);
const local = (day: number, hour: number) => new Date(2026, 10, day, hour, 0).toISOString();

const EMMA = enquiry({ gmail_id: "emma1", priority: "high", subject: "Catering for a company lunch", received_at: local(21, 8) });
const JONAS = enquiry({
  gmail_id: "jonas1",
  contact_name: "Jonas Berg",
  company: "Berg Eiendom",
  priority: "medium",
  subject: "Can you deliver to Bergen next Friday?",
  duplicate_status: "exact_match",
  next_row_id: 2,
  actions: [action({ row_id: 2, kind: "crm.create_followup_task" })],
  received_at: local(20, 15),
});
const PETTER = enquiry({ gmail_id: "petter1", contact_name: "Petter Nilsen", company: null, priority: "low", subject: "Gluten-free cakes?", received_at: local(20, 9) });
const UNSURE = enquiry({
  gmail_id: "unsure1",
  contact_name: "Kari Nordmann",
  stage: "needs_attention",
  next_step: "check_salesforce",
  next_row_id: 1,
  actions: [action({ status: "outcome_unknown" })],
});
const DONE_TODAY = enquiry({
  gmail_id: "done1",
  contact_name: "Ingrid Holm",
  stage: "done",
  next_step: null,
  next_row_id: null,
  resolution: "added",
  actions: [action({ status: "succeeded", updated_at: local(21, 9) })],
});
const DECLINED = enquiry({
  gmail_id: "declined1",
  contact_name: "Per Hansen",
  stage: "done",
  next_step: null,
  next_row_id: null,
  resolution: "declined",
  actions: [action({ status: "rejected", updated_at: local(18, 9) })],
});

function counts(toDecide: number, attention: number, done: number): Overview {
  return overview(toDecide, {
    enquiries_by_stage: [
      { stage: "to_decide", count: toDecide },
      { stage: "needs_attention", count: attention },
      { stage: "done", count: done },
    ],
  });
}

function fakeApi(state: { overview: Overview; enquiries: Enquiry[]; fail?: boolean }) {
  const calls: { method: string; path: string; body?: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      calls.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
      if (state.fail) return json(500, { error: { code: "internal_error" } });
      if (path === "/api/overview") return json(200, state.overview);
      if (path.startsWith("/api/enquiries")) return json(200, state.enquiries);
      if (path.startsWith("/api/sync/runs/")) return json(200, syncRun());
      if (path.startsWith("/api/sync/runs")) return json(200, [syncRun({ finished_at: local(21, 8) })]);
      if (path === "/api/sync") return json(202, syncRun({ status: "running", finished_at: null }));
      return json(404, { error: { code: "not_found" } });
    }),
  );
  return calls;
}

function Where() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function EnquiryPage() {
  return <p>Review page {useParams().gmailId}</p>;
}

function renderAt(path = "/enquiries") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          path="/enquiries"
          element={
            <>
              <EnquiriesScreen reviewer={MARIA} now={NOW} />
              <Where />
            </>
          }
        />
        <Route path="/enquiries/:gmailId" element={<EnquiryPage />} />
        <Route path="/" element={<p>Overview page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

const ALL = [EMMA, JONAS, PETTER, UNSURE, DONE_TODAY, DECLINED];

function rowNames() {
  return screen.queryAllByRole("link", { name: /^[A-Z][a-z]+ [A-Z]/ }).map((link) => link.getAttribute("href"));
}

describe("Enquiries", () => {
  it("opens on Ready for action with real counts and priority groups", async () => {
    fakeApi({ overview: counts(3, 1, 18), enquiries: ALL });
    renderAt();

    const tabs = await screen.findAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent)).toEqual(["Ready for action3", "Needs review1", "Completed18"]);
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    await screen.findByRole("heading", { name: "High priority" });
    expect(screen.getAllByRole("heading", { level: 2 }).map((heading) => heading.textContent)).toEqual([
      "High priority",
      "Medium priority",
      "Low priority",
    ]);
    expect(rowNames()).toEqual(["/enquiries/emma1", "/enquiries/jonas1", "/enquiries/petter1"]);
    const jonas = screen.getByRole("link", { name: /^Jonas Berg/ });
    expect(within(jonas).getByText("Berg Eiendom · existing customer")).toBeInTheDocument();
    expect(within(jonas).getByText("Approve a follow-up task on their existing record")).toBeInTheDocument();
    expect(within(jonas).getByText("Yesterday")).toBeInTheDocument();
    expect(within(screen.getByRole("link", { name: /^Emma Larsen/ })).getByText("Today 08:00")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(/private customer|follow-up call/i);
  });

  it("switches tabs, keeps the tab in the address and uses each tab's default order", async () => {
    fakeApi({ overview: counts(3, 1, 2), enquiries: ALL });
    renderAt();
    await screen.findByRole("heading", { name: "High priority" });

    await userEvent.click(screen.getByRole("tab", { name: /Needs review/ }));
    expect(screen.getByTestId("location")).toHaveTextContent("/enquiries?category=needs-attention");
    expect(screen.getByRole("heading", { name: "Most urgent first" })).toBeInTheDocument();
    expect(screen.getByText("We're not sure the new lead was saved. Check Salesforce before anything else.")).toBeInTheDocument();
    expect(screen.getByLabelText("Sorted by")).toHaveValue("priority");

    await userEvent.click(screen.getByRole("tab", { name: /Completed/ }));
    expect(screen.getByLabelText("Sorted by")).toHaveValue("newest");
    expect(screen.getAllByRole("heading", { level: 2 }).map((heading) => heading.textContent)).toEqual(["Today", "Earlier"]);
    expect(screen.getByText("Added as a new lead")).toBeInTheDocument();
    expect(screen.getByText("Declined. Nothing was added.")).toBeInTheDocument();
  });

  it("opens directly on the category named in the address, as the Overview links it", async () => {
    fakeApi({ overview: counts(3, 1, 2), enquiries: ALL });
    renderAt("/enquiries?category=needs-attention");

    expect(await screen.findByRole("tab", { name: /Needs review/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByRole("link", { name: /^Kari Nordmann/ })).toBeInTheDocument();
  });

  it("marks Needs review only when something needs review", async () => {
    fakeApi({ overview: counts(3, 0, 2), enquiries: [EMMA] });
    renderAt();

    const tab = await screen.findByRole("tab", { name: /Needs review/ });
    await waitFor(() => expect(tab).toHaveTextContent("0"));
    expect(tab.querySelector(".tab__dot")).toBeNull();
  });

  it("filters by priority and search, and offers a way back", async () => {
    fakeApi({ overview: counts(3, 1, 2), enquiries: ALL });
    renderAt();
    await screen.findByRole("heading", { name: "High priority" });

    await userEvent.click(screen.getByRole("button", { name: "Medium" }));
    expect(screen.getByRole("button", { name: "Medium" })).toHaveAttribute("aria-pressed", "true");
    expect(rowNames()).toEqual(["/enquiries/jonas1"]);

    await userEvent.click(screen.getByRole("button", { name: "All priorities" }));
    await userEvent.type(screen.getByLabelText("Search enquiries"), "gluten");
    expect(rowNames()).toEqual(["/enquiries/petter1"]);
    expect(screen.getByTestId("location")).toHaveTextContent("q=gluten");

    await userEvent.clear(screen.getByLabelText("Search enquiries"));
    await userEvent.type(screen.getByLabelText("Search enquiries"), "nobody here");
    expect(screen.getByText('No enquiries here match "nobody here".')).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(rowNames()).toHaveLength(3);
  });

  it("sorts newest first when asked", async () => {
    fakeApi({ overview: counts(3, 1, 2), enquiries: ALL });
    renderAt();
    await screen.findByRole("heading", { name: "High priority" });

    await userEvent.selectOptions(screen.getByLabelText("Sorted by"), "newest");

    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument();
    expect(rowNames()).toEqual(["/enquiries/emma1", "/enquiries/jonas1", "/enquiries/petter1"]);
    expect(screen.getByTestId("location")).toHaveTextContent("sort=newest");
  });

  it("shows a calm message for an empty tab", async () => {
    fakeApi({ overview: counts(0, 0, 0), enquiries: [] });
    renderAt();

    expect(await screen.findByText("Nothing is ready for action right now.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", { name: /Needs review/ }));
    expect(screen.getByText("Nothing needs review.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", { name: /Completed/ }));
    expect(screen.getByText("Nothing completed yet.")).toBeInTheDocument();
  });

  it("shows loading, then a problem with a way to try again", async () => {
    const state = { overview: counts(1, 0, 0), enquiries: [EMMA], fail: true };
    fakeApi(state);
    renderAt();

    expect(screen.getByText("Loading enquiries…")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("We couldn't load your enquiries.");
    state.fail = false;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("link", { name: /^Emma Larsen/ })).toBeInTheDocument();
  });

  it("opens an enquiry from its row", async () => {
    fakeApi({ overview: counts(3, 1, 2), enquiries: ALL });
    renderAt();

    await userEvent.click(await screen.findByRole("link", { name: /^Petter Nilsen/ }));

    expect(screen.getByText("Review page petter1")).toBeInTheDocument();
  });

  it("moves between tabs with the arrow keys", async () => {
    fakeApi({ overview: counts(3, 1, 2), enquiries: ALL });
    renderAt();
    const first = await screen.findByRole("tab", { name: /Ready for action/ });

    first.focus();
    await userEvent.keyboard("{ArrowRight}");

    expect(screen.getByRole("tab", { name: /Needs review/ })).toHaveFocus();
    expect(screen.getByRole("tab", { name: /Needs review/ })).toHaveAttribute("aria-selected", "true");
  });

  it("syncs from the top bar and links back to the Overview", async () => {
    const calls = fakeApi({ overview: counts(3, 1, 2), enquiries: ALL });
    renderAt();
    expect(await screen.findByText("Last checked 08:00")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Sync now" }));

    await waitFor(() =>
      expect(calls.find((call) => call.method === "POST")).toMatchObject({
        path: "/api/sync",
        body: { requested_by: "maria.holm" },
      }),
    );
    await userEvent.click(screen.getByRole("link", { name: "Overview" }));
    expect(screen.getByText("Overview page")).toBeInTheDocument();
  });
});
