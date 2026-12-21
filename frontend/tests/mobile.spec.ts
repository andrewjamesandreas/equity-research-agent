import { expect, test } from "@playwright/test";
import type { APIRequestContext, Page } from "@playwright/test";
import { record } from "../src/api/evidence";
import { citedMemo } from "./fixtures/citations";
import { apiURL, baseURL } from "./server-config";

const width = 390;
const assessment = {
  assessment_id: "55555555-5555-4555-8555-555555555555",
  question: {
    category: "business_and_economics",
    research_question: "What did the company sell?",
  },
  status: "partial",
  answer: "Services were reported.",
  assessment_rationale: "The evidence covers one business.",
  missing_information: ["No breakdown by product."],
  findings: [],
  conflicts: [],
  limitations: [],
};

async function signIn(
  page: Page,
  request: APIRequestContext,
  { tickers = [] as string[], requirePasswordChange = false } = {},
) {
  const provision = await request.post(`${apiURL}/__test/provision`, {
    data: { tickers, require_password_change: requirePasswordChange },
  });
  expect(provision.ok()).toBeTruthy();
  const account: unknown = await provision.json();
  if (
    !record(account) ||
    typeof account.username !== "string" ||
    typeof account.password !== "string"
  )
    throw new Error("Invalid account fixture");
  await page.goto("/sign-in");
  await page.getByLabel("Username", { exact: true }).fill(account.username);
  await page.getByLabel("Password", { exact: true }).fill(account.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
}

async function ownedJob(
  page: Page,
  request: APIRequestContext,
  status: "pending" | "running" | "failed" | "completed",
) {
  await signIn(page, request, { tickers: ["AAPL"] });
  await expect(
    page.getByRole("heading", { name: "Your research desk." }),
  ).toBeVisible();
  const jobs: unknown = await (
    await page.request.get(`${baseURL}/research-jobs`)
  ).json();
  if (
    !Array.isArray(jobs) ||
    !record(jobs[0]) ||
    typeof jobs[0].research_job_id !== "string"
  )
    throw new Error("Missing owned fixture job");
  const jobId = jobs[0].research_job_id;
  if (status !== "pending") {
    const state = await request.post(`${apiURL}/__test/job-state`, {
      data: { job_id: jobId, status },
    });
    expect(state.ok()).toBeTruthy();
  }
  if (status === "completed") {
    await page.route(`**/research-jobs/${jobId}/memo`, (route) =>
      route.fulfill({ json: citedMemo(jobId) }),
    );
    await page.route(`**/research-jobs/${jobId}/questions`, (route) =>
      route.fulfill({ json: [assessment] }),
    );
  }
  return jobId;
}

async function publicMemo(page: Page) {
  await page.goto("/#memo");
  await expect(
    page.getByRole("heading", {
      level: 1,
      name: "The iPhone cycle still sets the pace",
    }),
  ).toBeVisible();
}

async function openCitation(page: Page, name: string) {
  await page.getByRole("button", { name, exact: true }).first().click();
  const dialog = page.getByRole("dialog", { name: "Citation evidence" });
  await expect(dialog).toBeVisible();
  expect((await dialog.boundingBox())?.width).toBe(width);
}

const routes: [
  string,
  (page: Page, request: APIRequestContext) => Promise<void>,
][] = [
  ["public memo", publicMemo],
  [
    "public questions",
    async (page) => {
      await page.goto("/#questions");
      await expect(page.locator(".public-question-list > li")).toHaveCount(
        104,
      );
    },
  ],
  [
    "SEC citation panel",
    async (page) => {
      await publicMemo(page);
      await openCitation(page, "SEC citation 3");
    },
  ],
  [
    "financial citation panel",
    async (page) => {
      await publicMemo(page);
      await openCitation(page, "Financial citation 2");
    },
  ],
  [
    "sign in",
    async (page) => {
      await page.goto("/sign-in");
      await expect(page.getByLabel("Username", { exact: true })).toBeVisible();
    },
  ],
  [
    "change password",
    async (page, request) => {
      await signIn(page, request, { requirePasswordChange: true });
      await expect(
        page.getByLabel("New password", { exact: true }),
      ).toBeVisible();
    },
  ],
  [
    "not found",
    async (page) => {
      await page.goto("/no-such-page");
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    },
  ],
  [
    "workspace",
    async (page, request) => {
      await signIn(page, request, { tickers: ["AAPL", "NVDA"] });
      await expect(
        page.getByRole("link", { name: "NVDA", exact: true }),
      ).toBeVisible();
    },
  ],
  [
    "custom research",
    async (page, request) => {
      await signIn(page, request);
      await expect(
        page.getByRole("heading", { name: "Your research desk." }),
      ).toBeVisible();
      await page.goto("/workspace/custom");
      await expect(page.getByLabel("Question 1", { exact: true })).toBeVisible();
    },
  ],
  [
    "running job",
    async (page, request) => {
      const jobId = await ownedJob(page, request, "running");
      await page.goto(`/workspace/jobs/${jobId}`);
      await expect(page.getByText("Running").first()).toBeVisible();
    },
  ],
  [
    "failed job",
    async (page, request) => {
      const jobId = await ownedJob(page, request, "failed");
      await page.goto(`/workspace/jobs/${jobId}`);
      await expect(page.getByText("Failed").first()).toBeVisible();
    },
  ],
  [
    "saved memo",
    async (page, request) => {
      const jobId = await ownedJob(page, request, "completed");
      await page.goto(`/workspace/jobs/${jobId}#memo`);
      await expect(
        page.getByRole("heading", { name: "Saved company view", exact: true }),
      ).toBeVisible({ timeout: 15_000 });
    },
  ],
  [
    "saved memo questions",
    async (page, request) => {
      const jobId = await ownedJob(page, request, "completed");
      await page.goto(`/workspace/jobs/${jobId}#questions`);
      await expect(
        page.getByRole("button", { name: /^1 .* What did the company sell/ }),
      ).toBeVisible({ timeout: 15_000 });
    },
  ],
];

for (const [name, open] of routes)
  test(`${name} fits a ${width}px screen without horizontal scrolling`, async ({
    page,
    request,
  }) => {
    await page.setViewportSize({ width, height: 844 });
    await open(page, request);
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(width);
    // An open citation dialog covers the viewport, so capture just that.
    const dialog = await page.getByRole("dialog").isVisible();
    await page.screenshot({
      path: `test-results/mobile-${name.replaceAll(" ", "-")}.png`,
      fullPage: !dialog,
      animations: "disabled",
    });
  });
