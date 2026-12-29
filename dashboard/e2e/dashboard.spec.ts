import { expect, test, type Page } from "@playwright/test";

const CONTROLLER = "http://127.0.0.1:8190";

async function signIn(page: Page, token: string, path = "/p/pilot") {
  await page.goto("/");
  await page.getByLabel("Operator token").fill(token);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL(path);
}

test.beforeEach(({ page }) => {
  page.on("pageerror", (error) => {
    throw error;
  });
  page.on("console", (message) => {
    // Without a style or script the policy refused, which would otherwise pass unseen.
    if (message.text().includes("Content Security Policy")) throw new Error(message.text());
  });
});

test("a page needs a sign-in, and a wrong token is refused", async ({ page, request }) => {
  await signIn(page, "wrong", "/sign-in");
  await expect(page.getByText("No answer from the controller of away")).toBeVisible();
  await page.goto("/p/pilot/tasks/FZ-002");
  await expect(page).toHaveURL(/sign-in/);
  expect((await request.get("/p/pilot/version")).status()).toBe(401);
});

test("the session is out of reach of scripts and ends at sign-out", async ({ page, context }) => {
  await signIn(page, "demo-approve");
  await expect(page.getByRole("heading", { name: "Board" })).toBeVisible();
  const cookie = (await context.cookies()).find((c) => c.name === "forgez_pilot")!;
  expect(cookie).toMatchObject({ httpOnly: true, sameSite: "Lax" });
  expect(cookie.value).not.toContain("demo-approve");
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/sign-in/);
  await context.addCookies([cookie]);
  await page.goto("/p/pilot");
  await expect(page).toHaveURL(/sign-in/);
});

test("the board, a task and the usage page fit a phone", async ({ page }) => {
  await signIn(page, "demo-read");
  const pages = ["", "/approvals", "/releases", "/usage"];
  for (const path of [...pages, "/tasks/FZ-002", "/tasks/FZ-006", "/releases/R-002"]) {
    await page.goto(`/p/pilot${path}`);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    const wider = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    expect(wider, path).toBeLessThanOrEqual(0);
  }
});

test("the usage page compares the models of a role", async ({ page }) => {
  await signIn(page, "demo-read");
  await page.goto("/p/pilot/usage");
  const developer = page.getByRole("table", { name: "Developer" });
  // The first task's code failed CI once, and both of its runs were paid for.
  await expect(developer.getByRole("row", { name: /anthropic\/developer Paid/ })).toContainText(
    "1 of 2",
  );
  await expect(developer.getByText("next in line")).toHaveCount(1);
  await expect(page.getByRole("table", { name: "QA" })).toContainText("Subscription");
});

test("a finished task shows its evidence and its runs", async ({ page }) => {
  await signIn(page, "demo-read");
  await page.getByRole("link", { name: /^FZ-002/ }).click();
  await expect(page.getByText(/^100.00 against 99.99 raised/)).toBeVisible();
  await expect(page.getByText("QA added tests/test_qa_rounding.py.")).toBeVisible();
  await expect(page.getByRole("listitem").filter({ hasText: "Bench / test" })).toContainText(
    "Passed",
  );
  await expect(page.getByRole("link", { name: "Review in Gitea" })).toHaveAttribute(
    "href",
    "http://gitea.test/products/pilot/pulls/2",
  );
  await page.getByText("Run 4 in detail").click();
  await expect(
    page.getByText("61,000 tokens in").or(page.getByText("61K tokens in")),
  ).toBeVisible();
});

test("a running task shows what its agent does", async ({ page }) => {
  await signIn(page, "demo-read");
  await page.goto("/p/pilot/tasks/FZ-006");
  await expect(page.getByLabel("Latest steps of the agent")).toContainText("billing/invoice.py");
});

test("read access has no commands", async ({ page }) => {
  await signIn(page, "demo-read");
  await page.goto("/p/pilot/approvals");
  await expect(page.getByText("Someone with approve access has to approve this")).toBeVisible();
  // Only signing out is left.
  await expect(page.getByRole("button")).toHaveCount(1);
});

test("a release is judged with its evidence, and approved for its exact commit", async ({
  page,
  request,
}) => {
  await signIn(page, "demo-work");
  await page.getByRole("link", { name: "Releases" }).click();
  await expect(page.getByRole("link", { name: /R-001/ })).toContainText("Approved for release");
  await page.getByRole("link", { name: /R-002/ }).click();
  await expect(page.getByText("Someone with approve access has to decide.")).toBeVisible();
  await expect(page.getByRole("listitem").filter({ hasText: "Opens /login" })).toContainText(
    "Passed",
  );
  await expect(page.getByText("forge_pilot.patches.clean_title")).toBeVisible();
  await expect(page.getByRole("link", { name: "Open staging" })).toHaveAttribute(
    "href",
    "https://staging.test",
  );
  await page.getByRole("button", { name: "Sign out" }).click();

  await signIn(page, "demo-approve");
  await page.getByRole("link", { name: /Approvals/ }).click();
  await page.getByRole("link", { name: /R-002/ }).click();
  await page.locator("summary", { hasText: "Reject it" }).click();
  await page.getByLabel("What is wrong").fill("The logo is too small.");
  await page.getByRole("button", { name: "Reject this release" }).click();
  await expect(page.getByLabel("Now").getByText("The logo is too small.")).toBeVisible();
  const headers = { Authorization: "Bearer demo-approve" };
  const release = await (await request.get(`${CONTROLLER}/releases/2`, { headers })).json();
  expect(release).toMatchObject({ state: "REJECTED", decided_by: "rahul" });
});

test("a page follows what others do", async ({ page, request }) => {
  await signIn(page, "demo-read");
  await expect(page.getByText("Agents start work as soon as a task is approved.")).toBeVisible();
  const headers = { Authorization: "Bearer demo-approve" };
  await request.post(`${CONTROLLER}/project/pause`, { headers });
  await expect(page.getByText("Runs in progress continue")).toBeVisible({ timeout: 8000 });
  await request.post(`${CONTROLLER}/project/resume`, { headers });
});

test("write a draft, approve it, and answer the lead's question", async ({ page, request }) => {
  await signIn(page, "demo-approve");
  await page.getByRole("link", { name: "New task" }).click();
  await page.getByLabel("Title").fill("Sort the <b>price</b> list");
  await page.getByLabel("What should change").fill("Sort by name.");
  await page.getByLabel("It is done when").fill("- Names are in order\n2. Case is ignored\n");
  await page.getByRole("button", { name: "Save draft" }).click();
  await expect(page.getByRole("heading", { name: "Sort the <b>price</b> list" })).toBeVisible();
  await expect(page.getByText("Case is ignored")).toBeVisible();
  await page.getByRole("button", { name: "Approve and start" }).click();
  await expect(page.getByText("Waiting for an agent")).toBeVisible();

  // Someone else releases the task while this person writes. The refusal must not lose the note.
  await page.goto("/p/pilot/tasks/FZ-003");
  await page.route("**/version", (route) => route.abort());
  await page.getByLabel("Note for the agents").fill("On the day after.");
  const headers = { Authorization: "Bearer demo-approve" };
  await request.post(`${CONTROLLER}/tasks/3/retry`, { headers, data: { note: "first" } });
  await page.getByRole("button", { name: "Run the agent again" }).click();
  await expect(page.getByText("Waiting for an agent")).toBeVisible();
  await expect(page.getByText("Your note was not sent: On the day after.")).toBeVisible();
  const task = await (await request.get(`${CONTROLLER}/tasks/3`, { headers })).json();
  expect(task.reason).toBe("first");
});

test("the controller refuses what the page would not offer", async ({ page, request }) => {
  await signIn(page, "demo-approve");
  await page.goto("/p/pilot/approvals");
  const draft = page.getByRole("article").filter({ hasText: "FZ-005" });
  // The same page, now with a session that may only read.
  const session = await request.post(`${CONTROLLER}/sessions`, {
    headers: { Authorization: "Bearer demo-read" },
  });
  const { token } = await session.json();
  await page
    .context()
    .addCookies([{ name: "forgez_pilot", value: token, url: "http://127.0.0.1:3100" }]);
  await draft.getByRole("button", { name: "Approve and start" }).click();
  await expect(
    page.getByText("guest has read access to pilot, and this needs approve"),
  ).toBeVisible();
});

test("a command from another site is refused", async ({ page }) => {
  await signIn(page, "demo-approve");
  await page.goto("/p/pilot/tasks/FZ-004");
  const sent = page.waitForRequest((r) => r.method() === "POST");
  await page.getByRole("button", { name: "Pause", exact: true }).click();
  const real = await sent;
  await expect(page.getByRole("button", { name: "Resume" })).toBeVisible();
  const forged = await page.request.post(real.url(), {
    headers: { ...(await real.allHeaders()), origin: "https://evil.example" },
    data: real.postDataBuffer()!,
  });
  expect(forged.ok()).toBe(false);
  await page.reload();
  await expect(page.getByRole("button", { name: "Resume" })).toBeVisible();
});

test("the page says so when the connection is gone", async ({ page }) => {
  await signIn(page, "demo-read");
  await expect(page.getByRole("heading", { name: "Board" })).toBeVisible();
  await page.route("**/version", (route) => route.fulfill({ status: 503 }));
  await expect(page.getByText("No connection to the controller")).toBeVisible({ timeout: 8000 });
  await expect(page.getByRole("heading", { name: "Board" })).toBeVisible();
});

test("stopping every agent takes two taps", async ({ page }) => {
  await signIn(page, "demo-approve");
  await page.locator("summary", { hasText: "Stop every agent" }).click();
  await expect(page.getByText("This ends every agent run now")).toBeVisible();
  await page.getByRole("button", { name: "Stop every agent" }).click();
  await expect(page.getByText("Emergency stop")).toBeVisible();
  await page.getByRole("button", { name: "Resume the project" }).click();
  await expect(page.getByText("Agents start work as soon as a task is approved.")).toBeVisible();
});

test("a task that needs the files of another says so", async ({ page }) => {
  await signIn(page, "demo-read");
  await expect(page.getByRole("link", { name: /FZ-007/ })).toContainText(
    "Waits for FZ-002 to be merged",
  );
  await page.goto("/p/pilot/tasks/FZ-007");
  await expect(page.getByText(/^Waits for FZ-002 to be merged/)).toBeVisible();
  await page.goto("/p/pilot/usage");
  await expect(page.getByText(/of \$40\.00 spent this month/)).toBeVisible();
});
