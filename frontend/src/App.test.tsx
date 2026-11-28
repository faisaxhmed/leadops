import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { overview } from "./test/factories";

function stubApi() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string) => {
      const body = path === "/api/overview" ? overview(0) : [];
      return new Response(JSON.stringify(body), { status: 200 });
    }),
  );
}

function renderApp(path = "/") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App />
    </MemoryRouter>,
  );
}

describe("App", () => {
  it("asks for a name once, remembers it and greets with it", async () => {
    stubApi();
    renderApp();

    await userEvent.type(screen.getByLabelText("What should we call you?"), "Øystein Lærum");
    expect(screen.getByText("oystein.laerum")).toBeInTheDocument();
    expect(screen.getByText(/not a login/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(/, Øystein\.$/);
    expect(JSON.parse(window.localStorage.getItem("leadops.reviewer") ?? "{}")).toEqual({
      displayName: "Øystein Lærum",
      reviewerId: "oystein.laerum",
    });
  });

  it("asks for a reviewer ID when the name gives none", async () => {
    stubApi();
    renderApp();

    await userEvent.type(screen.getByLabelText("What should we call you?"), "李");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Use letters, digits");

    await userEvent.type(screen.getByLabelText(/How should approvals record you/), "li");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(/, 李\.$/);
  });

  it("requires a name", async () => {
    stubApi();
    renderApp();

    await userEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(screen.getByRole("alert")).toHaveTextContent("Please enter your name.");
    expect(window.localStorage.getItem("leadops.reviewer")).toBeNull();
  });

  it("says plainly that a page that doesn't exist is not available", async () => {
    window.localStorage.setItem("leadops.reviewer", JSON.stringify({ displayName: "Maria", reviewerId: "maria" }));
    stubApi();
    renderApp("/settings");

    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("This page isn't available yet.");
    expect(screen.getByText(/Nothing has been changed/)).toBeInTheDocument();
  });

  it("says integrations and replies are simulated only when served as the demonstration", () => {
    stubApi();
    const { unmount } = renderApp();
    expect(screen.queryByRole("note")).toBeNull();
    unmount();

    const marker = document.createElement("meta");
    marker.name = "leadops-mode";
    marker.content = "demo";
    document.head.append(marker);
    try {
      renderApp();
      expect(screen.getByRole("note")).toHaveTextContent(
        "Demo Gmail, Salesforce and the AI are simulated. Replies are hand-written examples, not AI output.",
      );
    } finally {
      marker.remove();
    }
  });
});
