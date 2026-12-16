import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { post } from "../../api";
import * as api from "../../api/maintenance";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../../lib/state";
import { axeViolations, unlabeledControls } from "../../test/axe";
import { NamespaceHealthPanel } from "./NamespaceHealth";

const HEALTH_PATH = "/v1/memory.health";

// 18 of 120 live rows are 15%; of the 30 silent rows they would be 60%.
const report = (days: number) => ({
  live: 120,
  recalled_ever: 80,
  silent: 30,
  silent_older: 18,
  silent_share: 0.25,
  silent_after_days: days,
  staleness: { expiring_7d: 2 },
  user_corrections: RATE,
});

// Two ISO weeks, oldest first as the op answers them; the older one examined no turn.
const week = (n: number, turns: number, corrections: number) => ({
  week: `2026-W0${n}`,
  start: `2026-01-0${n}`,
  turns,
  sessions: turns ? 4 : 0,
  corrections,
  per_100_turns: turns ? Math.round((1000 * corrections) / turns) / 10 : null,
  per_session: turns ? corrections / 4 : null,
});
const RATE = { counting: true, weeks: [week(1, 0, 0), week(2, 80, 6)] };

const EVENT = {
  event_id: "0123456789abcdef0123456789abcdef",
  observed_at: "2026-01-08T10:00:00",
  subject: "package_manager",
  claim: "install with npm",
  instruction: "use pnpm, not npm",
  memory_key: "package_manager",
  dismissed: false,
};

// The memory report is read through the real getMemoryHealth, so a test sees the request
// body; the answer echoes the window as the op does.
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  post: vi.fn(),
}));

vi.mock("../../api/maintenance", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/maintenance")>();
  return {
    ...actual,
    getMemoryHealth: vi.fn(actual.getMemoryHealth),
    getCalibration: vi.fn(async () => ({
      source: "namespace",
      embedder_model: "bge-small",
      noise_floor: 0.2,
      abstain_threshold: 0.31,
      conflict_threshold: 0.8,
      duplicate_threshold: 0.95,
    })),
    listUserCorrections: vi.fn(async () => ({ counting: true, shown: "own", events: [EVENT] })),
    dismissUserCorrection: vi.fn(async () => ({ dismissed: 1, reason: "" })),
    getExtractionBatches: vi.fn(async () => ({
      pending: 1,
      failed: 0,
      batches: [
        {
          queue_id: "q1",
          agent: "claude-code",
          status: "pending",
          attempts: 0,
          message_count: 12,
          written: 0,
          last_error: "",
          enqueued_at: null,
        },
      ],
    })),
  };
});

/** The bodies the page sent to memory.health, oldest first. */
function healthRequests(): unknown[] {
  return vi
    .mocked(post)
    .mock.calls.filter(([path]) => path === HEALTH_PATH)
    .map(([, body]) => body);
}

async function pickWindow(days: number) {
  await userEvent.click(screen.getByLabelText("Window"));
  // Click UI's Select items carry no option role.
  const item = await waitFor(() => {
    const el = document.querySelector<HTMLElement>(`[cui-select-item][data-value="${days}"]`);
    expect(el).not.toBeNull();
    return el as HTMLElement;
  });
  await userEvent.click(item);
}

beforeEach(() => {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "acme", roles: [] },
    myNamespaces: [{ namespace: "team", role: "writer", status: "active" } as never],
  });
  vi.mocked(post).mockImplementation(async (_path, body) =>
    report((body as { silent_after_days: number }).silent_after_days),
  );
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("NamespaceHealthPanel", () => {
  it("shows the namespace's recall, its search gates and its recent extractions", async () => {
    render(<NamespaceHealthPanel />);
    expect(await screen.findByText("25%")).toBeInTheDocument();
    expect(screen.getByText("bge-small")).toBeInTheDocument();
    expect(screen.getByText("0.310")).toBeInTheDocument();
    expect(screen.getByText("From this namespace's calibration.")).toBeInTheDocument();
    expect(screen.getByText("1 batch: 1 waiting, 0 failed")).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Recent extractions" })).toBeInTheDocument();
  });

  it("keeps the other sections when one read fails, and Retry reads that one again", async () => {
    vi.mocked(api.getCalibration).mockRejectedValueOnce(new Error("down"));
    render(<NamespaceHealthPanel />);
    expect(await screen.findByText("25%")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("bge-small")).toBeInTheDocument();
    expect(api.getCalibration).toHaveBeenCalledTimes(2);
    expect(api.getMemoryHealth).toHaveBeenCalledTimes(1);
  });

  it("says when no transcript was queued", async () => {
    vi.mocked(api.getExtractionBatches).mockResolvedValueOnce({ pending: 0, failed: 0, batches: [] });
    render(<NamespaceHealthPanel />);
    expect(await screen.findByText("No transcript was queued for extraction.")).toBeInTheDocument();
  });

  it("asks for 30 days on load and for the chosen window after a change", async () => {
    render(<NamespaceHealthPanel />);
    expect(await screen.findByText("not recalled in 30 days")).toBeInTheDocument();
    expect(healthRequests()).toEqual([{ org: "acme", namespace: "team", silent_after_days: 30 }]);
    await pickWindow(7);
    expect(await screen.findByText("not recalled in 7 days")).toBeInTheDocument();
    expect(healthRequests()).toEqual([
      { org: "acme", namespace: "team", silent_after_days: 30 },
      { org: "acme", namespace: "team", silent_after_days: 7 },
    ]);
  });

  it("offers 7, 30, 90 and 365 days", async () => {
    render(<NamespaceHealthPanel />);
    await screen.findByText("25%");
    await userEvent.click(screen.getByLabelText("Window"));
    await waitFor(() =>
      expect(Array.from(document.querySelectorAll<HTMLElement>("[cui-select-item]"), (el) => el.dataset.value)).toEqual(
        ["7", "30", "90", "365"],
      ),
    );
  });

  it("re-reads only the memory report when the window changes", async () => {
    render(<NamespaceHealthPanel />);
    await screen.findByText("25%");
    await screen.findByText("bge-small");
    await screen.findByRole("table", { name: "Recent extractions" });
    await pickWindow(90);
    expect(await screen.findByText("not recalled in 90 days")).toBeInTheDocument();
    expect(healthRequests()).toHaveLength(2);
    expect(api.getCalibration).toHaveBeenCalledTimes(1);
    expect(api.getExtractionBatches).toHaveBeenCalledTimes(1);
    // The sections the change left alone stayed on screen.
    expect(screen.getByText("bge-small")).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Recent extractions" })).toBeInTheDocument();
  });

  it("shows the rows silent for the whole window with their share of live", async () => {
    render(<NamespaceHealthPanel />);
    expect(await screen.findByText("Silent the whole window")).toBeInTheDocument();
    expect(screen.getByText("18")).toBeInTheDocument();
    expect(screen.getByText("15% of live · older than 30 days and not recalled in them")).toBeInTheDocument();
    await pickWindow(365);
    expect(await screen.findByText("15% of live · older than 365 days and not recalled in them")).toBeInTheDocument();
  });

  it("native share", async () => {
    vi.mocked(post).mockResolvedValueOnce({
      ...report(30),
      store_writes: { sessions: 4, loom: 22, native: 3, harness: 1, native_share: 0.12 },
    });
    render(<NamespaceHealthPanel />);
    const label = "Share of agent saves to Claude Code auto memory or Codex memories";
    expect(await screen.findByText(label)).toBeInTheDocument();
    expect(screen.getByText("12%")).toBeInTheDocument();
    expect(screen.getByText("4 coding sessions")).toBeInTheDocument();
    cleanup();
    // No counted session, no share to divide, or a server that does not count them. Every
    // week of the rate examined turns, so the share is the one "no data".
    const counted = { counting: true, weeks: [week(2, 80, 6)] };
    for (const store_writes of [
      null,
      { sessions: 1, loom: null, native: null, harness: null, native_share: null },
      undefined,
    ]) {
      vi.mocked(post).mockResolvedValueOnce({ ...report(30), store_writes, user_corrections: counted });
      render(<NamespaceHealthPanel />);
      expect(await screen.findByText("no data")).toBeInTheDocument();
      cleanup();
    }
  });

  it("shows zero for an empty namespace", async () => {
    vi.mocked(post).mockResolvedValueOnce({
      live: 0,
      recalled_ever: 0,
      silent: 0,
      silent_older: 0,
      silent_share: 0,
      silent_after_days: 30,
      staleness: { expiring_7d: 0 },
    });
    const { container } = render(<NamespaceHealthPanel />);
    expect(await screen.findByText("0% of live · older than 30 days and not recalled in them")).toBeInTheDocument();
    expect(screen.getByText("0%")).toBeInTheDocument();
    expect(container).not.toHaveTextContent("NaN");
  });

  it("shows the loading state while a new window is read, with the select still there", async () => {
    render(<NamespaceHealthPanel />);
    await screen.findByText("25%");
    vi.mocked(post).mockReturnValueOnce(new Promise(() => {}));
    await pickWindow(90);
    await waitFor(() => expect(screen.queryByText("25%")).toBeNull());
    expect(screen.queryByText("Silent the whole window")).toBeNull();
    expect(screen.getByLabelText("Window")).toBeEnabled();
    expect(screen.getByLabelText("Window")).toHaveTextContent("90 days");
  });

  it("keeps the select usable beside a failed read, and Retry reads the chosen window", async () => {
    render(<NamespaceHealthPanel />);
    await screen.findByText("25%");
    vi.mocked(post).mockRejectedValueOnce(new Error("down"));
    await pickWindow(7);
    expect(await screen.findByText("Couldn't load memory report")).toBeInTheDocument();
    expect(screen.getByLabelText("Window")).toBeEnabled();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("not recalled in 7 days")).toBeInTheDocument();
    await pickWindow(90);
    expect(await screen.findByText("not recalled in 90 days")).toBeInTheDocument();
    expect(healthRequests().map((body) => (body as { silent_after_days: number }).silent_after_days)).toEqual([
      30, 7, 7, 90,
    ]);
  });

  it("shows the weekly user-correction rate newest week first, no data for a week with no turn", async () => {
    render(<NamespaceHealthPanel />);
    const table = await screen.findByRole("table", { name: "User corrections by ISO week (last 2)" });
    expect(
      screen.getByText("Per 100 user turns and per captured session, by ISO week; totals only."),
    ).toBeInTheDocument();
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("2026-W02");
    expect(rows[1]).toHaveTextContent("2026-W01");
    expect(rows[0]).toHaveTextContent("7.5");
    expect(rows[0]).toHaveTextContent("1.5");
    expect(within(rows[1]).getAllByText("no data")).toHaveLength(2);
  });

  it("shows no data in place of the rate when the series was not read", async () => {
    vi.mocked(post).mockImplementation(async (_path, body) => ({
      ...report((body as { silent_after_days: number }).silent_after_days),
      user_corrections: null,
    }));
    render(<NamespaceHealthPanel />);
    const card = (await screen.findByText("User corrections")).closest("section");
    expect(card).not.toBeNull();
    expect(screen.queryByRole("table", { name: /User corrections by ISO week/ })).toBeNull();
    expect(within(card as HTMLElement).getByText("no data")).toBeInTheDocument();
  });

  it("lists the caller's corrections, and Dismiss dismisses one and reads the list again", async () => {
    render(<NamespaceHealthPanel />);
    const table = await screen.findByRole("table", { name: "Your corrections" });
    expect(within(table).getByText("use pnpm, not npm")).toBeInTheDocument();
    await userEvent.click(within(table).getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(api.dismissUserCorrection).toHaveBeenCalledWith(expect.anything(), EVENT.event_id));
    await waitFor(() => expect(api.listUserCorrections).toHaveBeenCalledTimes(2));
  });

  it("shows a viewer why Dismiss is unavailable", async () => {
    useStore.setState({ myNamespaces: [{ namespace: "team", role: "viewer", status: "active" } as never] });
    render(<NamespaceHealthPanel />);
    const table = await screen.findByRole("table", { name: "Your corrections" });
    const dismiss = within(table).getByRole("button", { name: "Dismiss" });
    expect(dismiss).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(dismiss);
    expect(api.dismissUserCorrection).not.toHaveBeenCalled();
  });

  /** One batch as `memory.extraction_status` answers it. */
  const batch = (status: string, attempts: number, lastError: string) => ({
    queue_id: `q-${status}`,
    agent: "claude-code",
    status,
    attempts,
    message_count: 12,
    written: 0,
    last_error: lastError,
    enqueued_at: null,
  });

  /** The Status cell of the one batch the table lists. */
  async function statusCell(batches: ReturnType<typeof batch>[]) {
    vi.mocked(api.getExtractionBatches).mockResolvedValueOnce({ pending: 0, failed: 0, batches });
    render(<NamespaceHealthPanel />);
    const table = await screen.findByRole("table", { name: "Recent extractions" });
    return within(within(table).getAllByRole("row")[1]).getAllByRole("cell")[1];
  }

  // Fails when a reader of a failed batch must call the op to learn how often it was
  // tried and what the last attempt ended on.
  it("a failed batch shows its attempt and its error", async () => {
    const cell = await statusCell([batch("failed", 8, "RateLimitError")]);
    expect(within(cell).getByText("failed · attempt 8")).toBeVisible();
    expect(within(cell).getByText("RateLimitError")).toHaveClass("text-danger");
  });

  // Fails when a hold is shown without its reason, or with a count of attempts: a hold
  // is not a failed attempt.
  it("a held batch shows why it waits and no attempt", async () => {
    const cell = await statusCell([batch("held", 0, "held: model calls are off")]);
    expect(within(cell).getByText("held")).toBeVisible();
    expect(cell).not.toHaveTextContent("attempt");
    expect(within(cell).getByText("held: model calls are off")).toHaveClass("text-text-muted");
    expect(within(cell).getByText("held: model calls are off")).not.toHaveClass("text-danger");
  });

  // Fails when a batch that never failed draws an empty error line or an attempt.
  it("a batch with no error shows its status alone", async () => {
    render(<NamespaceHealthPanel />);
    const table = await screen.findByRole("table", { name: "Recent extractions" });
    const cell = within(within(table).getAllByRole("row")[1]).getAllByRole("cell")[1];
    // Click UI repeats the column's name in each cell, for its narrow layout.
    expect(cell).toHaveTextContent(/^Statuspending$/);
  });

  it("is axe-clean, and the window select has a name", async () => {
    // A failed batch, so the error line is on screen.
    vi.mocked(api.getExtractionBatches).mockResolvedValueOnce({
      pending: 0,
      failed: 1,
      batches: [batch("failed", 8, "RateLimitError")],
    });
    const { container } = render(<NamespaceHealthPanel />);
    await screen.findByText("25%");
    await screen.findByRole("table", { name: "Recent extractions" });
    expect(screen.getByText("RateLimitError")).toBeVisible();
    await screen.findByRole("table", { name: "Your corrections" });
    await screen.findByRole("table", { name: "User corrections by ISO week (last 2)" });
    expect(screen.getByLabelText("Window")).toHaveTextContent("30 days");
    expect(unlabeledControls(container)).toEqual([]);
    expect(await axeViolations(container)).toEqual([]);
  });
});
