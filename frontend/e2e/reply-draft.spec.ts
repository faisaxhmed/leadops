import { expect, test, type Page } from "@playwright/test";

// Customer replies are saved as Gmail drafts after approval; nothing is sent.

function watch(page: Page) {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });
  const changes: string[] = [];
  page.on("request", (request) => {
    if (request.method() !== "GET") changes.push(`${request.method()} ${new URL(request.url()).pathname}`);
  });
  return { errors, changes };
}

async function signIn(page: Page) {
  await page.goto("/");
  await page.getByLabel("What should we call you?").fill("Maria Holm");
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Maria.");
}

test("a clarification-only enquiry is finished by saving the reply as a Gmail draft", async ({ page }) => {
  const { errors, changes } = watch(page);
  await signIn(page);
  await page.goto("/enquiries/18c2f0a9b7d3e1f5");

  const reply = page.getByRole("article", { name: "Ask Sigrid for their company name" });
  await expect(reply.getByText("sigrid.dahl@example.org")).toBeVisible();
  await expect(reply.getByText("Re: Cleaning")).toBeVisible();
  await expect(reply.getByText(/which company are you contacting us for\?/)).toBeVisible();
  await expect(reply.getByText("This reply asks the customer for their company name.")).toBeVisible();
  await expect(page.getByText("No Salesforce changes for this enquiry.")).toBeVisible();
  await expect(page.getByRole("checkbox")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Approve & let LeadOps handle it" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /send/i })).toHaveCount(0);

  await page.getByRole("button", { name: "Approve & save to Gmail drafts" }).click();
  const done = page.locator("section", { has: page.getByRole("heading", { name: "What LeadOps did" }) });
  await expect(done.locator(".outcome__title")).toHaveText(["Customer response saved to Gmail drafts"]);
  await expect(done.getByRole("link", { name: "Open Gmail drafts" })).toBeVisible();
  expect(changes).toEqual(["POST /api/enquiries/18c2f0a9b7d3e1f5/reply/save"]);

  // The enquiry is finished: it is listed as completed, with the saved reply as its outcome.
  await page.getByRole("link", { name: "Enquiries", exact: true }).click();
  await page.getByRole("tab", { name: /Completed/ }).click();
  await expect(page.getByRole("link", { name: /Sigrid Dahl/ })).toContainText("Reply saved as a Gmail draft. Not sent.");
  expect(errors).toEqual([]);
});

test("a blocked AI draft is replaced by a written reply, approved with the lead and its warnings confirmed", async ({
  page,
}) => {
  const { errors, changes } = watch(page);
  await signIn(page);
  await page.goto("/enquiries/18c2f0a9b7d3e1f6");

  const reply = page.getByRole("article", { name: "Write a reply to Maren" });
  await expect(reply.getByText(/didn't pass the safety checks, so it was discarded/)).toBeVisible();
  await expect(page.getByText(/5000/)).toHaveCount(0);
  const box = reply.getByRole("textbox", { name: "Your reply" });
  await expect(box).toHaveValue("");
  await box.fill("Hi Maren,\n\nThank you for your enquiry. Weekly office cleaning starts at 1200 NOK.\n\nKind regards,\nBrightwell Facility Services");
  await reply.getByRole("button", { name: "Save reply" }).click();

  // The written reply joins the plan; its warnings must be confirmed first.
  const written = page.getByRole("article", { name: "Reply to Maren" });
  await expect(written.getByText("Written by you")).toBeVisible();
  await expect(written.getByText("mentions a price, currency or percentage")).toBeVisible();
  await page.getByRole("checkbox", { name: "Include: Create a follow-up task" }).uncheck();
  const approve = page.getByRole("button", { name: "Approve & let LeadOps handle it" });
  await expect(approve).toBeDisabled();
  await written.getByRole("checkbox", { name: /checked these points/ }).check();
  await expect(page.getByText("LeadOps will add Maren to Salesforce and save the reply to your Gmail drafts.")).toBeVisible();
  await approve.click();

  const done = page.locator("section", { has: page.getByRole("heading", { name: "Done so far" }) });
  await expect(done.locator(".outcome__title")).toHaveText(["Lead added to Salesforce", "Customer response saved to Gmail drafts"]);
  // The task left out was not approved: it still waits for a decision.
  await expect(page.getByRole("heading", { level: 3, name: "Create a follow-up task" })).toBeVisible();
  await expect(page.getByText("Follow-up task created")).toHaveCount(0);
  const id = "18c2f0a9b7d3e1f6";
  expect(changes.slice(0, 1)).toEqual([`POST /api/enquiries/${id}/reply/compose`]);
  expect(changes.slice(1, 3).every((change) => /^POST \/api\/actions\/\d+\/(approve|execute)$/.test(change))).toBe(true);
  expect(changes.slice(3)).toEqual([`POST /api/enquiries/${id}/reply/save`]);
  expect(errors).toEqual([]);
});
