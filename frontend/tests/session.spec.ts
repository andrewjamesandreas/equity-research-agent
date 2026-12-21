import { expect, test } from "@playwright/test";
import type { APIRequestContext, Page } from "@playwright/test";
import { apiURL, baseURL } from "./server-config";

interface Credentials {
  id: string;
  username: string;
  password: string;
}

async function provision(
  request: APIRequestContext,
  tickers: string[] = [],
  requirePasswordChange = false,
): Promise<Credentials> {
  const response = await request.post(`${apiURL}/__test/provision`, {
    data: { tickers, require_password_change: requirePasswordChange },
  });
  expect(response.ok()).toBeTruthy();
  const result: unknown = await response.json();
  if (
    typeof result !== "object" ||
    result === null ||
    !("id" in result) ||
    typeof result.id !== "string" ||
    !("username" in result) ||
    typeof result.username !== "string" ||
    !("password" in result) ||
    typeof result.password !== "string"
  )
    throw new Error("Invalid fixture credentials");
  return {
    id: result.id,
    username: result.username,
    password: result.password,
  };
}

async function signIn(page: Page, credentials: Credentials) {
  await page.goto("/sign-in");
  await page.getByLabel("Username", { exact: true }).fill(credentials.username);
  await page.getByLabel("Password", { exact: true }).fill(credentials.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
}

test("keyboard skip link moves past the header to the actual page content", async ({
  page,
}) => {
  await page.goto("/sign-in");
  await expect(page.getByLabel("Username", { exact: true })).toBeVisible();
  await expect(page.locator("html")).toHaveCSS(
    "background-color",
    "rgb(245, 246, 248)",
  );
  await expect(
    page.getByRole("link", { name: "Research Desk home" }),
  ).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(
    page.getByRole("link", { name: "Skip to content" }),
  ).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("main")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByLabel("Username", { exact: true })).toBeFocused();
});

test("invited first login replaces its password and restores an owned collection", async ({
  page,
  request,
  context,
}) => {
  const credentials = await provision(
    request,
    ["AAPL", "MSFT", "GOOG", "NVDA"],
    true,
  );
  await page.goto("/");
  await expect(
    page.getByRole("heading", {
      level: 1,
      name: "The iPhone cycle still sets the pace",
    }),
  ).toBeVisible();
  await page.screenshot({
    path: "test-results/landing-desktop.png",
    fullPage: false,
    animations: "disabled",
  });
  await page.goto("/workspace/custom?ticker=AAPL");
  await expect(page).toHaveURL(/\/sign-in$/);
  await page.getByLabel("Username", { exact: true }).fill(credentials.username);
  await page.getByLabel("Password", { exact: true }).fill("incorrect-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText(
    "username or password is incorrect",
  );
  await page.getByLabel("Password", { exact: true }).fill(credentials.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page).toHaveURL(/\/change-password$/);
  expect((await page.request.get(`${baseURL}/research-jobs`)).status()).toBe(
    403,
  );
  await page
    .getByLabel("Current password", { exact: true })
    .fill(credentials.password);
  await page
    .getByLabel("New password", { exact: true })
    .fill("new-private-password");
  await page
    .getByLabel("Confirm new password", { exact: true })
    .fill("does-not-match");
  await page
    .getByRole("button", { name: "Save password and continue" })
    .click();
  await expect(page.getByRole("alert")).toHaveText(
    "The new passwords do not match.",
  );
  await page
    .getByLabel("Confirm new password", { exact: true })
    .fill("new-private-password");
  await page
    .getByRole("button", { name: "Save password and continue" })
    .click();
  await expect(page).toHaveURL("/workspace/custom?ticker=AAPL");
  await expect(page.locator("#custom-ticker")).toHaveValue("AAPL");
  await page.getByRole("link", { name: "← Workspace", exact: true }).click();
  await expect(page.getByRole("table")).toContainText("AAPL");
  for (const status of ["Pending", "Running", "Completed", "Failed"])
    await expect(
      page.getByRole("cell").getByText(status, { exact: true }),
    ).toBeVisible();
  await page.screenshot({
    path: "test-results/workspace-desktop.png",
    fullPage: true,
    animations: "disabled",
  });
  await page.reload();
  await expect(page.getByRole("table")).toContainText("NVDA");
  const cookie = (await context.cookies()).find(
    (entry) => entry.name === "__Host-research_session",
  );
  expect(cookie).toMatchObject({
    httpOnly: true,
    secure: true,
    sameSite: "Strict",
    path: "/",
  });
  expect(
    await page.evaluate(() => ({
      cookies: document.cookie,
      local: localStorage.length,
      session: sessionStorage.length,
    })),
  ).toEqual({ cookies: "", local: 0, session: 0 });
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/sign-in$/);
  await signIn(page, { ...credentials, password: "new-private-password" });
  await expect(page.getByRole("table")).toContainText("AAPL");
});

test("logout revokes the cookie and a different account never sees previous history", async ({
  page,
  request,
  context,
}) => {
  const first = await provision(request, ["AAPL"]);
  const second = await provision(request, ["MSFT"]);
  await signIn(page, first);
  await expect(page.getByRole("table")).toContainText("AAPL");
  const staleCookies = await context.cookies();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/sign-in$/);
  await expect(page.getByText("AAPL", { exact: true })).toHaveCount(0);
  const replay = await request.get(`${baseURL}/auth/session`, {
    headers: {
      Cookie: staleCookies
        .map((entry) => `${entry.name}=${entry.value}`)
        .join("; "),
    },
  });
  expect(replay.status()).toBe(401);
  await signIn(page, second);
  await expect(page.getByRole("table")).toContainText("MSFT");
  await expect(page.getByText("AAPL", { exact: true })).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("table")).toContainText("MSFT");
  await page.goBack();
  await expect(page.getByText("AAPL", { exact: true })).toHaveCount(0);
});

test("expired sessions clear private state and require authentication again", async ({
  page,
  request,
}) => {
  const credentials = await provision(request, ["AAPL"]);
  await signIn(page, credentials);
  await expect(page.getByRole("table")).toContainText("AAPL");
  expect(
    (
      await request.post(`${apiURL}/__test/expire-sessions`, {
        data: { user_id: credentials.id },
      })
    ).ok(),
  ).toBeTruthy();
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page).toHaveURL(/\/sign-in$/);
  await expect(page.getByRole("status")).toContainText(
    "Your session has ended",
  );
  await expect(page.getByText("AAPL", { exact: true })).toHaveCount(0);
  await page.goto("/workspace");
  await expect(page).toHaveURL(/\/sign-in$/);
});

test("history failure retries, empty state and mobile layout remain usable", async ({
  page,
  request,
}) => {
  const credentials = await provision(request);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/research-jobs", (route) =>
    route.fulfill({
      status: 503,
      json: { detail: "History temporarily unavailable." },
    }),
  );
  await signIn(page, credentials);
  await expect(page.getByRole("alert")).toContainText(
    "History temporarily unavailable",
  );
  await page.unroute("**/research-jobs");
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(
    page.getByRole("heading", { name: "Your research starts here." }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign out" })).toBeHidden();
  await page.getByRole("button", { name: "Menu" }).click();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByLabel("Username", { exact: true })).toBeVisible();
  await page.screenshot({
    path: "test-results/sign-in-mobile.png",
    fullPage: true,
    animations: "disabled",
  });
});

test("session service failure recovers without exposing private content", async ({
  page,
  request,
}) => {
  const credentials = await provision(request, ["NVDA"]);
  await signIn(page, credentials);
  await expect(page.getByRole("table")).toContainText("NVDA");
  await page.route("**/auth/session", (route) =>
    route.fulfill({
      status: 503,
      json: { detail: "Session check unavailable." },
    }),
  );
  await page.reload();
  await expect(page.getByRole("alert")).toContainText(
    "Session check unavailable",
  );
  await expect(page.getByText("NVDA", { exact: true })).toHaveCount(0);
  await page.unroute("**/auth/session");
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("table")).toContainText("NVDA");
});

test("public signup stays rejected and mutations enforce the exact browser origin", async ({
  request,
}) => {
  expect(
    (
      await request.post(`${apiURL}/auth/register`, {
        data: {
          username: "public-user",
          email: "public@example.invalid",
          password: "never-created",
        },
      })
    ).status(),
  ).toBe(403);
  const credentials = await provision(request);
  expect(
    (
      await request.post(`${apiURL}/auth/session`, {
        headers: { Origin: "https://untrusted.example" },
        form: {
          username: credentials.username,
          password: credentials.password,
        },
      })
    ).status(),
  ).toBe(403);
  expect(
    (
      await request.post(`${apiURL}/auth/session`, {
        headers: { Origin: baseURL },
        form: {
          username: credentials.username,
          password: credentials.password,
        },
      })
    ).status(),
  ).toBe(200);
});
