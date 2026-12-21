import { expect, test } from "@playwright/test";

test("an anonymous reader can audit the Apple memo and share a linked assessment", async ({
  page,
}) => {
  const jobRequests: string[] = [];
  page.on("request", (request) => {
    if (
      /^\/(?:research-jobs|analyze)(?:\/|$)/.test(
        new URL(request.url()).pathname,
      )
    )
      jobRequests.push(request.url());
  });
  await page.goto("/");
  await expect(
    page.getByRole("heading", {
      level: 1,
      name: "The iPhone cycle still sets the pace",
    }),
  ).toBeVisible();
  await expect(
    page.getByRole("link", { name: "See the 104 questions" }),
  ).toHaveAttribute("href", "#questions");
  const figures = page.getByRole("definition").filter({ hasText: /^\$/ });
  await expect(figures.first()).toHaveText("$478.8bn");
  const coverage = page.getByRole("navigation", { name: "Question coverage" });
  await expect(coverage.getByRole("link")).toHaveCount(104);
  await page.getByRole("link", { name: "Open the question tracker" }).click();
  await expect(page).toHaveURL(/#questions$/);
  await page.goBack();
  const header = page.getByRole("banner");
  await expect(header.getByRole("link", { name: "Sign in" })).toHaveAttribute(
    "href",
    "/sign-in",
  );
  await expect(
    header.getByRole("link", { name: "Questions", exact: true }),
  ).toHaveAttribute("href", "/#questions");
  await expect(page.getByRole("contentinfo")).toContainText(
    "Sources: SEC EDGAR filings and Financial Modeling Prep",
  );
  await expect(
    page.getByRole("link", {
      name: "Apple Form 10-K, period ended 26 September 2026",
    }),
  ).toHaveAttribute("href", /aapl-20260926\.htm$/);
  await page
    .getByRole("button", { name: "Financial citation 2", exact: true })
    .first()
    .click();
  const panel = page.getByRole("complementary", { name: "Citation evidence" });
  await expect(panel.getByText("Contributing observations")).toBeVisible();
  await expect(panel).toContainText("Operating income");
  await expect(panel).toContainText("Revenue");
  await panel.getByText("Saved source mappings").click();
  await expect(panel).toContainText("2025");
  await panel.getByRole("button", { name: "Close citation evidence" }).click();
  await page
    .getByRole("button", { name: "SEC citation 3", exact: true })
    .first()
    .click();
  await expect(panel.locator("mark").first()).toBeVisible();
  await panel.getByRole("link", { name: "Inspect this assessment" }).click();
  await expect(page).toHaveURL(/#questions\/[\da-f-]{36}$/);
  const open = page
    .locator(".public-question-list button[aria-expanded=true]")
    .first();
  await expect(open).toBeVisible();
  const questionText = await open.locator("strong").innerText();
  await page.reload();
  await expect(open).toContainText(questionText);
  await page.getByRole("link", { name: "Skip to content" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("main")).toBeFocused();
  await expect(page).toHaveURL(/#questions\/[\da-f-]{36}$/);
  expect(jobRequests).toEqual([]);
});

test("the public question search keeps focus and opens evidence beyond the memo on mobile", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#questions");
  await expect(page.locator(".public-question-list > li")).toHaveCount(104);
  const search = page.getByRole("searchbox", { name: "Find a question" });
  await search.fill("How did annual revenue by product");
  const row = page.locator(".public-question-list > li");
  await expect(row).toHaveCount(1);
  const control = row.getByRole("button").first();
  await control.focus();
  await page.keyboard.press("Enter");
  await expect(control).toBeFocused();
  await expect(search).toHaveValue("How did annual revenue by product");
  await expect(row).toHaveCount(1);
  const extra = page.waitForResponse(
    (response) => response.url().includes("question-passages") && response.ok(),
  );
  await row
    .getByRole("button", { name: "Question 2, SEC citation 1", exact: true })
    .first()
    .click();
  await extra;
  const dialog = page.getByRole("dialog", { name: "Citation evidence" });
  await expect(dialog.locator("mark").first()).toBeVisible();
  await expect(
    dialog.getByRole("link", { name: "Open saved filing source" }),
  ).toHaveAttribute("href", /^https:\/\/www\.sec\.gov\//);
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("opening the public link with an existing session leaves pending workspace research alone", async ({
  page,
}) => {
  const requests: string[] = [];
  await page.route("**/auth/session", (route) =>
    route.fulfill({
      json: {
        id: "demo-reader",
        username: "reader",
        email: "reader@example.test",
        must_change_password: false,
      },
    }),
  );
  await page.addInitScript(() =>
    localStorage.setItem(
      "research-desk:unresolved:demo-reader",
      JSON.stringify({
        identity: "63981918-1434-4472-9324-efab7b18585a",
        input: { ticker: "TSLA" },
      }),
    ),
  );
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      /^\/(research-jobs|research-job-submissions|research-allowance|analyze)(\/|$)/.test(
        path,
      )
    )
      requests.push(path);
  });
  await page.goto("/#memo");
  await expect(
    page.getByRole("link", { name: "Workspace", exact: true }),
  ).toHaveAttribute("href", "/workspace");
  await expect(
    page.getByRole("heading", {
      level: 1,
      name: "The iPhone cycle still sets the pace",
    }),
  ).toBeVisible();
  expect(requests).toEqual([]);
  expect(
    await page.evaluate(() =>
      localStorage.getItem("research-desk:unresolved:demo-reader"),
    ),
  ).toContain("TSLA");
});

test("a tracker square shows its answer beside the tracker and its link reopens that question", async ({
  page,
}) => {
  await page.goto("/#questions");
  const tracker = page.getByRole("navigation", { name: "Question coverage" });
  await expect(tracker.getByRole("link")).toHaveCount(104);
  const first = tracker.getByRole("link", { name: /^Question 1:/ });
  await first.focus();
  await page.keyboard.press("ArrowRight");
  const second = tracker.getByRole("link", { name: /^Question 2:/ });
  await expect(second).toBeFocused();
  expect(
    await second.evaluate((square) => getComputedStyle(square).outlineStyle),
  ).not.toBe("none");
  const scroll = await page.evaluate(() => scrollY);
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/#questions\/[\da-f-]{36}$/);
  const shared = page.url();
  const panel = page.getByRole("region", {
    name: "Business and economics · question 2 of 27",
  });
  const question = (await second.getAttribute("title"))!.replace(/^2\. /, "");
  await expect(panel.getByRole("heading", { name: question })).toBeVisible();
  await expect(second).toHaveAttribute("aria-current", "true");
  expect(await page.evaluate(() => scrollY)).toBe(scroll);
  await expect(panel.getByText(/^\d+ cited passages?$/)).toBeVisible();

  await page.goto("about:blank");
  await page.goto(shared);
  await expect(panel.getByRole("heading", { name: question })).toBeVisible();
  await expect(second).toHaveAttribute("aria-current", "true");
  await expect(
    page.locator(".public-question-list button[aria-expanded=true]"),
  ).toContainText(question);

  const categories = page.getByRole("navigation", {
    name: "Assessment categories",
  });
  await categories.getByRole("link", { name: "Outlook and change" }).click();
  await expect(page.getByText("5 of 104", { exact: true })).toBeVisible();
  await expect(
    categories.getByRole("link", { name: "Outlook and change" }),
  ).toHaveAttribute("aria-current", "location");
});
