import { expect, test } from "@playwright/test";

// One enquiry from first visit to its whole plan carried out with one approval: the new
// lead, the follow-up task and the reply saved as a Gmail draft, then the record of it.
test("a reviewer approves the whole plan once and sees only what was done", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });
  const changes: string[] = [];
  page.on("request", (request) => {
    if (request.method() !== "GET") changes.push(`${request.method()} ${new URL(request.url()).pathname}`);
  });

  // First visit: the one-time name setup, then the Overview.
  await page.goto("/");
  await page.getByLabel("What should we call you?").fill("Maria Holm");
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Maria.");
  await expect(page.getByText("are awaiting your approval.")).toBeVisible();

  // Open the enquiry: every proposal is shown upfront, the reply as a readable email.
  await page.getByRole("link", { name: /Ingrid Holm/ }).first().click();
  await expect(page).toHaveURL(/\/enquiries\/18c2f0a9b7d3e1f4$/);
  await expect(page.getByRole("heading", { level: 2, name: "LeadOps is ready to" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 3, name: "Add Ingrid to Salesforce" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 3, name: "Create a follow-up task" })).toBeVisible();
  const reply = page.getByRole("article", { name: "Reply to Ingrid" });
  const preview = reply.getByRole("group", { name: "Email preview" });
  await expect(preview.getByText("ingrid@nordvik-logistics.example")).toBeVisible();
  await expect(preview.getByText("Re: Quote request")).toBeVisible();
  await expect(preview.getByText(/could you tell us roughly how large the office is/)).toBeVisible();
  await expect(reply.getByText(/also wrote a different email address/)).toBeVisible();
  // The demonstration says what is simulated and never presents its example as AI output.
  await expect(page.getByRole("note")).toContainText("Gmail, Salesforce and the AI are simulated.");
  await expect(preview.getByText("Hand-written demo example standing in for the AI, checked by LeadOps")).toBeVisible();
  await expect(reply.getByRole("textbox")).toHaveCount(0);
  await expect(page.getByText("Nothing has been changed yet. No email is sent: you review and send the reply from Gmail.")).toBeVisible();
  await page.getByText("View exactly what LeadOps will change").click();
  await expect(page.getByText("ingrid.holm@nordvik.example").first()).toBeVisible();
  await expect(page.getByRole("button", { name: /send/i })).toHaveCount(0);

  // One click approves and carries out all three proposals, each by its exact version.
  await page.getByRole("button", { name: "Approve & let LeadOps handle it" }).click();
  const done = page.locator("section", { has: page.getByRole("heading", { name: "What LeadOps did" }) });
  await expect(done.locator(".outcome__title")).toHaveText([
    "Lead added to Salesforce",
    "Follow-up task created",
    "Customer response saved to Gmail drafts",
  ]);
  await expect(done.getByRole("link", { name: "Open Gmail drafts" })).toHaveAttribute("href", "https://mail.google.com/mail/#drafts");
  await expect(page.getByRole("button", { name: /^Approve/ })).toHaveCount(0);
  expect(changes).toEqual([
    "POST /api/enquiries/18c2f0a9b7d3e1f4/plan/run",
    "POST /api/enquiries/18c2f0a9b7d3e1f4/reply/save",
  ]);

  // The enquiry's own history keeps the detailed audit events.
  await page.getByText("History", { exact: true }).click();
  const history = page.locator("details", { has: page.getByText("History", { exact: true }) });
  await expect(history.getByText("The new lead was added to Salesforce")).toBeVisible();
  await expect(history.getByText("The follow-up task was added to Salesforce")).toBeVisible();
  await expect(history.getByText("The reply was saved as a Gmail draft (not sent)")).toBeVisible();
  await expect(history.getByText("maria.holm approved the new lead")).toBeVisible();

  // The Activity view lists the same work under the customer's name.
  await page.getByRole("link", { name: "Activity", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Activity" })).toBeVisible();
  const today = page.locator("section", { has: page.getByRole("heading", { name: "Today" }) });
  const outcome = today.locator(".activity-list > li").first();
  await expect(outcome).toContainText("Ingrid Holm");
  await expect(outcome).toContainText("Approved by maria.holm");

  // Back to the enquiry from its name: it is done.
  await today.getByRole("link", { name: "Ingrid Holm" }).first().click();
  await expect(page).toHaveURL(/\/enquiries\/18c2f0a9b7d3e1f4$/);
  await expect(page.getByRole("heading", { name: "What LeadOps did" })).toBeVisible();

  expect(changes).toHaveLength(2);
  expect(errors).toEqual([]);
});
