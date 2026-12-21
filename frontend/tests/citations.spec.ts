import { expect, test } from "@playwright/test";
import type { APIRequestContext, Page } from "@playwright/test";
import type { SavedMemo } from "../src/api/research";
import { record } from "../src/api/evidence";
import { chartMemo } from "./fixtures/memo-charts";
import { apiURL, baseURL } from "./server-config";
import {
  chunk,
  citedMemo,
  financialId,
  financialObservation,
  passageId,
  setId,
} from "./fixtures/citations";

async function openMemo(
  page: Page,
  request: APIRequestContext,
  change: (memo: SavedMemo) => void = () => {},
  ticker = "AAPL",
) {
  const provision = await request.post(`${apiURL}/__test/provision`, {
    data: { require_password_change: false, tickers: [ticker] },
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
  await request.post(`${apiURL}/__test/job-state`, {
    data: { job_id: jobId, status: "completed" },
  });
  const memo = citedMemo(jobId);
  memo.ticker = ticker;
  change(memo);
  await page.route(`**/research-jobs/${jobId}/memo`, (route) =>
    route.fulfill({ json: memo }),
  );
  await page.getByRole("link", { name: ticker, exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Saved company view", exact: true }),
  ).toBeVisible({ timeout: 15_000 });
  return { memo, jobId };
}
test("completed job shows saved questions, gaps and evidence beyond the memo", async ({
  page,
  request,
}) => {
  let reads = 0;
  page.on("request", (entry) => {
    if (new URL(entry.url()).pathname.endsWith("/questions")) reads++;
  });
  // The Memo tab reads the saved assessments for its gaps panel.
  const path = "**/research-jobs/*/questions";
  const assessment = "55555555-5555-4555-8555-555555555555";
  const otherPassage = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  const entry = {
    assessment_id: assessment,
    question: {
      category: "business_and_economics",
      research_question: "What did the company sell?",
    },
    status: "partial",
    answer: "Services were reported.",
    assessment_rationale: "The evidence covers one business.",
    missing_information: ["No breakdown by product."],
    findings: [
      {
        statement: "The filing identifies services.",
        passage_ids: [otherPassage],
      },
    ],
    conflicts: [],
    limitations: ["Only one filing."],
  };
  await page.route(path, (route) => {
    return route.fulfill({
      json: [
        entry,
        {
          ...entry,
          assessment_id: setId,
          question: {
            category: "Custom research",
            research_question: "How large was the change?",
          },
          status: "insufficient_evidence",
          answer: null,
          findings: [],
        },
      ],
    });
  });
  const { jobId, memo } = await openMemo(
    page,
    request,
    (memo) => {
      memo.research_memo =
        memo.research_memo.replace(
          "# Saved company view",
          "# Tesla, Inc. — Saved company view",
        ) + "\n\n## Vehicle margins\n\nA saved Tesla finding.";
    },
    "TSLA",
  );
  await expect(
    page.getByRole("heading", {
      level: 1,
      name: "Tesla, Inc.: Saved company view.",
    }),
  ).toBeVisible();
  await page.getByRole("link", { name: "Vehicle margins" }).click();
  await expect(page).toHaveURL(/#memo\/section-2$/);
  await expect(
    page.getByRole("link", { name: /TSLA Form 10-K/ }),
  ).toHaveAttribute("href", /example.htm$/);
  const passage = memo.cited_passages[0];
  if (!record(passage)) throw new Error("Missing saved citation fixture");
  await page.route(path + "/citations/" + otherPassage, (route) =>
    route.fulfill({ json: { ...passage, passage_id: otherPassage } }),
  );
  await expect(
    page.getByRole("link", { name: "Memo", exact: true }),
  ).toHaveAttribute("aria-current", "page");
  const summary = page.getByRole("complementary", { name: "Memo summary" });
  await expect(summary).toContainText(
    "2 questions are partial or insufficient. The largest gaps are in business and economics (1).",
  );
  await expect(
    page.getByText("0 of 2 questions answered in full"),
  ).toBeVisible();
  expect(reads).toBe(1);
  const tab = page.getByRole("link", { name: /^Questions(?: \d+)?$/ });
  await tab.click();
  await expect(
    page.getByRole("button", { name: /^1 .* What did the company sell/ }),
  ).toBeVisible();
  const search = page.getByRole("searchbox", { name: "Find a question" });
  await search.fill("company sell");
  await expect(page.getByText("1 of 2", { exact: true })).toBeVisible();
  await page
    .getByRole("button", { name: /^1 .* What did the company sell/ })
    .click();
  await expect(page).toHaveURL(new RegExp("#questions/" + assessment + "$"));
  await expect(
    page
      .getByRole("list", { name: "Saved question assessments" })
      .getByText("Services were reported."),
  ).toBeVisible();
  await expect(
    page
      .getByRole("region", {
        name: "Business and economics · question 1 of 1",
      })
      .getByText("Services were reported."),
  ).toBeVisible();
  await expect(
    page.getByText("No breakdown by product.").first(),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Question 1, SEC citation 1" })
    .click();
  await expect(page.locator(".evidence-context mark")).toHaveText(
    "Exact saved excerpt.",
  );
  await page.getByRole("button", { name: "Close citation evidence" }).click();
  await page.getByText("Assessment details", { exact: true }).first().click();
  await expect(page.getByText("Only one filing.").first()).toBeVisible();
  await page.getByRole("link", { name: "Memo", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Saved company view", exact: true }),
  ).toBeVisible();
  await tab.click();
  expect(reads).toBe(1);

  await page.goto(`/workspace/jobs/${jobId}#questions/${assessment}`);
  await expect(
    page.getByRole("button", { name: /^1 .* What did the company sell/ }),
  ).toHaveAttribute("aria-expanded", "true");
  // A historical job may have a readable memo before reaching completion. The
  // backend never reopens a completed job, so only its listed status changes.
  await page.route("**/research-jobs", async (route) => {
    const response = await route.fetch();
    const jobs = await response.json();
    for (const job of jobs)
      if (job.research_job_id === jobId) job.status = "running";
    await route.fulfill({ response, json: jobs });
  });
  await page.reload();
  await expect(
    page.getByRole("heading", { name: "Saved company view", exact: true }),
  ).toBeVisible();
  await expect(tab).toHaveCount(0);
});

const panelFor = (page: Page) =>
  page.getByRole("complementary", { name: "Citation evidence" });
// The hero repeats the lead chart, so inline charts are found in the memo.
const memoArticle = (page: Page) =>
  page.getByRole("article", { name: /saved Research Memo$/ });

test("saved citations open exact SEC context and financial calculation beside unchanged memo without new work", async ({
  page,
  request,
}) => {
  await openMemo(page, request);
  const before = await (
    await page.request.get(`${baseURL}/research-allowance`)
  ).json();
  const calls: string[] = [];
  page.on("request", (entry) =>
    calls.push(`${entry.method()} ${new URL(entry.url()).pathname}`),
  );
  const first = page
    .getByRole("button", { name: "SEC citation 1", exact: true })
    .first();
  await first.click();
  const panel = panelFor(page);
  await expect(
    panel.getByRole("heading", { name: "SEC filing · 10-K" }),
  ).toBeFocused();
  await expect(panel.locator(".evidence-context")).toHaveText(chunk);
  await expect(panel.locator(".evidence-context mark")).toHaveText(
    "Exact saved excerpt.",
  );
  const lineage = panel.getByRole("group", { name: "Citation lineage" });
  await expect(lineage).toContainText("Claim in memo");
  await expect(lineage).toContainText("A precise claim");
  await expect(lineage).toContainText("Saved company view · paragraph 1");
  await expect(lineage).toContainText("Source passage");
  await expect(lineage).not.toContainText("Calculation");
  await expect(lineage).not.toContainText("Quote check");
  await expect(panel.getByRole("button", { name: "Filing table" })).toHaveCount(
    0,
  );
  await expect(
    panel.getByRole("link", { name: "Open saved filing source" }),
  ).toHaveAttribute(
    "href",
    "https://www.sec.gov/Archives/edgar/data/1/example.htm",
  );
  await expect(panel.getByText("2025-12-31", { exact: true })).toBeHidden();
  await panel.getByRole("button", { name: "Context", exact: true }).click();
  await expect(panel.getByText("2025-12-31", { exact: true })).toBeVisible();
  await expect(panel).toContainText("2026-02-15");
  await expect(panel).toContainText("0000000001-26-000001");
  await panel.getByRole("button", { name: "Lineage", exact: true }).click();
  await page.screenshot({
    path: "test-results/citation-sec-desktop.png",
    fullPage: true,
    animations: "disabled",
  });
  await page.keyboard.press("Escape");
  await expect(first).toBeFocused();
  await first.click();
  await expect(panel.getByRole("button", { name: /^Previous:/ })).toHaveCount(
    0,
  );
  await panel
    .getByRole("button", { name: "Next: Financial citation 1", exact: true })
    .click();
  await expect(
    panel.getByRole("heading", { name: "Citation 1 · Revenue growth" }),
  ).toBeFocused();
  await expect(
    panel.getByRole("button", { name: "Previous: SEC citation 1" }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  const financial = page
    .getByRole("button", { name: "Financial citation 1", exact: true })
    .first();
  await financial.click();
  await expect(
    panel.getByRole("heading", { name: "Revenue growth" }),
  ).toBeVisible();
  await expect(panel.getByTestId("financial-value")).toHaveText("12.5%");
  await expect(panel).toContainText(
    "Calculated · FY 2025 compared with FY 2024",
  );
  await expect(
    panel.getByRole("group", { name: "Citation lineage" }),
  ).toContainText("Calculation");
  await expect(panel).toContainText("FY 2025");
  await expect(panel).toContainText("FY 2024");
  await expect(
    panel.getByText("USD 112.5 million", { exact: true }),
  ).toBeVisible();
  await expect(
    panel.getByText("USD 100 million", { exact: true }),
  ).toBeVisible();
  await expect(panel.getByText("2025-12-31", { exact: true })).toBeVisible();
  const mappings = panel.locator("details").last();
  await expect(mappings.locator("summary")).toHaveText("Saved source mappings");
  await expect(mappings).not.toHaveAttribute("open");
  await expect(
    panel.getByText("revenue.growth.v1", { exact: true }),
  ).toBeHidden();
  await mappings.locator("summary").click();
  const sources = mappings.getByRole("listitem");
  await expect(sources).toHaveCount(2);
  await expect(sources.nth(0)).toContainText("FY 2025");
  await expect(sources.nth(1)).toContainText("FY 2024");
  for (const [index, source] of (await sources.all()).entries()) {
    await expect(
      source.getByText(String(index), { exact: true }),
    ).toBeVisible();
    await expect(source).toContainText("FMP");
    await expect(source).toContainText("totalRevenue");
    await expect(source).toContainText("12");
  }
  await expect(
    page.getByText("First saved question?", { exact: true }),
  ).toBeVisible();
  await panel.getByRole("button", { name: "Close citation evidence" }).click();
  await expect(financial).toBeFocused();
  expect(
    calls.filter(
      (call) =>
        !call.startsWith("GET /research-allowance") &&
        !call.startsWith("GET /research-jobs") &&
        !call.startsWith("GET /auth/session"),
    ),
  ).toEqual([]);
  expect(
    await (await page.request.get(`${baseURL}/research-allowance`)).json(),
  ).toEqual(before);
});

for (const kind of ["statement", "quote", "ttm", "peer_metric"] as const) {
  test(`financial ${kind} shows saved values, units, periods and gaps honestly`, async ({
    page,
    request,
  }) => {
    await openMemo(page, request, (memo) => {
      memo.cited_financial_evidence = [
        {
          id: financialId,
          set_id: setId,
          kind,
          observation: {
            ...financialObservation(kind, memo.research_job_id),
            ...(kind === "statement" ? { mapping_metadata: {} } : {}),
          },
          sources: { payloads: [] },
          ttm_snapshots:
            kind === "peer_metric"
              ? [
                  {
                    research_job_id: memo.research_job_id,
                    symbol: "MSFT",
                    bronze_snapshot_id: 92,
                    source_observed_at: "2026-02-18T09:00:00Z",
                  },
                ]
              : [],
        },
      ];
    });
    await page
      .getByRole("button", { name: "Financial citation 1", exact: true })
      .first()
      .click();
    const panel = panelFor(page);
    if (kind === "statement") {
      await expect(
        panel.getByRole("heading", { name: "Cash flow statement" }),
      ).toBeVisible();
      await expect(panel).toContainText("Year to date");
      await expect(panel).toContainText("2025-01-01");
      await expect(panel).toContainText("2025-06-30");
      await expect(panel.getByText("USD 0", { exact: true })).toBeVisible();
      await expect(panel.getByText("USD -5", { exact: true })).toBeVisible();
      await panel.getByText("Saved source mappings").click();
      const source = panel.getByRole("listitem");
      await expect(source).toContainText("Mapping unavailable");
      await expect(source).toContainText("2025-08-02T12:00:00Z");
    } else if (kind === "quote") {
      await expect(panel.getByTestId("financial-value")).toHaveText(
        "123 per share",
      );
      await expect(
        panel.getByRole("heading", { name: "Market price per share" }),
      ).toBeVisible();
      await expect(panel).toContainText("Currency unavailable");
      await panel.getByText("Saved source mappings").click();
      await expect(panel.getByRole("listitem")).toContainText(
        "Mapping unavailable",
      );
    } else if (kind === "ttm") {
      await expect(
        panel.getByRole("heading", { name: "Trailing twelve months" }),
      ).toBeVisible();
      await expect(panel).toContainText("Return on equity");
      const marketCap = panel
        .locator(".evidence-observation")
        .filter({ has: page.getByRole("heading", { name: "Market cap" }) });
      await expect(marketCap).toContainText("2.5 million");
      await expect(marketCap).toContainText("Currency unavailable.");
      await expect(panel.getByText("0%", { exact: true })).toBeVisible();
      await expect(panel).toContainText("2026-02-16");
      await expect(panel).toContainText("Provider-reported return on equity");
    } else {
      await expect(panel.getByTestId("financial-value")).toHaveText(
        "Unavailable",
      );
      await expect(panel).toContainText("Peers observed 2026-02-18");
      await expect(panel).toContainText("Insufficient eligible peers");
      await expect(panel).toContainText("MSFT");
      await expect(panel).toContainText("20%");
      await expect(panel).toContainText("GOOG");
      await expect(panel).toContainText("Coverage unavailable");
      await expect(panel).toContainText("economic comparability");
      await panel.getByText("Saved source mappings").click();
      const excludedSource = panel
        .getByRole("listitem")
        .filter({ hasText: "GOOG" });
      await expect(excludedSource).toContainText("Mapping unavailable");
      await expect(
        panel.getByRole("listitem").filter({ hasText: "MSFT" }),
      ).toContainText("92");
    }
  });
}

test("quote source mappings combine fields only for the same identified provider row", async ({
  page,
  request,
}) => {
  const priceRow = { provider_payload_id: 12, source_index: 0 };
  const cases = [
    { price: priceRow, currency: priceRow, combined: true },
    {
      price: priceRow,
      currency: { provider_payload_id: 13, source_index: 0 },
      combined: false,
    },
    {
      price: priceRow,
      currency: { provider_payload_id: 12, source_index: 1 },
      combined: false,
    },
    {
      price: { provider_payload_id: 12 },
      currency: { provider_payload_id: 12 },
      combined: false,
    },
  ];
  await openMemo(page, request, (memo) => {
    memo.research_memo = "# Saved company view";
    memo.cited_financial_evidence = cases.map(({ price, currency }, index) => {
      const id = "90000000-0000-4000-8000-00000000000" + index;
      memo.research_memo += "\n\nPrice. [[financial:" + id + "]]";
      return {
        id,
        set_id: setId,
        kind: "quote",
        observation: {
          symbol: "AAPL",
          market_price: 123,
          currency: "USD",
          mapping_metadata: {
            market_price: { ...price, source_key: "price" },
            currency: { ...currency, source_key: "reportedCurrency" },
          },
        },
      };
    });
  });
  for (const [index, { combined }] of cases.entries()) {
    await page
      .getByRole("button", {
        name: "Financial citation " + (index + 1),
        exact: true,
      })
      .click();
    const panel = panelFor(page);
    await panel.getByText("Saved source mappings").click();
    const sources = panel.getByRole("listitem");
    await expect(sources).toHaveCount(combined ? 1 : 2);
    await expect(
      sources.first().getByText("price", { exact: true }),
    ).toBeVisible();
    await expect(
      sources.last().getByText("reportedCurrency", { exact: true }),
    ).toBeVisible();
  }
});

test("financial rates, points and multiples keep their saved signs and units", async ({
  page,
  request,
}) => {
  const cases = [
    {
      formula_id: "revenue.growth.v1",
      unit: "fraction",
      value: 0,
      expected: "0%",
    },
    {
      formula_id: "revenue.growth.v1",
      unit: "fraction",
      value: -0.025,
      expected: "-2.5%",
    },
    {
      formula_id: "gross_profit.margin_change.v1",
      unit: "percentage_points",
      value: -1.25,
      expected: "-1.25 pp",
    },
    {
      formula_id: "peer.unweighted_median.v1",
      unit: "multiple",
      value: 12.4,
      expected: "12.4×",
    },
    {
      formula_id: "current_ratio",
      unit: "ratio",
      value: 1.3,
      expected: "1.3×",
    },
    {
      formula_id: "net_debt_to_ebitda",
      unit: "fraction",
      value: -0.5,
      expected: "-0.5×",
    },
    {
      formula_id: "liquidity.current_ratio.v1",
      unit: "fraction",
      value: 1.2,
      expected: "1.2×",
    },
  ];
  await openMemo(page, request, (memo) => {
    memo.research_memo = "# Saved company view";
    memo.cited_financial_evidence = cases.map((value, i) => {
      const id = `90000000-0000-4000-8000-00000000000${i}`;
      memo.research_memo += `\n\nFinding ${i + 1}. [[financial:${id}]]`;
      const isPeer = value.unit === "multiple";
      return {
        id,
        set_id: setId,
        kind: isPeer ? "peer_metric" : "calculation",
        observation: {
          formula_id: value.formula_id,
          unit: value.unit,
          value: value.value,
          ...(isPeer
            ? { metric: "enterprise_value_to_revenue", median: value.value }
            : {}),
        },
      };
    });
  });
  for (const [i, sample] of cases.entries()) {
    await page
      .getByRole("button", { name: `Financial citation ${i + 1}`, exact: true })
      .click();
    await expect(panelFor(page).getByTestId("financial-value")).toHaveText(
      sample.expected,
    );
  }
});

test("Markdown code, raw HTML, links and missing markers remain inert while table and repeated citations work", async ({
  page,
  request,
}) => {
  await openMemo(page, request, (memo) => {
    memo.research_memo += `\n\nInline code \`[[passage:${passageId}]]\`.\n\n\`\`\`text\n[[financial:${financialId}]]\n\`\`\`\n\n<div>[[passage:${passageId}]]<script>window.memoInjected=true</script></div>\n\n<span>[[financial:${financialId}]]</span>\n\n[linked [[passage:${passageId}]]](javascript:alert(1))\n\n![remote](https://example.invalid/pixel.png)\n\nUnknown [[passage:${setId}]], malformed [[financial:not-a-uuid]].\n\nLiteral namespace [[PASSAGE:${passageId}]].`;
  });
  await expect(
    page.getByRole("button", { name: "SEC citation 1", exact: true }),
  ).toHaveCount(3);
  await expect(
    page.getByRole("button", { name: "Financial citation 1", exact: true }),
  ).toHaveCount(2);
  await expect(
    page
      .getByRole("table")
      .getByRole("button", { name: "Financial citation 1" }),
  ).toBeVisible();
  await expect(page.locator(".memo-viewer code button")).toHaveCount(0);
  await expect(page.locator(".memo-viewer code")).toContainText([
    `[[passage:${passageId}]]`,
    `[[financial:${financialId}]]`,
  ]);
  await expect(
    page.locator(
      ".memo-viewer script, .memo-viewer img, .memo-viewer iframe, .memo-viewer a[href^='javascript:']",
    ),
  ).toHaveCount(0);
  expect(await page.evaluate(() => "memoInjected" in window)).toBeFalsy();
  await expect(
    page.getByText(
      `Unknown [[passage:${setId}]], malformed [[financial:not-a-uuid]].`,
    ),
  ).toBeVisible();
  const repeated = page
    .getByRole("button", { name: "SEC citation 1", exact: true })
    .nth(1);
  await repeated.focus();
  await page.keyboard.press("Enter");
  await expect(
    panelFor(page).getByRole("heading", { name: "SEC filing · 10-K" }),
  ).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(
    panelFor(page).getByRole("button", { name: "Close citation evidence" }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(repeated).toBeFocused();
});

test("mismatched Unicode evidence and foreign financial publication cannot become citation controls", async ({
  page,
  request,
}) => {
  await openMemo(page, request, (memo) => {
    const passage = memo.cited_passages[0];
    if (!record(passage)) throw new Error("Missing fixture passage");
    passage.start_offset = 8;
    memo.financial_analysis = { id: setId, research_job_id: "another-job" };
  });
  await expect(page.getByRole("button", { name: /citation 1/ })).toHaveCount(0);
  await expect(
    page.getByText(`[[passage:${passageId}]]`, { exact: false }).first(),
  ).toBeVisible();
  await expect(page.getByRole("table")).toContainText(
    `[[financial:${financialId}]]`,
  );
  await expect(panelFor(page)).toHaveCount(0);
});

test("ambiguous references remain literal and unsafe saved provenance links are never navigable", async ({
  page,
  request,
}) => {
  await openMemo(page, request, (memo) => {
    const passage = memo.cited_passages[0];
    if (!record(passage) || !record(passage.source))
      throw new Error("Missing source fixture");
    passage.source.source_url = "javascript:alert(document.cookie)";
    memo.cited_financial_evidence = [
      ...(memo.cited_financial_evidence ?? []),
      ...(memo.cited_financial_evidence ?? []),
    ];
  });
  await expect(
    page.getByRole("button", { name: "Financial citation 1", exact: true }),
  ).toHaveCount(0);
  await expect(page.getByRole("table")).toContainText(
    `[[financial:${financialId}]]`,
  );
  await page
    .getByRole("button", { name: "SEC citation 1", exact: true })
    .first()
    .click();
  await expect(
    panelFor(page).getByRole("link", { name: "Open saved filing source" }),
  ).toHaveCount(0);
  await expect(panelFor(page)).toContainText("Source link unavailable.");
});

test("historical SEC-only memos keep readable assumptions and backlog and clear evidence on logout", async ({
  page,
  request,
}) => {
  await openMemo(page, request, (memo) => {
    delete memo.cited_financial_evidence;
    delete memo.financial_analysis;
    memo.research_memo = `## Saved company view\n\nHistorical view [[passage:${passageId}]].\n\n[[chart:historical-literal]]`;
    memo.ranked_research_backlog[0].evidence_needed =
      "Previously saved evidence needed.";
  });
  await expect(
    page
      .getByRole("navigation", { name: "In this memo" })
      .getByRole("link", { name: "Saved company view" }),
  ).toHaveAttribute("href", "#memo/overview");
  await expect(
    page.getByText("[[chart:historical-literal]]", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "SEC citation 1", exact: true })
    .first()
    .click();
  await expect(panelFor(page).locator(".evidence-context mark")).toHaveText(
    "Exact saved excerpt.",
  );
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/sign-in$/);
  await expect(panelFor(page)).toHaveCount(0);
  await expect(
    page.getByText("Exact saved excerpt.", { exact: true }),
  ).toHaveCount(0);
});

for (const width of [1280, 860]) {
  test(`citation opens beside the same sentence at ${width}px and scrolls independently`, async ({
    page,
    request,
  }) => {
    await page.setViewportSize({ width, height: 720 });
    await openMemo(page, request, (memo) => {
      const context = (
        "An earlier finding leaves several open questions. ".repeat(6) + "\n\n"
      ).repeat(20);
      memo.research_memo =
        "# Saved company view\n\n" +
        context +
        `A mid-report SEC claim. [[passage:${passageId}]]\n\n` +
        `Its financial comparison. [[financial:${financialId}]]\n\n` +
        context;
      const evidence = memo.cited_passages[0];
      if (record(evidence) && record(evidence.source))
        evidence.source.content = chunk + " More filing context.".repeat(500);
    });
    const sentence = page
      .locator(".memo-viewer")
      .getByText("A mid-report SEC claim.", { exact: false });
    const trigger = sentence.getByRole("button");
    await trigger.scrollIntoViewIfNeeded();
    const top = await trigger.evaluate(
      (element) => element.getBoundingClientRect().top,
    );
    await trigger.click();
    const panel = panelFor(page);
    await expect(panel).toBeInViewport();
    await expect(sentence).toBeInViewport();
    const reportBox = await sentence.boundingBox();
    const evidenceBox = await panel.boundingBox();
    expect(evidenceBox!.x).toBeGreaterThan(reportBox!.x + reportBox!.width);
    const openedTop = await trigger.evaluate(
      (element) => element.getBoundingClientRect().top,
    );
    expect(Math.abs(openedTop - top)).toBeLessThanOrEqual(2);

    const context = panel.locator(".evidence-context");
    const scrollBefore = await page.evaluate(() => window.scrollY);
    await context.hover();
    await page.mouse.wheel(0, 360);
    await expect
      .poll(() => context.evaluate((element) => element.scrollTop))
      .toBeGreaterThan(0);
    expect(await page.evaluate(() => window.scrollY)).toBe(scrollBefore);

    const comparison = page
      .locator(".memo-viewer")
      .getByText("Its financial comparison.", { exact: false });
    await comparison.getByRole("button").click();
    await expect(panel.getByTestId("financial-value")).toHaveText("12.5%");
    await expect(comparison).toBeInViewport();
  });
}

test("opening a rightmost table citation keeps its figure visible beside the evidence", async ({
  page,
  request,
}) => {
  await page.setViewportSize({ width: 860, height: 900 });
  await openMemo(page, request, (memo) => {
    memo.research_memo = [
      "# Saved company view",
      "",
      "| Metric | FY2020 | FY2021 | FY2022 | FY2023 | FY2024 | FY2025 | FY2026 |",
      "| --- | --- | --- | --- | --- | --- | --- | --- |",
      `| Revenue | $97,300 | $98,200 | $99,100 | $99,500 | $99,900 | $100,200 | $101,300 [[financial:${financialId}]] |`,
    ].join("\n");
  });
  const cell = page.getByRole("cell", { name: /101,300/ });
  const trigger = cell.getByRole("button");
  await cell.scrollIntoViewIfNeeded();
  await expect(cell).toBeInViewport({ ratio: 0.99 });

  await trigger.click();

  await expect(panelFor(page)).toBeInViewport();
  await expect(cell).toBeInViewport({ ratio: 0.99 });
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(cell).toBeInViewport({ ratio: 0.99 });
});

test("narrow screens open a dialog and restore the memo position and exact citation", async ({
  page,
  request,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openMemo(page, request);
  const trigger = page
    .getByRole("button", { name: "Financial citation 1", exact: true })
    .last();
  await trigger.focus();
  const before = await page.evaluate(() => window.scrollY);
  await page.keyboard.press("Enter");
  const panel = panelFor(page);
  await expect(
    page.getByRole("dialog", { name: "Citation evidence" }),
  ).toBeVisible();
  await expect(
    panel.getByRole("heading", { name: "Revenue growth" }),
  ).toBeFocused();
  await expect(panel.getByTestId("financial-value")).toBeInViewport();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  expect(await page.evaluate(() => window.scrollY)).toBe(before);
  await expect(
    page.getByText("First saved question?", { exact: true }),
  ).toBeVisible();
});

test("late history restores status without closing an open citation and navigation clears it immediately", async ({
  page,
  request,
}) => {
  const { jobId } = await openMemo(page, request);
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/research-jobs", async (route) => {
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  });
  try {
    await page.reload();
    await page
      .getByRole("button", { name: "SEC citation 1", exact: true })
      .first()
      .click();
    await expect(
      panelFor(page).getByRole("heading", { name: "SEC filing · 10-K" }),
    ).toBeFocused();
    const refreshed = page.waitForResponse((response) =>
      response.url().endsWith(`/research-jobs/${jobId}/memo`),
    );
    release();
    await refreshed;
    await expect(
      panelFor(page).getByRole("heading", { name: "SEC filing · 10-K" }),
    ).toBeFocused();
    await expect(panelFor(page).locator(".evidence-context mark")).toHaveText(
      "Exact saved excerpt.",
    );
  } finally {
    release();
    await page.unroute("**/research-jobs");
  }
  await page.route(
    "**/research-jobs/88888888-8888-4888-8888-888888888888/memo",
    (route) =>
      route.fulfill({
        status: 404,
        json: { detail: "Research job result not found" },
      }),
  );
  await page.evaluate(() => {
    history.pushState(
      {},
      "",
      "/workspace/jobs/88888888-8888-4888-8888-888888888888",
    );
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(panelFor(page)).toHaveCount(0);
  await expect(
    page.getByRole("heading", { name: "Saved company view", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("heading", { name: "Memo unavailable." }),
  ).toBeVisible();
});

for (const target of ["body cells", "far-right header", "raw text fallback"]) {
  test(`SEC citation opens at the saved ${target}`, async ({
    page,
    request,
  }) => {
    const caption = "Net sales by category (dollars in millions):";
    const sourceRows = [
      ["Category", "2026", "Change"],
      ["iPhone", "254,098", "21%"],
      ["Mac", "37,929", "13%"],
    ];
    const headerCitation = target === "far-right header";
    if (headerCitation) {
      sourceRows[0][0] = "A long source column heading ".repeat(4);
    }
    const prefix = "An earlier paragraph.\n".repeat(100);
    let cursor = prefix.length + caption.length + 1;
    const rows = sourceRows.map((row, rowIndex) =>
      row.map((text) => {
        const start = cursor;
        cursor += text.length + 3;
        return {
          text,
          header: rowIndex === 0,
          colspan: 1,
          rowspan: 1,
          start,
          end: start + text.length,
        };
      }),
    );
    const tableText = sourceRows.flat().join(" | ");
    const content = prefix + caption + "\n" + tableText + "\nThe note follows.";
    const excerpt = headerCitation ? "Change" : "iPhone | 254,098 | 21%";
    await openMemo(page, request, (memo) => {
      const passage = memo.cited_passages[0];
      if (!record(passage) || !record(passage.source))
        throw new Error("Missing citation fixture");
      passage.source.content = content;
      passage.exact_excerpt = excerpt;
      const start = content.indexOf(excerpt);
      passage.start_offset = start;
      passage.end_offset = start + excerpt.length;
    });
    await page.route(`**/memo/citations/${passageId}/tables`, (route) =>
      route.fulfill({
        json:
          target !== "raw text fallback"
            ? [
                {
                  start: prefix.length,
                  end: cursor - 3,
                  caption: {
                    start: prefix.length,
                    end: prefix.length + caption.length,
                  },
                  source_units: "Amounts in millions",
                  header_rows: 1,
                  rows,
                },
              ]
            : [],
      }),
    );

    const projected = page.waitForResponse((response) =>
      response.url().endsWith(`/memo/citations/${passageId}/tables`),
    );
    await page
      .getByRole("button", { name: "SEC citation 1", exact: true })
      .first()
      .click();
    await projected;

    const panel = panelFor(page);
    if (headerCitation) {
      const heading = panel
        .getByRole("columnheader", { name: "Change" })
        .locator("mark");
      await expect(heading).toHaveText(excerpt);
      await expect(heading).toBeInViewport();
    } else if (target === "body cells") {
      const table = panel.getByRole("table", { name: caption, exact: false });
      await expect(
        panel.getByText("Amounts in millions", { exact: true }),
      ).toBeInViewport();
      await expect(
        table.getByRole("columnheader", { name: "2026" }),
      ).toBeInViewport();
      await expect(
        table.getByRole("row", { name: "iPhone 254,098 21%" }).locator("mark"),
      ).toHaveText(["iPhone", "254,098", "21%"]);
      await expect(
        table.getByRole("cell", { name: "254,098" }),
      ).toBeInViewport();
      await expect(
        table.getByRole("row", { name: "Mac 37,929 13%" }).locator("mark"),
      ).toHaveCount(0);
      await expect(
        panel.getByRole("group", { name: "Citation lineage" }),
      ).toContainText("Source table");
      await panel.getByRole("button", { name: "Filing table" }).click();
      const cited = panel.getByRole("region", { name: "Cited filing table" });
      await expect(cited).not.toContainText("An earlier paragraph.");
      await expect(
        cited.getByRole("row", { name: "iPhone 254,098 21%" }).locator("mark"),
      ).toHaveText(["iPhone", "254,098", "21%"]);
      await panel.getByRole("button", { name: "Lineage" }).click();
    } else {
      await expect(panel.getByRole("table")).toHaveCount(0);
      await expect(panel.locator("mark")).toHaveText(excerpt);
      await expect(panel.locator("mark")).toBeInViewport();
      await expect(panel.locator(".evidence-context")).toContainText(content);
    }
    await expect(
      panel.getByRole("link", { name: "Open saved filing source" }),
    ).toBeVisible();
  });
}

test("saved line and grouped bar charts render inline and their points reopen owned financial evidence", async ({
  page,
  request,
}) => {
  await openMemo(page, request, chartMemo);
  await page.reload();
  await expect(
    page
      .getByRole("region", { name: "Saved company view." })
      .getByRole("figure", {
        name: "Free cash flow overtook net income in FY 2026.",
      }),
  ).toBeVisible();
  const line = memoArticle(page).getByRole("figure", {
    name: "Free cash flow overtook net income in FY 2026.",
  });
  await expect(
    line.getByRole("img", { name: "Line chart, USD, FY 2025 to FY 2026" }),
  ).toBeVisible();
  const bars = memoArticle(page).getByRole("figure", {
    name: "Cash generation and earnings in FY 2026.",
  });
  await expect(
    bars.getByRole("img", { name: /Grouped bar chart, USD/ }),
  ).toBeVisible();
  await expect(line.locator("xpath=preceding-sibling::*[1]")).toHaveText(
    "Operating cash generation improved.",
  );
  await expect(line.locator("xpath=following-sibling::*[1]")).toHaveText(
    "The closing year illustrates the change.",
  );
  await line.screenshot({
    path: "test-results/memo-line-chart.png",
    animations: "disabled",
  });
  await bars.screenshot({
    path: "test-results/memo-bar-chart.png",
    animations: "disabled",
  });
  await line.getByText("Values and sources").click();
  const table = line.getByRole("table");
  await expect(table.getByRole("row", { name: /FY 2025/ })).toContainText(
    "USD 112.01 billion",
  );
  await expect(table.getByRole("row", { name: /FY 2025/ })).toContainText(
    "USD 98.767 billion",
  );
  await expect(table.getByRole("row", { name: /FY 2026/ })).toContainText(
    "USD 132.175 billion",
  );
  const source = table.getByRole("button", {
    name: "Inspect Free cash flow, FY 2026, USD 136.056 billion",
  });
  await source.click();
  await expect(
    panelFor(page).getByRole("heading", { name: "Cash flow statement" }),
  ).toBeVisible();
  await expect(panelFor(page)).toContainText("2026-09-26");
  await expect(panelFor(page)).toContainText("USD 136.056 billion");
  await page.keyboard.press("Escape");
  await expect(source).toBeFocused();
});

test("invalid, ambiguous, missing and foreign chart references leave the memo readable", async ({
  page,
  request,
}) => {
  await openMemo(page, request, (memo) => {
    const valid = chartMemo(memo);
    memo.charts = [
      valid,
      { ...valid, id: "duplicate" },
      { ...valid, id: "duplicate", series: null },
      {
        ...valid,
        id: "foreign",
        series: [
          {
            metric: "net_income",
            points: valid.series[0].points.map((point) => ({
              ...point,
              evidence_id: setId,
            })),
          },
        ],
      },
      { ...valid, id: "repeat-marker" },
      { ...valid, id: "invalid", series: [] },
    ];
    memo.research_memo +=
      "\n\n[[chart:duplicate]]\n\n[[chart:foreign]]\n\n[[chart:missing]]\n\n[[chart:repeat-marker]]\n\n[[chart:repeat-marker]]\n\n[[chart:invalid]]\n\n[[chart:bad/id]]\n\nFurther reading.";
    memo.assumptions[0].premise = "[[chart:cash-vs-earnings]]";
  });
  await expect(memoArticle(page).getByRole("figure")).toHaveCount(1);
  await expect(page.locator(".memo-prose")).not.toContainText("[[chart:");
  await expect(page.getByText("Further reading.")).toBeVisible();
  await expect(page.locator(".assumption-list")).toContainText(
    "[[chart:cash-vs-earnings]]",
  );
});

test("chart axes, points, and evidence share published units and retain the historical ratio fallback", async ({
  page,
  request,
}) => {
  await openMemo(page, request, (memo) => {
    const points = [2021, 2024, 2025].map((year, index) => ({
      period: `FY ${year}`,
      period_end: `${year}-09-30`,
      value: [1.1, 1.2, 2][index],
      evidence_id: `70000000-0000-4000-8000-00000000000${index}`,
    }));
    memo.cited_financial_evidence = points.map((point) => ({
      id: point.evidence_id,
      set_id: setId,
      kind: "statement",
      display_units: {
        fraction: { liquidity_multiple: "multiple", net_margin: "percent" },
      },
      observation: {
        kind: "key_metrics",
        symbol: "TEST",
        period: "FY",
        fiscal_year: Number(point.period.slice(-4)),
        fiscal_period_end: point.period_end,
        key_line_items: {
          current_ratio: point.value,
          liquidity_multiple: point.value,
          net_margin: point.value,
        },
        metric_units: {
          current_ratio: "fraction",
          liquidity_multiple: "fraction",
          net_margin: "fraction",
        },
      },
    }));
    const chart = { type: "line", unit: "fraction", currency: null };
    memo.research_memo =
      "# Saved company view\n\n[[chart:liquidity]]\n\n[[chart:multiple]]\n\n[[chart:percent]]";
    memo.charts = [
      {
        ...chart,
        id: "liquidity",
        caption: "Liquidity across fiscal years.",
        series: [{ metric: "current_ratio", points }],
      },
      {
        ...chart,
        id: "multiple",
        display_unit: "multiple",
        caption: "Reported liquidity multiples.",
        series: [{ metric: "liquidity_multiple", points }],
      },
      {
        ...chart,
        id: "percent",
        display_unit: "percent",
        caption: "Reported net margins.",
        series: [{ metric: "net_margin", points }],
      },
    ];
  });
  const figure = memoArticle(page).getByRole("figure", {
    name: "Liquidity across fiscal years.",
  });
  const plot = figure.getByRole("img", {
    name: "Line chart, Times, FY 2021 to FY 2025",
  });
  const [first, middle, last] = await plot
    .locator("circle")
    .evaluateAll((points) =>
      points.map((point) => Number(point.getAttribute("cx"))),
    );
  expect((middle - first) / (last - first)).toBeCloseTo(0.75, 2);
  await figure.getByText("Values and sources").click();
  await figure
    .getByRole("button", { name: "Inspect Current ratio, FY 2025, 2×" })
    .click();
  await expect(
    panelFor(page)
      .getByRole("heading", { name: "Current ratio", exact: true })
      .locator(".."),
  ).toContainText("2×");
  await page.keyboard.press("Escape");

  for (const [caption, axis, metric, value] of [
    ["Reported liquidity multiples.", "Times", "Liquidity multiple", "2×"],
    ["Reported net margins.", "Percent", "Net margin", "200%"],
  ]) {
    const published = memoArticle(page).getByRole("figure", { name: caption });
    const plot = published.getByRole("img", {
      name: `Line chart, ${axis}, FY 2021 to FY 2025`,
    });
    await expect(plot.getByText(value, { exact: true })).toHaveCount(1);
    await expect(plot.locator("circle title").last()).toHaveText(
      `${metric}, FY 2025: ${value}`,
    );
    await published.getByText("Values and sources").click();
    await published
      .getByRole("button", { name: `Inspect ${metric}, FY 2025, ${value}` })
      .click();
    const measure = panelFor(page).getByRole("heading", {
      name: metric,
      exact: true,
    });
    await expect(measure.locator("..")).toContainText(value);
    await page.keyboard.press("Escape");
  }
});
