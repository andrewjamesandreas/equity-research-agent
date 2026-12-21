import { expect, test } from "@playwright/test";
import type { APIRequestContext, Page } from "@playwright/test";
import { apiURL, baseURL } from "./server-config";

async function signIn(page: Page, request: APIRequestContext) {
  const response = await request.post(`${apiURL}/__test/provision`, {
    data: { require_password_change: false, allowance: 3 },
  });
  const credentials = await response.json();
  await page.goto("/sign-in");
  await page.getByLabel("Username", { exact: true }).fill(credentials.username);
  await page.getByLabel("Password", { exact: true }).fill(credentials.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Your research desk." }),
  ).toBeVisible();
  // History has loaded before tests hold or replace its later reads.
  await expect(
    page.getByRole("heading", { name: "Your research starts here." }),
  ).toBeVisible();
  await page
    .getByRole("link", { name: "Customise questions", exact: true })
    .click();
  await expect(page).toHaveURL(`${baseURL}/workspace/custom`);
  await expect(
    page.getByRole("heading", { level: 1, name: "Custom research" }),
  ).toBeVisible();
  await expect(page.getByLabel("Question 1", { exact: true })).toBeVisible();
  return credentials;
}

test("custom editor loads real defaults, edits/adds/removes/resets and saves questions/counts through the shared lifecycle", async ({
  page,
  request,
}) => {
  await signIn(page, request);
  const form = page.getByRole("form", { name: "Custom research", exact: true });
  await expect(form.getByRole("textbox", { name: /^Question / })).toHaveCount(
    104,
  );
  const original = await page
    .getByLabel("Question 1", { exact: true })
    .inputValue();
  await page
    .getByLabel("Question 1", { exact: true })
    .fill("A discarded draft question?");
  await expect(
    form.getByRole("listitem").first().getByText("Edited", { exact: true }),
  ).toBeVisible();
  await expect(
    form.getByText("1 question edited", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Reset to defaults", exact: true })
    .click();
  await expect(page.getByLabel("Question 1", { exact: true })).toHaveValue(
    original,
  );
  await expect(form.getByText("Edited", { exact: true })).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Add question", exact: true }),
  ).toBeDisabled();
  await page
    .getByRole("button", { name: "Remove question 104", exact: true })
    .click();
  await page.getByRole("button", { name: "Add question", exact: true }).click();
  await page
    .getByLabel("Question 104", { exact: true })
    .fill("What are the latest material events?");
  await page
    .getByLabel("Question 1", { exact: true })
    .fill("How concentrated are revenues?");
  await page.getByRole("button", { name: "More annual reports" }).click();
  await expect(page.getByLabel("Annual reports count")).toHaveValue("2");
  await page.getByLabel("Quarterly reports count").fill("1");
  await page.getByLabel("Current events count").fill("3");
  await form.getByLabel("Company ticker", { exact: true }).fill("AAPL");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(form).toBeVisible();
  await page
    .getByRole("button", { name: "Generate custom memo", exact: true })
    .click();
  await expect(page).toHaveURL(/\/workspace\/jobs\/[0-9a-f-]+$/);
  const jobId = page.url().split("/").at(-1)!;
  const saved = await (
    await request.get(`${apiURL}/__test/configuration/${jobId}`)
  ).json();
  const questions = saved.execution_settings.question_set.questions;
  expect(questions).toHaveLength(104);
  expect(questions[0].research_question).toBe("How concentrated are revenues?");
  expect(questions[0].answer_guidance).toBeNull();
  expect(questions[0].queries[0].query).toBe("How concentrated are revenues?");
  expect(questions[0].queries[0].filters.form_type).toBeNull();
  expect(questions[103].queries[0].query).toBe(
    "What are the latest material events?",
  );
  expect(saved.execution_settings.latest_filings.per_form).toEqual({
    "10-K": 2,
    "10-Q": 1,
    "8-K": 3,
  });
  await request.post(`${apiURL}/__test/job-state`, {
    data: { job_id: jobId, status: "failed" },
  });
  await page.getByRole("button", { name: "Check status now" }).click();
  await expect(
    page.getByRole("heading", {
      name: "This research could not be completed.",
    }),
  ).toBeVisible();
  const retry = page.getByRole("button", {
    name: "Try again — use 1 allowance",
  });
  await page.route(
    "**/analyze?wait=false",
    (route) =>
      route.fulfill({
        status: 409,
        headers: {
          "Research-Rejection-Reason": "submission_identity_conflict",
        },
        json: { detail: "Submission identity was used for different input" },
      }),
    { times: 1 },
  );
  await retry.click();
  await expect(page.getByRole("alert")).toContainText(
    "Check your research history",
  );
  await expect(
    page.getByRole("link", { name: "Reload defaults in custom research" }),
  ).toHaveCount(0);
  await retry.click();
  await expect.poll(() => page.url().split("/").at(-1)).not.toBe(jobId);
  const retried = await (
    await request.get(
      `${apiURL}/__test/configuration/${page.url().split("/").at(-1)}`,
    )
  ).json();
  expect(retried).toEqual(saved);
});

test("lost custom acceptance recovers the original input after refresh and charges once", async ({
  page,
  request,
}) => {
  const credentials = await signIn(page, request);
  const form = page.getByRole("form", { name: "Custom research" });
  await page
    .getByLabel("Question 1", { exact: true })
    .fill("An immutable interrupted question?");
  await form.getByLabel("Company ticker", { exact: true }).fill("MSFT");
  let intercepted = false;
  let acceptedResponseDropped = () => {};
  const dropped = new Promise<void>((resolve) => {
    acceptedResponseDropped = resolve;
  });
  await page.route("**/analyze?wait=false", async (route) => {
    if (!intercepted) {
      intercepted = true;
      const response = await route.fetch();
      expect(response.ok()).toBeTruthy();
      await route.abort("connectionfailed");
      acceptedResponseDropped();
    } else await route.continue();
  });
  await page
    .getByRole("button", { name: "Generate custom memo", exact: true })
    .click();
  await dropped;
  await expect(
    page.getByRole("heading", { name: "Confirm your previous request." }),
  ).toBeVisible();
  const retained = await page.evaluate(
    (owner) => localStorage.getItem(`research-desk:unresolved:${owner}`),
    credentials.id,
  );
  expect(JSON.parse(retained!).input.customResearchJson).toContain(
    "An immutable interrupted question?",
  );
  await page.reload();
  await expect(
    page.getByRole("link", { name: /Open accepted MSFT research/ }),
  ).toBeVisible();
  await page.getByRole("link", { name: "← Workspace", exact: true }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "memos left" }),
  ).toHaveText(/^2 of \d+ memos left$/);
  await expect(
    page.getByRole("link", { name: "MSFT", exact: true }),
  ).toHaveCount(1);
});

test("changed defaults explain rejection and reload before resubmission; historical custom failure never silently uses defaults", async ({
  page,
  request,
}) => {
  const credentials = await signIn(page, request);
  const form = page.getByRole("form", { name: "Custom research" });
  await form.getByLabel("Company ticker", { exact: true }).fill("GOOG");
  const generate = form.getByRole("button", { name: "Generate custom memo" });
  const reload = form.getByRole("button", { name: "Reload current defaults" });
  const staleDetail =
    "Research defaults changed. Reload defaults and review your questions before submitting. No allowance was used.";
  await page.route(
    "**/analyze?wait=false",
    (route) => route.fulfill({ status: 409, json: { detail: staleDetail } }),
    { times: 1 },
  );
  await generate.click();
  await expect(form.getByRole("alert")).toContainText("request was rejected");
  await expect(reload).toHaveCount(0);
  await expect(generate).toBeEnabled();

  const identities: string[] = [];
  await page.route(
    "**/analyze?wait=false",
    (route) => {
      identities.push(route.request().headers()["idempotency-key"] ?? "");
      return route.abort("failed");
    },
    { times: 1 },
  );
  await generate.click();
  await expect(page.getByRole("alert")).toContainText(
    "response was interrupted",
  );
  await page.route(
    "**/analyze?wait=false",
    (route) => {
      identities.push(route.request().headers()["idempotency-key"] ?? "");
      return route.fulfill({
        status: 409,
        headers: {
          "Research-Rejection-Reason": "submission_identity_conflict",
        },
        json: { detail: "Submission identity was used for different input" },
      });
    },
    { times: 1 },
  );
  await page.getByRole("button", { name: "Retry original request" }).click();
  await expect(
    page.getByRole("alert").filter({ hasText: "Check your research history" }),
  ).toBeVisible();
  expect(identities[0]).toBeTruthy();
  expect(identities[0]).toBe(identities[1]);
  await expect(reload).toHaveCount(0);
  await expect(generate).toBeEnabled();

  const replay = page.getByRole("button", { name: "Retry original request" });
  await page.route("**/analyze?wait=false", (route) => route.abort("failed"), {
    times: 1,
  });
  await generate.click();
  await expect(replay).toBeEnabled();
  // The interrupted input can predate the defaults displayed by the open editor.
  await page.evaluate((owner) => {
    const key = `research-desk:unresolved:${owner}`;
    const raw = localStorage.getItem(key);
    if (!raw) throw new Error("Missing saved submission");
    const pending = JSON.parse(raw);
    const original = JSON.parse(pending.input.customResearchJson);
    original.baseline_version = "0".repeat(64);
    pending.input.customResearchJson = JSON.stringify(original);
    localStorage.setItem(key, JSON.stringify(pending));
  }, credentials.id);
  await replay.click();
  await expect(page.getByRole("alert")).toContainText(
    "Research defaults changed",
  );
  await expect(reload).toHaveCount(0);
  await expect(generate).toBeEnabled();

  await page.route("**/analyze?wait=false", (route) => route.abort("failed"), {
    times: 1,
  });
  await generate.click();
  await expect(replay).toBeEnabled();
  await page.route(
    "**/analyze?wait=false",
    (route) =>
      route.fulfill({
        status: 409,
        headers: { "Research-Rejection-Reason": "stale_defaults" },
        json: { detail: staleDetail },
      }),
    { times: 1 },
  );
  await replay.click();
  await expect(reload).toBeEnabled();
  await expect(generate).toBeDisabled();
  await reload.click();
  await expect(generate).toBeEnabled();
  await generate.click();
  await expect(page).toHaveURL(/\/workspace\/jobs\/[0-9a-f-]+$/);
  const jobId = page.url().split("/").at(-1)!;
  await page.evaluate(
    ({ owner }) => localStorage.removeItem(`research-desk:retry:${owner}`),
    { owner: credentials.id, job: jobId },
  );
  await request.post(`${apiURL}/__test/job-state`, {
    data: { job_id: jobId, status: "failed" },
  });
  await page.reload();
  await expect(
    page.getByRole("link", { name: "Open custom research", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Try again — use 1 allowance" }),
  ).toHaveCount(0);
  await page
    .getByRole("link", { name: "Open custom research", exact: true })
    .click();
  await expect(page).toHaveURL(`${baseURL}/workspace/custom?ticker=GOOG`);
  await expect(
    page
      .getByRole("form", { name: "Custom research" })
      .getByLabel("Company ticker", { exact: true }),
  ).toHaveValue("GOOG");
});

test("optional retry-cache quota failure cannot retain an accepted pending identity or block fresh research", async ({
  page,
  request,
}) => {
  const credentials = await signIn(page, request);
  await page.evaluate(() => {
    const write = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (key.startsWith("research-desk:retry:"))
        throw new DOMException("Optional cache full", "QuotaExceededError");
      return write.call(this, key, value);
    };
  });
  await page
    .getByRole("form", { name: "Custom research" })
    .getByLabel("Company ticker", { exact: true })
    .fill("AAPL");
  await page
    .getByRole("button", { name: "Generate custom memo", exact: true })
    .click();
  await expect(page).toHaveURL(/\/workspace\/jobs\/[0-9a-f-]+$/);
  expect(
    await page.evaluate(
      (owner) => localStorage.getItem(`research-desk:unresolved:${owner}`),
      credentials.id,
    ),
  ).toBeNull();
  await page.getByRole("link", { name: "← All research", exact: true }).click();
  await page.getByLabel("Company ticker", { exact: true }).fill("MSFT");
  await page
    .getByRole("button", { name: "Generate memo", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "MSFT", exact: true }),
  ).toBeVisible();
});

test("required pending storage evicts only optional retry copies under quota pressure", async ({
  page,
  request,
}) => {
  const credentials = await signIn(page, request);
  await page.getByRole("link", { name: "← Workspace", exact: true }).click();
  await page.evaluate(() => {
    localStorage.setItem("research-desk:retry:old-owner", "optional old input");
    localStorage.setItem("research-desk:unresolved:other-owner", "must remain");
    const write = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (
        key.startsWith("research-desk:unresolved:") &&
        localStorage.getItem("research-desk:retry:old-owner")
      )
        throw new DOMException("Quota full", "QuotaExceededError");
      return write.call(this, key, value);
    };
  });
  await page.getByLabel("Company ticker", { exact: true }).fill("AAPL");
  await page
    .getByRole("button", { name: "Generate memo", exact: true })
    .click();
  await expect(page).toHaveURL(/\/workspace\/jobs\/[0-9a-f-]+$/);
  const storage = await page.evaluate(
    (owner) => ({
      optional: localStorage.getItem("research-desk:retry:old-owner"),
      other: localStorage.getItem("research-desk:unresolved:other-owner"),
      own: localStorage.getItem(`research-desk:unresolved:${owner}`),
    }),
    credentials.id,
  );
  expect(storage).toEqual({ optional: null, other: "must remain", own: null });
});

test("an immediately failed custom acknowledgement keeps its origin when retry storage fails and history is delayed", async ({
  page,
  request,
}) => {
  await signIn(page, request);
  let releaseHistory = () => {};
  const heldHistory = new Promise<void>((resolve) => {
    releaseHistory = resolve;
  });
  const submitted: string[] = [];
  await page.route(`${baseURL}/research-jobs`, async (route) => {
    await heldHistory;
    await route.continue();
  });
  await page.route("**/analyze?wait=false", async (route) => {
    submitted.push(route.request().postData() ?? "");
    const response = await route.fetch();
    const accepted = await response.json();
    await request.post(`${apiURL}/__test/job-state`, {
      data: { job_id: accepted.research_job_id, status: "failed" },
    });
    await route.fulfill({ response, json: { ...accepted, status: "failed" } });
  });
  await page.evaluate(() => {
    const write = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (key.startsWith("research-desk:retry:"))
        throw new DOMException("Optional cache full", "QuotaExceededError");
      return write.call(this, key, value);
    };
  });
  try {
    await page
      .getByRole("form", { name: "Custom research" })
      .getByLabel("Company ticker", { exact: true })
      .fill("AAPL");
    await page
      .getByRole("button", { name: "Generate custom memo", exact: true })
      .click();
    await expect(
      page.getByRole("heading", {
        name: "This research could not be completed.",
      }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Try again — use 1 allowance" }),
    ).toHaveCount(0);
    await expect(
      page.getByRole("link", { name: "Open custom research", exact: true }),
    ).toBeVisible();
    expect(submitted).toHaveLength(1);
    expect(submitted[0]).toContain('name="custom_research"');
  } finally {
    releaseHistory();
    await page.unroute(`${baseURL}/research-jobs`);
  }
});
