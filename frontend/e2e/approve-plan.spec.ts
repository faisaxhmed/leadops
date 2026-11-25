import { expect, test } from "@playwright/test";

// One enquiry from first visit to both Salesforce changes made, then the record of it.
test("a reviewer approves the plan once and sees it recorded", async ({ page }) => {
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
  await expect(page.getByText("is awaiting your approval.")).toBeVisible();

  // Open the enquiry and check what will be added before approving.
  await page.getByRole("link", { name: /Ingrid Holm/ }).first().click();
  await expect(page).toHaveURL(/\/enquiries\/18c2f0a9b7d3e1f4$/);
  await expect(page.getByText("No Salesforce changes have been made.")).toBeVisible();
  await page.getByText("View exactly what LeadOps will change").click();
  await expect(page.getByText("ingrid.holm@nordvik.example").first()).toBeVisible();

  // One click approves and carries out both steps.
  await page.getByRole("button", { name: "Approve & let LeadOps handle it" }).click();
  await expect(page.getByText("Added to Salesforce", { exact: true })).toHaveCount(2);
  expect(changes).toEqual(["POST /api/enquiries/18c2f0a9b7d3e1f4/plan/run"]);

  // The enquiry's own history.
  await page.getByText("History", { exact: true }).click();
  const history = page.locator("details", { has: page.getByText("History", { exact: true }) });
  await expect(history.getByText("The new lead was added to Salesforce")).toBeVisible();
  await expect(history.getByText("The follow-up task was added to Salesforce")).toBeVisible();
  await expect(history.getByText("maria.holm approved the new lead")).toBeVisible();

  // The Activity view lists the same work under the customer's name.
  await page.getByRole("link", { name: "Activity", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Activity" })).toBeVisible();
  const today = page.locator("section", { has: page.getByRole("heading", { name: "Today" }) });
  const rows = today.locator(".activity-list > li");
  await expect(rows).toHaveCount(2);
  const outcome = rows.nth(0);
  await expect(outcome).toContainText("Ingrid Holm · Lead and follow-up task added to Salesforce");
  await expect(outcome).toContainText("Approved by maria.holm");
  await expect(outcome.getByText("maria.holm approved the follow-up task")).toBeHidden();
  await outcome.getByText("View 6 related events").click();
  await expect(outcome.getByText("maria.holm approved the follow-up task")).toBeVisible();
  await expect(outcome.getByText("The follow-up task was added to Salesforce")).toBeVisible();
  await expect(rows.nth(1)).toContainText("Ingrid Holm · Enquiry processed · 2 changes proposed");
  await expect(rows.nth(1)).toContainText("View 2 related events");

  // Back to the enquiry from its name: it is done.
  await today.getByRole("link", { name: "Ingrid Holm" }).first().click();
  await expect(page).toHaveURL(/\/enquiries\/18c2f0a9b7d3e1f4$/);
  await expect(page.getByText("Added to Salesforce", { exact: true })).toHaveCount(2);

  expect(changes).toEqual(["POST /api/enquiries/18c2f0a9b7d3e1f4/plan/run"]);
  expect(errors).toEqual([]);
});
