import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../src/App";

const TOKEN = "test-token";

const stats = {
  jobs: { total: 3, by_status: { retrying: 0, completed: 2, skipped: 0, dead: 1 } },
  reviews: { total: 2, posted: 1, sample: 1, truncated: 1 },
  findings: { total: 4, info: 1, warning: 1, error: 2 },
  average_duration_ms: 1380,
};

function job(id: number, extra: Record<string, unknown> = {}) {
  return {
    id,
    delivery_id: `delivery-${id}`,
    repo: "octo-org/example",
    pr_number: id,
    head_sha: "abcdef0123456789abcdef0123456789abcdef01",
    action: "opened",
    status: "completed",
    attempts: 1,
    enqueued_at: "2026-12-16T10:00:00Z",
    started_at: "2026-12-16T10:00:00.120000Z",
    finished_at: "2026-12-16T10:00:01.500000Z",
    duration_ms: 1380,
    error: null,
    review: null,
    ...extra,
  };
}

const shortReview = {
  reviewer: "stub",
  model: null,
  posted: false,
  sample: true,
  truncated: true,
  created_at: "2026-12-16T10:00:01.510000Z",
  findings: { total: 1, info: 0, warning: 0, error: 1 },
  failed_files_count: 1,
  dropped_files_count: 3,
};

function fullReview(extra: Record<string, unknown> = {}) {
  const { findings: counts, ...rest } = shortReview;
  return {
    ...rest,
    finding_counts: counts,
    summary: "One problem found.",
    findings: [{ file: "a.py", line: 3, severity: "error", comment: "Division by zero." }],
    failed_files: ["c.py (HTTP 503)"],
    dropped_files: ["big.bin"],
    more_dropped_files: true,
    ...extra,
  };
}

type Route = (url: URL) => { status?: number; body: unknown } | undefined;

/**
 * Replaces fetch. A request is allowed with the right bearer token, or, when
 * `session` is set, with credentials "same-origin" and no Authorization header
 * (the HttpOnly cookie, which a page cannot see). Otherwise it is a 401.
 */
function fakeApi(route: Route, session?: { login: string }) {
  const state: { session: string | null; loggedOut: number } = {
    session: session ? session.login : null,
    loggedOut: 0,
  };
  const fake = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://dashboard.test");
    const sent = new Headers(init?.headers).get("Authorization");
    const cookie = sent === null && state.session !== null && init?.credentials === "same-origin";
    if (url.pathname === "/auth/logout") {
      const header = new Headers(init?.headers).get("X-Requested-With");
      if (init?.method !== "POST" || header !== "reviewloop") {
        return new Response("{}", { status: 403 });
      }
      state.session = null;
      state.loggedOut += 1;
      return new Response("{}", { status: 200 });
    }
    if (url.pathname === "/auth/me") {
      if (cookie) return new Response(JSON.stringify({ login: state.session }), { status: 200 });
      return new Response("{}", { status: 401 });
    }
    const answer =
      sent !== `Bearer ${TOKEN}` && !cookie
        ? { status: 401, body: { error: "unauthorized" } }
        : (route(url) ?? { status: 404, body: { error: "not found" } });
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  });
  vi.stubGlobal("fetch", fake);
  return Object.assign(fake, { state });
}

function api(items: unknown[], detail?: unknown): Route {
  return (url) => {
    if (url.pathname === "/api/stats") return { body: stats };
    if (url.pathname === "/api/reviews") return { body: { items, next_before: null } };
    if (detail && /^\/api\/reviews\/\d+$/.test(url.pathname)) return { body: detail };
    return undefined;
  };
}

async function enterToken(token: string) {
  fireEvent.change(await screen.findByLabelText("Or use the API token"), { target: { value: token } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
}

function signedIn() {
  sessionStorage.setItem("reviewloop.token", TOKEN);
  return render(<App />);
}

beforeEach(() => sessionStorage.clear());
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("token", () => {
  it("asks for the token and sends nothing to /api without one", async () => {
    const fake = fakeApi(api([]));
    render(<App />);
    const field = await screen.findByLabelText("Or use the API token");
    expect(field.getAttribute("type")).toBe("password");
    for (const [url] of fake.mock.calls) expect(String(url)).toBe("/auth/me");
  });

  it("keeps the token in sessionStorage only and sends it as a header", async () => {
    const fake = fakeApi(api([job(1)]));
    render(<App />);
    await enterToken(`  ${TOKEN}  `);
    await screen.findByText("delivery-1");
    expect(sessionStorage.getItem("reviewloop.token")).toBe(TOKEN);
    expect(localStorage.length).toBe(0);
    for (const [url] of fake.mock.calls) expect(String(url)).not.toContain(TOKEN);
    expect(document.body.innerHTML).not.toContain(TOKEN);
  });

  it("goes back to the token entry on a wrong token", async () => {
    fakeApi(api([job(1)]));
    render(<App />);
    await enterToken("wrong");
    expect((await screen.findByRole("alert")).textContent).toContain("refused");
    expect(await screen.findByLabelText("Or use the API token")).toHaveProperty("value", "");
    expect(sessionStorage.getItem("reviewloop.token")).toBeNull();
  });

  it("goes back to the token entry when a later request is a 401", async () => {
    let expired = false;
    fakeApi((url) =>
      expired ? { status: 401, body: { error: "unauthorized" } } : api([job(1)])(url),
    );
    signedIn();
    const open = await screen.findByRole("button", { name: "Open review 1" });
    expired = true;
    fireEvent.click(open);
    await screen.findByLabelText("Or use the API token");
    expect(sessionStorage.getItem("reviewloop.token")).toBeNull();
  });

  it("refuses a token that cannot be sent in a header", async () => {
    const fake = fakeApi(api([]));
    render(<App />);
    await enterToken("tok€n");
    expect(screen.getByRole("alert").textContent).toContain("characters");
    for (const [url] of fake.mock.calls) expect(String(url)).toBe("/auth/me");
  });

  it("signs out", async () => {
    fakeApi(api([job(1)]));
    signedIn();
    await screen.findByText("delivery-1");
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(await screen.findByLabelText("Or use the API token")).toBeTruthy();
    expect(screen.queryByText("delivery-1")).toBeNull();
    expect(sessionStorage.length).toBe(0);
  });
});

describe("sign in with GitHub", () => {
  it("offers a button that goes to /auth/login, next to the token entry", async () => {
    fakeApi(api([]));
    render(<App />);
    const link = await screen.findByRole("link", { name: "Sign in with GitHub" });
    expect(link.getAttribute("href")).toBe("/auth/login");
    expect(screen.getByLabelText("Or use the API token")).toBeTruthy();
  });

  it("shows who is signed in by the session cookie, without any token in the page", async () => {
    const fake = fakeApi(api([job(1)]), { login: "Octo-Dev" });
    render(<App />);
    await screen.findByText("delivery-1");
    expect(screen.getByText("Signed in as Octo-Dev")).toBeTruthy();
    // Nothing readable is stored, and no Authorization header is sent.
    expect(sessionStorage.length).toBe(0);
    expect(localStorage.length).toBe(0);
    expect(document.cookie).toBe("");
    for (const [, init] of fake.mock.calls) {
      expect(new Headers(init?.headers).get("Authorization")).toBeNull();
      expect(init?.credentials).toBe("same-origin");
    }
  });

  it("signs out of a session on the server, with the header a form cannot send", async () => {
    const fake = fakeApi(api([job(1)]), { login: "octo" });
    render(<App />);
    await screen.findByText("delivery-1");
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await screen.findByRole("link", { name: "Sign in with GitHub" });
    expect(screen.queryByText("delivery-1")).toBeNull();
    await waitFor(() => expect(fake.state.loggedOut).toBe(1));
    const call = fake.mock.calls.find(([url]) => String(url) === "/auth/logout");
    expect(call?.[1]?.method).toBe("POST");
  });

  it("goes back to the sign-in screen when the session ends", async () => {
    const fake = fakeApi(api([job(1)]), { login: "octo" });
    render(<App />);
    const open = await screen.findByRole("button", { name: "Open review 1" });
    fake.state.session = null;
    fireEvent.click(open);
    expect((await screen.findByRole("alert")).textContent).toContain("sign-in has ended");
    expect(screen.getByRole("link", { name: "Sign in with GitHub" })).toBeTruthy();
  });

  it("token mode never calls the logout endpoint and clears sessionStorage", async () => {
    const fake = fakeApi(api([job(1)]));
    signedIn();
    await screen.findByText("delivery-1");
    expect(screen.getByText("Signed in with a token")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await screen.findByRole("link", { name: "Sign in with GitHub" });
    expect(sessionStorage.length).toBe(0);
    expect(fake.state.loggedOut).toBe(0);
    for (const [, init] of fake.mock.calls) expect(init?.credentials).not.toBe("same-origin");
  });

  it("does not trust the page text of a login: it is rendered as text", async () => {
    fakeApi(api([]), { login: "<img src=x onerror=alert(1)>" });
    const { container } = render(<App />);
    await screen.findByText(/Signed in as/);
    expect(container.querySelector("img")).toBeNull();
  });
});

describe("list and stats", () => {
  it("shows jobs with and without a review, with their markers", async () => {
    fakeApi(api([job(2, { review: shortReview }), job(1, { status: "dead" })]));
    signedIn();
    const reviewed = (await screen.findByText("delivery-2")).closest("tr")!;
    for (const text of ["completed", "stub", "sample diff", "truncated", "not posted"]) {
      expect(within(reviewed).getByText(text)).toBeTruthy();
    }
    expect(reviewed.textContent).toContain("1 error");
    expect(reviewed.textContent).toContain("1 failed");
    expect(reviewed.textContent).toContain("3 dropped");
    const bare = screen.getByText("delivery-1").closest("tr")!;
    expect(within(bare).getByText("dead")).toBeTruthy();
    expect(within(bare).getByText("no review")).toBeTruthy();
  });

  it("shows the stats", async () => {
    fakeApi(api([]));
    signedIn();
    const region = await screen.findByRole("region", { name: "Statistics" });
    await within(region).findByText("1.4 s");
    expect(region.textContent).toContain("Jobs3");
    expect(region.textContent).toContain("2 completed");
    expect(region.textContent).toContain("1 dead");
    expect(region.textContent).toContain("1 posted");
    expect(region.textContent).toContain("2 error");
  });

  it("says when there is nothing yet", async () => {
    fakeApi(api([]));
    signedIn();
    expect(await screen.findByText("No jobs recorded yet.")).toBeTruthy();
  });

  it("pages to older jobs and back", async () => {
    const fake = fakeApi((url) => {
      if (url.pathname === "/api/stats") return { body: stats };
      if (url.searchParams.get("before") === "5") {
        return { body: { items: [job(4)], next_before: null } };
      }
      return { body: { items: [job(5)], next_before: 5 } };
    });
    signedIn();
    await screen.findByText("delivery-5");
    const newer = () => screen.getByRole("button", { name: "Newer" });
    const older = () => screen.getByRole("button", { name: "Older" });
    expect(newer()).toHaveProperty("disabled", true);
    fireEvent.click(older());
    await screen.findByText("delivery-4");
    expect(screen.queryByText("delivery-5")).toBeNull();
    expect(older()).toHaveProperty("disabled", true);
    fireEvent.click(newer());
    await screen.findByText("delivery-5");
    expect(fake.mock.calls.map(([url]) => String(url))).toContain("/api/reviews?limit=20&before=5");
  });

  it("reports an unavailable API and can try again", async () => {
    let down = true;
    fakeApi((url) =>
      down ? { status: 503, body: { error: "database unavailable" } } : api([job(1)])(url),
    );
    signedIn();
    const alerts = await screen.findAllByRole("alert");
    expect(alerts.map((a) => a.textContent).join()).toContain("database unavailable");
    expect(sessionStorage.getItem("reviewloop.token")).toBe(TOKEN);
    down = false;
    for (const button of screen.getAllByRole("button", { name: "Try again" })) {
      fireEvent.click(button);
    }
    expect(await screen.findByText("delivery-1")).toBeTruthy();
  });
});

describe("detail", () => {
  async function openDetail(detail: unknown) {
    fakeApi(api([job(1, { review: shortReview })], detail));
    const view = signedIn();
    fireEvent.click(await screen.findByRole("button", { name: "Open review 1" }));
    await screen.findByRole("heading", { name: /Job 1/ });
    return view;
  }

  it("shows findings, failed and dropped files and the markers", async () => {
    const { container } = await openDetail(job(1, { review: fullReview() }));
    for (const text of [
      "One problem found.",
      "Division by zero.",
      "a.py:3",
      "c.py (HTTP 503)",
      "big.bin",
    ]) {
      expect(screen.getByText(text)).toBeTruthy();
    }
    expect(container.textContent).toContain("built-in sample diff");
    expect(container.textContent).toContain("only part of the diff");
    expect(container.textContent).toContain("Not posted to GitHub");
    expect(container.textContent).toContain("Dropped files (3)");
    expect(container.textContent).toContain("there may be more");
  });

  it("says when sample and truncated are unknown", async () => {
    const { container } = await openDetail(
      job(1, { review: fullReview({ sample: null, truncated: null, posted: true }) }),
    );
    expect(container.textContent).toContain("not recorded");
    expect(container.textContent).not.toContain("Not posted to GitHub");
  });

  it("shows a job without a review, with its error", async () => {
    await openDetail(job(1, { status: "dead", attempts: 3, error: "boom" }));
    expect(screen.getByText("boom")).toBeTruthy();
    expect(screen.getByText("This job has no review.")).toBeTruthy();
  });

  it("returns to the list", async () => {
    await openDetail(job(1, { review: fullReview() }));
    fireEvent.click(screen.getByRole("button", { name: "Back to the list" }));
    expect(await screen.findByText("delivery-1")).toBeTruthy();
  });

  it("renders hostile text as text", async () => {
    const hostile = [
      "<img src=x onerror=alert(1)>",
      "<script>window.pwned = true</script>",
      '<a href="javascript:alert(2)">click</a>',
      "[link](javascript:alert(3))",
      '"><iframe src=//evil.test></iframe>',
      "&lt;b&gt;",
      "<style>body{display:none}</style>",
    ];
    const detail = job(1, {
      repo: hostile[0],
      delivery_id: hostile[1],
      action: hostile[4],
      head_sha: hostile[6],
      error: hostile[2],
      review: fullReview({
        reviewer: hostile[0],
        model: hostile[1],
        summary: hostile.join("\n"),
        findings: hostile.map((text, i) => ({
          file: text,
          line: i + 1,
          severity: "error",
          comment: text,
        })),
        failed_files: hostile,
        dropped_files: hostile,
      }),
    });
    fakeApi(api([job(1, { repo: hostile[0], delivery_id: hostile[1] })], detail));
    const { container } = signedIn();
    const dangerous = "img, script, a, iframe, style, b";

    await screen.findByRole("button", { name: "Open review 1" });
    expect(container.querySelector(dangerous)).toBeNull();
    expect(container.textContent).toContain(hostile[0]);
    expect(container.textContent).toContain(hostile[1]);

    fireEvent.click(screen.getByRole("button", { name: "Open review 1" }));
    await screen.findByRole("heading", { name: /Job 1/ });
    expect(container.querySelector(dangerous)).toBeNull();
    for (const text of hostile) expect(container.textContent).toContain(text);
    expect((window as unknown as { pwned?: boolean }).pwned).toBeUndefined();
  });

  it("never turns a string into HTML in the sources", () => {
    const sources = import.meta.glob("../src/**/*.{ts,tsx}", {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;
    expect(Object.keys(sources).length).toBeGreaterThan(0);
    for (const source of Object.values(sources)) {
      expect(source).not.toMatch(/dangerouslySetInnerHTML|innerHTML|insertAdjacentHTML|eval\(/);
    }
  });
});
