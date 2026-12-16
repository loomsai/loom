import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CatchUpPR, CatchUpResponse } from "../../api";
import { toast, toastWithId } from "../../components/Toast";
import {
  CATCH_UP_NEEDS_NEWER,
  NOT_INDEXED,
  PICK_DATE,
  PICK_SCOPE,
  PR_HISTORY_OFF,
  rememberWords,
  TRY_AFTER_UPGRADE,
} from "../../lib/codeWords";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { CatchUpTab, NOTHING_TO_MARK, parseScope } from "./CatchUp";

// The Catch up tab reads with `remember` off, so loading it moves no position; only Mark as
// caught up keeps one, read to the end the first page was read up to.

vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastWithId: vi.fn(),
}));

const ID = { org: "dev", namespace: "code-app" };
const year = new Date().getUTCFullYear();
const UNTIL = `${year}-12-04 09:00:00`;

const pr = (n: number, over: Partial<CatchUpPR> = {}): CatchUpPR => ({
  pr_number: n,
  title: `Change ${n}`,
  author: "maya",
  merged_at: `${year}-12-0${(n % 3) + 1} 10:00:00`,
  url: "",
  headline: "",
  brief_stored: true,
  callers_changed: [],
  runs: [],
  decisions: [],
  checks: { passed: 0, failed: 0, names: [] },
  ...over,
});

const answer = (over: Partial<CatchUpResponse> = {}): CatchUpResponse => ({
  since_resolved: "default",
  since_at: `${year}-11-13 00:00:00`,
  until_at: UNTIL,
  coverage: { pr_history: "on", indexed: true, pr_history_from: "", receipts: "on" },
  groups: [
    { module: "server/tasks/app/", prs: [pr(830), pr(831)] },
    { module: "server/tasks/domain/", prs: [pr(842)] },
  ],
  truncated: false,
  next_since: "",
  remembered: false,
  remember_cause: "not_requested",
  ...over,
});

// Every catch-up request body, in order; each answer is the next queued one, else `base`.
let bodies: Record<string, unknown>[] = [];
let queued: (CatchUpResponse | Response)[] = [];
let base: CatchUpResponse = answer();

beforeEach(() => {
  bodies = [];
  queued = [];
  base = answer();
  vi.mocked(toast).mockReset();
  vi.mocked(toastWithId).mockReset();
  localStorage.clear();
  useStore.setState({ authed: true, identity: { org: "dev", namespace: "default", agent: "loom-ui" } });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/v1/code.catch_up")) {
        bodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        const next = queued.shift() ?? base;
        return next instanceof Response ? next : json(next);
      }
      return json({});
    }),
  );
  window.history.replaceState(null, "", "/repositories?repo=code-app&tab=catch-up&scope=prefix:server/tasks/");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

const tab = () => render(<CatchUpTab id={ID} onOpenPr={() => {}} />);

describe("the Catch up tab", () => {
  it("reads the address's area with remember off, by module, and keeps the address", async () => {
    const { container } = tab();
    expect(await screen.findByText("#830 Change 830")).toBeInTheDocument();
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toMatchObject({
      org: "dev",
      namespace: "code-app",
      prefix: "server/tasks/",
      since: "last",
      until: "",
      remember: false,
      limit: 200,
    });
    expect(screen.getByRole("heading", { name: /server\/tasks\/app\// })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /server\/tasks\/domain\// })).toBeInTheDocument();
    expect(container).toHaveTextContent(
      "Since Nov 13, the last 30 days (no catch-up of yours here in the last 190 days), folder server/tasks/",
    );
    expect(window.location.search).toBe("?repo=code-app&tab=catch-up&scope=prefix:server/tasks/");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("marks with remember on and the first page's end, then reads from the new position", async () => {
    const user = userEvent.setup();
    tab();
    await screen.findByText("#830 Change 830");
    queued = [answer({ remembered: true, remember_cause: "" }), answer({ since_resolved: "receipt", groups: [] })];
    await user.click(screen.getByRole("button", { name: "Mark as caught up" }));
    await waitFor(() => expect(bodies).toHaveLength(3));
    expect(bodies[1]).toMatchObject({ prefix: "server/tasks/", since: "last", until: UNTIL, remember: true });
    expect(bodies[2]).toMatchObject({ since: "last", until: "", remember: false });
    expect(toast).toHaveBeenCalledWith("Marked as caught up to PR #842", "ok");
    expect(await screen.findByText(/^Nothing merged here since/)).toBeInTheDocument();
  });

  it("says why a mark kept no position", async () => {
    const user = userEvent.setup();
    tab();
    await screen.findByText("#830 Change 830");
    queued = [answer({ remembered: false, remember_cause: "receipts_off" })];
    await user.click(screen.getByRole("button", { name: "Mark as caught up" }));
    await waitFor(() => expect(toastWithId).toHaveBeenCalledWith(rememberWords("receipts_off"), "info", null));
    expect(bodies).toHaveLength(2);
  });

  it("reads the next page from next_since to the same end, without remembering", async () => {
    const user = userEvent.setup();
    base = answer({ truncated: true, next_since: `${year}-12-03 10:00:00` });
    tab();
    expect(
      await screen.findByText(/Showing the oldest 3 PRs\. Mark as caught up to continue after PR #842, or/),
    ).toBeInTheDocument();
    base = answer({ groups: [{ module: "server/tasks/app/", prs: [pr(900)] }] });
    await user.click(screen.getByRole("button", { name: "show the next 200" }));
    expect(await screen.findByText("#900 Change 900")).toBeInTheDocument();
    expect(bodies[1]).toMatchObject({ since: `${year}-12-03 10:00:00`, until: UNTIL, remember: false });
    expect(bodies.some((b) => b.remember === true)).toBe(false);
  });

  it("asks for an area before reading", async () => {
    window.history.replaceState(null, "", "/repositories?repo=code-app&tab=catch-up");
    const user = userEvent.setup();
    tab();
    expect(screen.getByText(PICK_SCOPE)).toBeInTheDocument();
    expect(bodies).toHaveLength(0);
    expect(screen.getByRole("button", { name: "Mark as caught up" })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText(NOTHING_TO_MARK)).toBeInTheDocument();

    await user.type(screen.getByLabelText("Folder"), "billing");
    await user.click(screen.getByRole("button", { name: "Show" }));
    await screen.findByText("#830 Change 830");
    // A folder is sent with its trailing slash, and the address keeps it.
    expect(bodies[0]).toMatchObject({ prefix: "billing/" });
    expect(parseScope(new URLSearchParams(window.location.search).get("scope"))).toEqual({
      kind: "prefix",
      value: "billing/",
    });
  });

  it("reads from a date the address names", async () => {
    window.history.replaceState(null, "", `/repositories?scope=path:billing/models.py&since=${year}-12-01`);
    base = answer({ since_resolved: "date", since_at: `${year}-12-01 00:00:00` });
    const { container } = tab();
    await screen.findByText("#830 Change 830");
    expect(bodies[0]).toMatchObject({ path: "billing/models.py", since: `${year}-12-01` });
    expect(container).toHaveTextContent("Since Dec 1, file billing/models.py");
  });

  it.each([
    [
      "PR history is off",
      answer({ coverage: { pr_history: "off", indexed: true, pr_history_from: "" } }),
      PR_HISTORY_OFF,
    ],
    [
      "not indexed",
      answer({ coverage: { pr_history: "on", indexed: false, pr_history_from: "" }, groups: [] }),
      NOT_INDEXED,
    ],
  ])("says when %s", async (_name, out, words) => {
    base = out;
    tab();
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  it("says a server without code.catch_up needs an upgrade, and offers Retry on a failure", async () => {
    queued = [new Response("{}", { status: 404 })];
    const { unmount } = tab();
    expect(await screen.findByText(CATCH_UP_NEEDS_NEWER)).toBeInTheDocument();
    expect(screen.getByText(TRY_AFTER_UPGRADE)).toBeInTheDocument();
    unmount();

    const user = userEvent.setup();
    queued = [
      new Response(JSON.stringify({ code: "BACKEND_UNAVAILABLE", message: "down" }), {
        status: 503,
        headers: { "Content-Type": "application/json" },
      }),
    ];
    tab();
    await user.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("#830 Change 830")).toBeInTheDocument();
  });

  it("marks nothing while the list is not on screen", async () => {
    const user = userEvent.setup();
    tab();
    await screen.findByText("#830 Change 830");
    const markButton = screen.getByRole("button", { name: "Mark as caught up" });
    expect(markButton).not.toHaveAttribute("aria-disabled", "true");

    // A date not picked yet: the body asks for one, so the last list is not marked.
    await user.click(screen.getByRole("button", { name: "A date" }));
    expect(screen.getByText(PICK_DATE)).toBeInTheDocument();
    expect(markButton).toHaveAttribute("aria-disabled", "true");

    // A failed read shows its error, not the list before it.
    queued = [
      new Response(JSON.stringify({ code: "BACKEND_UNAVAILABLE", message: "down" }), {
        status: 503,
        headers: { "Content-Type": "application/json" },
      }),
    ];
    await user.click(screen.getByRole("button", { name: "My last catch-up" }));
    expect(await screen.findByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(markButton).toHaveAttribute("aria-disabled", "true");
    await user.click(markButton);
    expect(bodies.some((b) => b.remember === true)).toBe(false);
  });

  it("picks an earlier date the way the Since choice does: in the address, from the first page", async () => {
    const user = userEvent.setup();
    const day = `${year}-12-01`;
    window.history.replaceState(null, "", `/repositories?scope=prefix:server/tasks/&since=${day}`);
    tab();
    await screen.findByText("#830 Change 830");
    base = answer({ truncated: true, next_since: `${year}-12-03 10:00:00` });
    await user.click(screen.getByRole("button", { name: "My last catch-up" }));
    await user.click(await screen.findByRole("button", { name: "show the next 200" }));
    await waitFor(() => expect(bodies).toHaveLength(3));
    expect(new URLSearchParams(window.location.search).get("since")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Pick an earlier date" }));
    await waitFor(() => expect(bodies).toHaveLength(4));
    expect(bodies[3]).toMatchObject({ since: day, until: "", remember: false });
    expect(new URLSearchParams(window.location.search).get("since")).toBe(day);
    expect(screen.getByLabelText("Date")).toHaveFocus();
  });

  it("reads a picked suggestion at once and a typed folder only on Show", async () => {
    const user = userEvent.setup();
    localStorage.setItem("loom_catch_up_scopes_v1", JSON.stringify({ "code-app": ["prefix:billing/"] }));
    tab();
    await screen.findByText("#830 Change 830");
    const field = screen.getByLabelText("Folder");

    // Typing passes through the suggestion billing/ and reads nothing on the way.
    await user.clear(field);
    await user.type(field, "billing/models/");
    expect(bodies).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Show" }));
    await waitFor(() => expect(bodies).toHaveLength(2));
    expect(bodies[1]).toMatchObject({ prefix: "billing/models/" });

    // A pick from the list is one replacement of the field's text.
    fireEvent.input(field, { target: { value: "billing/" }, inputType: "insertReplacementText" });
    await waitFor(() => expect(bodies).toHaveLength(3));
    expect(bodies[2]).toMatchObject({ prefix: "billing/" });
  });

  it("opens a PR's brief from its row", async () => {
    const user = userEvent.setup();
    const onOpenPr = vi.fn();
    render(<CatchUpTab id={ID} onOpenPr={onOpenPr} />);
    await user.click(await screen.findByText("#831 Change 831"));
    expect(onOpenPr).toHaveBeenCalledWith(831, "Change 831");
  });

  it("names changed callers, checks and decisions on a row", async () => {
    base = answer({
      groups: [
        {
          module: "server/tasks/app/",
          prs: [
            pr(830, {
              callers_changed: [
                { symbol: "a.f", path: "a.py", fan_in: 12 },
                { symbol: "a.g", path: "a.py", fan_in: 1 },
                { symbol: "a.h", path: "a.py", fan_in: 2 },
                { symbol: "a.i", path: "a.py", fan_in: 3 },
              ],
              checks: { passed: 2, failed: 1, names: [] },
              decisions: [
                { memory_key: "d/1", namespace: "team", kind: "decision", line: "Keep cents", via: "path", run_id: "" },
              ],
            }),
          ],
        },
      ],
    });
    const { container } = tab();
    await screen.findByText("#830 Change 830");
    expect(container).toHaveTextContent(
      "Changed callers: a.f (called from 12 places), a.g (called from 1 place), a.h (called from 2 places) and 1 more",
    );
    expect(container).toHaveTextContent("2 checks passed, 1 failed");
    expect(within(container).getByText("Keep cents")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });
});
