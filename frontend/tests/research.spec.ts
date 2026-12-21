import { expect, test } from "@playwright/test";
import type { APIRequestContext, Page } from "@playwright/test";
import { apiURL, baseURL } from "./server-config";

async function account(request: APIRequestContext, limit = 2) {
  const response = await request.post(`${apiURL}/__test/provision`, {
    data: { require_password_change: false, allowance: limit },
  });
  expect(response.ok()).toBeTruthy();
  const value: unknown = await response.json();
  if (
    typeof value !== "object" ||
    value === null ||
    !("id" in value) ||
    typeof value.id !== "string" ||
    !("username" in value) ||
    typeof value.username !== "string" ||
    !("password" in value) ||
    typeof value.password !== "string"
  )
    throw new Error("Invalid credentials fixture");
  return { id: value.id, username: value.username, password: value.password };
}
async function login(
  page: Page,
  credentials: Awaited<ReturnType<typeof account>>,
) {
  await page.goto("/sign-in");
  await page.getByLabel("Username", { exact: true }).fill(credentials.username);
  await page.getByLabel("Password", { exact: true }).fill(credentials.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Your research desk." }),
  ).toBeVisible();
}
async function generate(page: Page, ticker = "AAPL") {
  await page.getByLabel("Company ticker").fill(ticker);
  await page
    .getByRole("button", { name: "Generate memo", exact: true })
    .click();
  await expect(page).toHaveURL(/\/workspace\/jobs\/[0-9a-f-]+$/);
  return page.url().split("/").at(-1)!;
}
async function outcome(
  request: APIRequestContext,
  jobId: string,
  status: string,
) {
  expect(
    (
      await request.post(`${apiURL}/__test/job-state`, {
        data: { job_id: jobId, status },
      })
    ).ok(),
  ).toBeTruthy();
}

test("history preserves known outcomes and opens an unfamiliar status without mutation actions", async ({
  page,
}) => {
  const jobId = "e6434f8b-bfdb-4d3d-8651-edd39f5776f4";
  const unfamiliarJobId = "e6434f8b-bfdb-4d3d-8651-edd39f5776f5";
  const filingFailureId = "e6434f8b-bfdb-4d3d-8651-edd39f5776f6";
  const filingFailure =
    "Filing preparation failed. SEC filing 0001664703-26-000001 could not be prepared for search under sec-structured/v26. Question searches did not run.";
  const message =
    "Filings were found, but the research questions yielded no citable evidence for a memo.";
  await page.route("**/auth/session", (route) =>
    route.fulfill({
      json: {
        id: "insufficient-evidence-owner",
        username: "reader",
        email: "reader@example.test",
        must_change_password: false,
      },
    }),
  );
  await page.route("**/research-allowance", (route) =>
    route.fulfill({
      json: { run_limit: 1, runs_consumed: 1, remaining: 0 },
    }),
  );
  await page.route("**/research-jobs", (route) =>
    route.fulfill({
      json: [
        {
          research_job_id: jobId,
          ticker: "AAPL",
          status: "insufficient_evidence",
          last_updated: "2026-11-28T12:00:00Z",
          message,
        },
        {
          research_job_id: filingFailureId,
          ticker: "BE",
          status: "failed",
          last_updated: "2026-11-28T12:00:00Z",
          message: filingFailure,
        },
        {
          research_job_id: unfamiliarJobId,
          ticker: "MSFT",
          status: "future_status",
          last_updated: "2026-11-28T11:00:00Z",
          memo_recovery: {
            status: "interrupted",
            reason: "memo_start_failed",
          },
        },
      ],
    }),
  );
  const memoReads: string[] = [];
  await page.route(`**/research-jobs/${jobId}/memo`, (route) => {
    memoReads.push(route.request().url());
    return route.fulfill({ status: 404, json: { detail: "No memo" } });
  });
  for (const id of [unfamiliarJobId, filingFailureId])
    await page.route(`**/research-jobs/${id}/memo`, (route) =>
      route.fulfill({ status: 404, json: { detail: "No memo" } }),
    );

  await page.goto("/workspace");
  const summary = page.getByRole("definition");
  await expect(summary).toHaveText(["0", "0", "2", "0 of 1"]);
  const failedRow = page.getByRole("row").filter({ hasText: filingFailure });
  await expect(failedRow).toContainText("Failed");
  await expect(
    failedRow.getByRole("link", { name: "Retry BE", exact: true }),
  ).toHaveAttribute("href", `/workspace/jobs/${filingFailureId}`);
  await failedRow.getByRole("link", { name: "BE", exact: true }).click();
  await expect(page.getByText(filingFailure)).toBeVisible();
  await page.getByRole("link", { name: "All research" }).click();
  const unfamiliarRow = page.getByRole("row").filter({ hasText: "MSFT" });
  await expect(unfamiliarRow).toContainText("Status unavailable");
  await unfamiliarRow.getByRole("link", { name: "MSFT", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Memo unavailable." }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", {
      name: /Resume memo|Try again — use 1 allowance/,
    }),
  ).toHaveCount(0);
  await page.getByRole("link", { name: "All research" }).click();

  const row = page.getByRole("row").filter({ hasText: "AAPL" });
  await expect(row).toContainText("Insufficient evidence");
  await expect(row).toContainText(message);
  await expect(row.getByRole("link", { name: "Open memo" })).toHaveCount(0);
  await row.getByRole("link", { name: "AAPL", exact: true }).click();

  await expect(
    page.getByRole("heading", { name: "Insufficient evidence" }),
  ).toBeVisible();
  await expect(page.getByText(message)).toBeVisible();
  await expect(page.getByRole("button", { name: "Resume memo" })).toHaveCount(
    0,
  );
  await expect(page.getByRole("link", { name: "Open memo" })).toHaveCount(0);
  expect(memoReads).toEqual([]);
});

test("resume an interrupted memo on the same page after using the allowance", async ({
  page,
  request,
}) => {
  const credentials = await account(request, 1);
  await login(page, credentials);
  const jobId = await generate(page);
  await outcome(request, jobId, "running");
  const jobUrl = page.url();
  const resumePath = `**/research-jobs/${jobId}/memo/resume`;
  let resumes = 0;
  let newSubmissions = 0;
  await page.route("**/analyze?wait=false", async (route) => {
    newSubmissions += 1;
    await route.continue();
  });
  await page.route("**/research-jobs", async (route) => {
    const response = await route.fetch();
    const jobs = await response.json();
    for (const job of jobs) {
      if (job.research_job_id === jobId && job.status === "running") {
        job.memo_recovery = {
          status: "interrupted",
          reason: "memo_start_failed",
        };
      }
    }
    await route.fulfill({ response, json: jobs });
  });
  await page.route(resumePath, async (route) => {
    resumes += 1;
    expect(route.request().method()).toBe("POST");
    expect(route.request().postData()).toBeNull();
    await outcome(request, jobId, "completed");
    await route.fulfill({ status: 202, json: { research_job_id: jobId } });
  });

  await page.reload();
  await expect(page.getByText("Interrupted", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Resume memo" })).toBeEnabled();
  await page.getByRole("link", { name: "All research" }).click();
  const historyRow = page.getByRole("row").filter({ hasText: "AAPL" });
  await expect(historyRow).toContainText("Interrupted");
  await historyRow.getByRole("link", { name: "AAPL", exact: true }).click();
  expect(resumes).toBe(0);
  await page.getByRole("button", { name: "Resume memo" }).click();

  await expect(page.getByRole("table")).toContainText("Revenue");
  await expect(page).toHaveURL(jobUrl);
  expect(resumes).toBe(1);
  expect(newSubmissions).toBe(0);
  await page.getByRole("link", { name: "All research" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "memos left" }),
  ).toHaveText(/^0 of \d+ memos left$/);
});

test("default research spends once, follows status, and reads saved Markdown, assumptions and ordered backlog", async ({
  page,
  request,
}) => {
  const credentials = await account(request);
  await login(page, credentials);
  await expect(
    page.getByRole("status").filter({ hasText: "memos left" }),
  ).toHaveText(/^2 of \d+ memos left$/);
  let submissions = 0;
  page.on("request", (entry) => {
    if (entry.method() === "POST" && entry.url().includes("/analyze"))
      submissions += 1;
  });
  const jobId = await generate(page);
  await expect(
    page.getByRole("heading", { name: "Your research is in the queue." }),
  ).toBeVisible();
  await expect(
    page.getByRole("link", { name: /^Questions(?: \d+)?$/ }),
  ).toHaveCount(0);
  await outcome(request, jobId, "running");
  await page.getByRole("button", { name: "Check status now" }).click();
  await expect(
    page.getByRole("heading", { name: "Following the evidence." }),
  ).toBeVisible();
  await page.goto("/workspace");
  await expect(
    page.getByRole("status").filter({ hasText: "memos left" }),
  ).toHaveText(/^1 of \d+ memos left$/);
  await expect(page.getByRole("banner")).toContainText(/1 of \d+ memos left/);
  await outcome(request, jobId, "completed");
  await page.getByRole("link", { name: "AAPL", exact: true }).click();
  await expect(page.getByRole("table")).toContainText("Revenue");
  await expect(
    page.getByRole("heading", { name: "Assumptions", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("Normalised margins remain stable.", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Ranked Research Backlog" }),
  ).toBeVisible();
  await expect(page.locator(".backlog-list > li").first()).toContainText(
    "How durable is demand?",
  );
  await expect(
    page.locator(".memo-viewer script, .memo-viewer img"),
  ).toHaveCount(0);
  expect(await page.evaluate(() => "memoInjected" in window)).toBeFalsy();
  await expect(
    page.getByText("[[passage:11111111-1111-4111-8111-111111111111]]", {
      exact: false,
    }),
  ).toBeVisible();
  await page.screenshot({
    path: "test-results/memo-desktop.png",
    fullPage: true,
    animations: "disabled",
  });
  await page.reload();
  await expect(page.getByRole("table")).toContainText("Revenue");
  expect(submissions).toBe(1);
  const allowance = await page.request.get(`${baseURL}/research-allowance`);
  expect(await allowance.json()).toMatchObject({
    remaining: 1,
    runs_consumed: 1,
  });
});

test("slow status reads coalesce across poll intervals and eventually show completion", async ({
  page,
  request,
}) => {
  const credentials = await account(request);
  await login(page, credentials);
  const jobId = await generate(page);
  await expect(
    page.getByRole("heading", { name: "Your research is in the queue." }),
  ).toBeVisible();
  await outcome(request, jobId, "completed");
  const reads = { jobs: 0, allowance: 0 };
  await page.route("**/research-jobs", async (route) => {
    reads.jobs += 1;
    const response = await route.fetch();
    await new Promise((resolve) => setTimeout(resolve, 6500));
    await route.fulfill({ response });
  });
  await page.route("**/research-allowance", async (route) => {
    reads.allowance += 1;
    const response = await route.fetch();
    await new Promise((resolve) => setTimeout(resolve, 6500));
    await route.fulfill({ response });
  });
  await page.getByRole("button", { name: "Check status now" }).click();
  await expect(page.getByRole("table")).toBeVisible({ timeout: 15_000 });
  expect(reads).toEqual({ jobs: 1, allowance: 1 });
});

test("same-owner reauthentication starts fresh reads while pre-expiry reads are still delayed", async ({
  page,
  request,
}) => {
  const credentials = await account(request);
  await login(page, credentials);
  await expect(
    page.getByRole("button", { name: "Generate memo", exact: true }),
  ).toBeEnabled();
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  const reads = { jobs: 0, allowance: 0 };
  for (const [path, key] of [
    ["research-jobs", "jobs"],
    ["research-allowance", "allowance"],
  ] as const) {
    await page.route(`**/${path}`, async (route) => {
      reads[key] += 1;
      const first = reads[key] === 1;
      const response = await route.fetch();
      if (first) await held;
      await route.fulfill({ response });
    });
  }
  try {
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect.poll(() => reads.jobs).toBe(1);
    await expect.poll(() => reads.allowance).toBe(1);
    await request.post(`${apiURL}/__test/expire-sessions`, {
      data: { user_id: credentials.id },
    });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page).toHaveURL(/\/sign-in$/);
    // Stay in the same document: the previous provider's reads remain in flight.
    await page
      .getByLabel("Username", { exact: true })
      .fill(credentials.username);
    await page
      .getByLabel("Password", { exact: true })
      .fill(credentials.password);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(
      page.getByRole("button", { name: "Generate memo", exact: true }),
    ).toBeEnabled();
    expect(reads.jobs).toBeGreaterThan(1);
    expect(reads.allowance).toBeGreaterThan(1);
  } finally {
    release();
    await page.unrouteAll({ behavior: "wait" });
  }
});

test("an old account's delayed submission cannot block or populate a different account", async ({
  page,
  request,
}) => {
  const first = await account(request);
  const other = await account(request);
  await login(page, first);
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let oldStarted = false;
  await page.route("**/analyze?wait=false", async (route) => {
    if (oldStarted) {
      await route.continue();
      return;
    }
    oldStarted = true;
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  });
  try {
    await page.getByLabel("Company ticker").fill("AAPL");
    await page
      .getByRole("button", { name: "Generate memo", exact: true })
      .click();
    await expect.poll(() => oldStarted).toBeTruthy();
    await page.getByRole("button", { name: "Sign out" }).click();
    await page.getByLabel("Username", { exact: true }).fill(other.username);
    await page.getByLabel("Password", { exact: true }).fill(other.password);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(
      page.getByRole("button", { name: "Generate memo", exact: true }),
    ).toBeEnabled();
    await generate(page, "MSFT");
    await expect(
      page.getByRole("heading", { name: "MSFT", exact: true }),
    ).toBeVisible();
    release();
    await page.unrouteAll({ behavior: "wait" });
    await expect(
      page.getByRole("heading", { name: "MSFT", exact: true }),
    ).toBeVisible();
    expect(
      await (await page.request.get(`${baseURL}/research-jobs`)).json(),
    ).toHaveLength(1);
  } finally {
    release();
    await page.unrouteAll({ behavior: "wait" });
  }
});

test("accepted failure remains charged and explicit Try again creates a fresh identity", async ({
  page,
  request,
}) => {
  const credentials = await account(request);
  await login(page, credentials);
  const identities: string[] = [];
  page.on("request", (entry) => {
    if (entry.method() === "POST" && entry.url().includes("/analyze"))
      identities.push(entry.headers()["idempotency-key"] ?? "");
  });
  const first = await generate(page);
  await outcome(request, first, "failed");
  await page.getByRole("button", { name: "Check status now" }).click();
  await expect(
    page.getByRole("heading", {
      name: "This research could not be completed.",
    }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Try again — use 1 allowance" })
    .click();
  await expect(page).not.toHaveURL(new RegExp(first));
  const second = page.url().split("/").at(-1)!;
  expect(identities).toHaveLength(2);
  expect(identities[0]).not.toBe(identities[1]);
  await outcome(request, second, "failed");
  await page.getByRole("button", { name: "Check status now" }).click();
  await expect(
    page.getByRole("button", { name: "Try again — use 1 allowance" }),
  ).toBeDisabled();
  expect(
    await (await page.request.get(`${baseURL}/research-allowance`)).json(),
  ).toMatchObject({ remaining: 0, runs_consumed: 2 });
});

test("lost accepted response survives reload, expiry, another account and same-owner reauthentication", async ({
  page,
  request,
}) => {
  const first = await account(request, 1);
  const other = await account(request, 1);
  await login(page, first);
  await page.route("**/analyze?wait=false", async (route) => {
    await route.fetch();
    await route.abort("failed");
  });
  await page.getByLabel("Company ticker").fill("AAPL");
  await page
    .getByRole("button", { name: "Generate memo", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Confirm your previous request." }),
  ).toBeVisible();
  await expect(page.getByRole("alert")).toContainText(
    "response was interrupted",
  );
  await request.post(`${apiURL}/__test/expire-sessions`, {
    data: { user_id: first.id },
  });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page).toHaveURL(/\/sign-in$/);
  await page.reload();
  await page.unroute("**/analyze?wait=false");
  await login(page, other);
  await expect(page.getByText("AAPL", { exact: true })).toHaveCount(0);
  await expect(
    page.getByRole("heading", { name: "Confirm your previous request." }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Sign out" }).click();
  await login(page, first);
  await expect(
    page.getByRole("link", { name: "AAPL", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Confirm your previous request." }),
  ).toHaveCount(0);
  expect(
    await (await page.request.get(`${baseURL}/research-allowance`)).json(),
  ).toMatchObject({ remaining: 0, runs_consumed: 1 });
  expect(
    await (await page.request.get(`${baseURL}/research-jobs`)).json(),
  ).toHaveLength(1);
});

test("a delayed acknowledgement in one tab preserves a newer submission on reload in another", async ({
  page,
  request,
}) => {
  const credentials = await account(request, 3);
  await login(page, credentials);
  const otherTab = await page.context().newPage();
  const submissionPath = "**/analyze?wait=false";
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let appleAccepted = false;
  await page.route(submissionPath, async (route) => {
    const response = await route.fetch();
    appleAccepted = response.ok();
    await held;
    await route.fulfill({ response });
  });

  try {
    await page.getByLabel("Company ticker").fill("AAPL");
    await page.getByRole("button", { name: "Generate memo" }).click();
    await expect.poll(() => appleAccepted).toBeTruthy();

    await otherTab.goto("/workspace");
    await expect(
      otherTab.getByRole("link", { name: "Open accepted AAPL research" }),
    ).toBeVisible();
    await otherTab.route(submissionPath, (route) => route.abort("failed"));
    await otherTab.getByLabel("Company ticker").fill("MSFT");
    await otherTab.getByRole("button", { name: "Generate memo" }).click();
    await expect(otherTab.getByRole("alert")).toContainText(
      "response was interrupted",
    );

    release();
    await expect(
      page.getByRole("heading", { name: "AAPL", exact: true }),
    ).toBeVisible();
    await otherTab.reload();
    await expect(otherTab.getByText(/keeping your MSFT request/)).toBeVisible();
    await expect(
      otherTab.getByRole("button", { name: "Check acceptance" }),
    ).toBeEnabled();

    await page.unroute(submissionPath);
    await page.getByRole("link", { name: "All research" }).click();
    await page.getByRole("button", { name: "Retry original request" }).click();
    await expect(
      page.getByRole("link", { name: "Open accepted MSFT research" }),
    ).toBeVisible();

    await otherTab
      .getByRole("button", { name: "Retry original request" })
      .click();
    await expect(
      otherTab.getByRole("button", { name: "Generate memo" }),
    ).toBeEnabled();
    await expect(otherTab.getByRole("alert")).toHaveCount(0);
  } finally {
    release();
    await page.unrouteAll({ behavior: "wait" });
  }
});

test("loss before acceptance preserves identity through failed lookup and explains origin rejection", async ({
  page,
  request,
}) => {
  const credentials = await account(request);
  await login(page, credentials);
  const identities: string[] = [];
  await page.route("**/analyze?wait=false", (route) => {
    identities.push(route.request().headers()["idempotency-key"] ?? "");
    return route.abort("failed");
  });
  await page.getByLabel("Company ticker").fill("AAPL");
  const generateMemo = page.getByRole("button", {
    name: "Generate memo",
    exact: true,
  });
  await page.evaluate(() => {
    const setItem = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (key.startsWith("research-desk:unresolved:"))
        throw new DOMException("Storage disabled by fixture", "SecurityError");
      setItem.call(this, key, value);
    };
    window.addEventListener(
      "restore-test-storage",
      () => {
        Storage.prototype.setItem = setItem;
      },
      { once: true },
    );
  });
  try {
    await generateMemo.click();
    await expect(page.getByRole("alert")).toContainText("browser storage");
    expect(identities).toHaveLength(0);
  } finally {
    await page.evaluate(() =>
      window.dispatchEvent(new Event("restore-test-storage")),
    );
  }

  await generateMemo.click();
  await expect(
    page.getByRole("heading", { name: "Confirm your previous request." }),
  ).toBeVisible();
  await expect(page.getByRole("alert")).toContainText(
    "response was interrupted",
  );
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let reconciling = false;
  await page.route("**/research-job-submissions/*", async (route) => {
    reconciling = true;
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  });
  await page.reload();
  try {
    await expect.poll(() => reconciling).toBeTruthy();
    await expect(
      page.getByRole("button", { name: "Retry original request" }),
    ).toBeDisabled();
  } finally {
    release();
    await page.unrouteAll({ behavior: "wait" });
  }
  await expect(
    page.getByRole("button", { name: "Retry original request" }),
  ).toBeEnabled();
  await page.route(
    "**/research-job-submissions/*",
    (route) => route.fulfill({ status: 403, json: { detail: "Forbidden" } }),
    { times: 1 },
  );
  await page.getByRole("button", { name: "Retry original request" }).click();
  await expect(page.getByRole("alert")).toContainText(
    "Acceptance is still unconfirmed",
  );
  await expect(
    page.getByRole("heading", { name: "Confirm your previous request." }),
  ).toBeVisible();
  expect(identities).toHaveLength(1);

  await page.route(
    "**/analyze?wait=false",
    async (route) => {
      const headers = route.request().headers();
      identities.push(headers["idempotency-key"] ?? "");
      const response = await route.fetch({
        headers: { ...headers, origin: "https://desk-mismatch.example" },
      });
      expect(response.status()).toBe(403);
      await route.fulfill({ response });
    },
    { times: 1 },
  );
  await page.getByRole("button", { name: "Retry original request" }).click();
  await expect(
    page.getByRole("heading", { name: "Confirm your previous request." }),
  ).toHaveCount(0);
  await expect(page.getByRole("alert")).toContainText(
    "Open the research desk from its usual address",
  );
  expect(identities[0]).toBeTruthy();
  expect(identities[0]).toBe(identities[1]);
  expect(
    await (await page.request.get(`${baseURL}/research-allowance`)).json(),
  ).toMatchObject({ runs_consumed: 0 });

  await generate(page, "MSFT");
});

test("HTTP admission rejects invalid input, replays one charge, rejects exhaustion and hides foreign identities", async ({
  page,
  request,
}) => {
  const credentials = await account(request, 1);
  const other = await account(request, 1);
  await login(page, credentials);
  const identity = crypto.randomUUID();
  const headers = { Origin: baseURL, "Idempotency-Key": identity };
  expect(
    (
      await page.request.post(`${baseURL}/analyze?wait=false`, {
        headers,
        form: { ticker: "AAPL!" },
      })
    ).status(),
  ).toBe(400);
  expect(
    await (await page.request.get(`${baseURL}/research-allowance`)).json(),
  ).toMatchObject({ runs_consumed: 0 });
  const first = await page.request.post(`${baseURL}/analyze?wait=false`, {
    headers,
    form: { ticker: "AAPL" },
  });
  expect(first.ok()).toBeTruthy();
  const accepted: unknown = await first.json();
  if (
    typeof accepted !== "object" ||
    accepted === null ||
    !("research_job_id" in accepted)
  )
    throw new Error("Invalid acknowledgement fixture");
  const replay = await page.request.post(`${baseURL}/analyze?wait=false`, {
    headers,
    form: { ticker: "AAPL" },
  });
  expect(await replay.json()).toMatchObject({
    research_job_id: accepted.research_job_id,
    accepted: true,
    submission_id: identity,
    replayed: true,
  });
  expect(
    (
      await page.request.post(`${baseURL}/analyze?wait=false`, {
        headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
        form: { ticker: "MSFT" },
      })
    ).status(),
  ).toBe(403);
  expect(
    await (await page.request.get(`${baseURL}/research-allowance`)).json(),
  ).toMatchObject({ runs_consumed: 1, remaining: 0 });
  expect(
    await (await page.request.get(`${baseURL}/research-jobs`)).json(),
  ).toHaveLength(1);
  expect(
    (
      await request.post(`${baseURL}/auth/session`, {
        headers: { Origin: baseURL },
        form: { username: other.username, password: other.password },
      })
    ).ok(),
  ).toBeTruthy();
  expect(
    (
      await request.get(`${baseURL}/research-job-submissions/${identity}`)
    ).status(),
  ).toBe(404);
});

test("unavailable and foreign memos reveal no content and exhausted accounts cannot submit", async ({
  page,
  request,
  browser,
}) => {
  const first = await account(request, 1);
  const second = await account(request, 0);
  await login(page, first);
  const jobId = await generate(page);
  await outcome(request, jobId, "completed");
  const context = await browser.newContext({ ignoreHTTPSErrors: true });
  const otherPage = await context.newPage();
  await login(otherPage, second);
  await expect(
    otherPage.getByRole("button", { name: "Generate memo", exact: true }),
  ).toBeDisabled();
  await otherPage.goto(`${baseURL}/workspace/jobs/${jobId}`);
  await expect(
    otherPage.getByRole("heading", { name: "Memo unavailable." }),
  ).toBeVisible();
  await expect(otherPage.getByRole("table")).toHaveCount(0);
  expect(
    (
      await otherPage.request.get(`${baseURL}/research-jobs/${jobId}/memo`)
    ).status(),
  ).toBe(404);
  await context.close();
});
