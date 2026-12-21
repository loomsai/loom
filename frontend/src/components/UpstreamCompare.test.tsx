// Compare on an upstream change: what it shows when the key held no live row while the rows
// rested on it, and the text the rows stood behind against what replaced it.
import { cleanup, render, screen } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail } from "../api";
import type { UpstreamChange } from "../api/upstream";
import { listTimeTitle } from "../lib/format";
import * as U from "../lib/upstream";
import { axeViolations } from "../test/axe";
import { UpstreamCompare } from "./UpstreamCompare";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  getMemoryById: vi.fn(),
  memoryHistory: vi.fn(),
}));
import * as api from "../api";

const change = (over: Partial<UpstreamChange> = {}): UpstreamChange => ({
  key: "assumption/pg",
  memory_id: "u-1",
  agent: "a",
  user_id: "-",
  session_id: "-",
  relation: "depends_on",
  change: "revised",
  changed_at: "2026-12-12 14:05:00",
  changed_by: "human:bob",
  successor: null,
  since: "2026-12-03 09:00:00",
  version_then: null,
  version_now: "200",
  also_settles_other_writers: 0,
  ...over,
});
const read = (value: string) => ({ found: true, value }) as MemoryDetail;

beforeEach(() => vi.clearAllMocks());
afterEach(cleanup);

describe("UpstreamCompare", () => {
  it("says no live text stood at the key then, and shows the text now, on a revision with no earlier version", async () => {
    vi.mocked(api.getMemory).mockResolvedValue(read("Postgres 16 in every region"));
    const { container } = render(
      <UpstreamCompare change={change()} org="acme" namespace="team" onOpenSuccessor={() => {}} />,
    );
    expect(await screen.findByText(U.NO_TEXT_THEN)).toBeInTheDocument();
    expect(screen.getByText("The text of 12 Dec by bob")).toBeInTheDocument();
    expect(screen.getByText("Postgres 16 in every region")).toBeInTheDocument();
    // Nothing was replaced, and no day is unknown.
    expect(screen.queryByText(U.goneSuccessor("assumption/pg"))).toBeNull();
    expect(screen.queryByText(/an unknown day/)).toBeNull();
    expect(api.getMemory).toHaveBeenCalledWith(
      { org: "acme", namespace: "team", agent: "a", user_id: "-", session_id: "-" },
      "assumption/pg",
      { version: "200" },
    );
    expect(api.getMemoryById).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when the two sides of a revision one writer made twice in a day read the same, or
  // when Compare prints its times in the reader's zone while the tab prints UTC.
  it("labels a revision's two versions Before and After, each with its time in UTC", async () => {
    // One writer's two texts of one day; a version is its write time in nanoseconds.
    const then = { at: "2026-12-17 09:05:00", version: String(Date.parse("2026-12-17T09:05:00Z") * 1_000_000) };
    const now = { at: "2026-12-17 14:32:00", version: String(Date.parse("2026-12-17T14:32:00Z") * 1_000_000) };
    vi.mocked(api.getMemory).mockImplementation(
      async (_id, _key, opts) => ({ found: true, value: `text ${opts?.version}`, verdict: "value" }) as MemoryDetail,
    );
    vi.mocked(api.memoryHistory).mockImplementation(async (_id, _key, _limit, period) => {
      const side = period?.until?.startsWith("2026-12-17T09") ? then : now;
      const row = { version: 0, version_text: side.version, value: "", created_at: then.at, written_at: side.at };
      return { rows: [{ ...row, tombstoned_at: null, redacted_at: null, source_trace: "", actor: "human:wes" }] };
    });
    const revised = change({
      changed_at: now.at,
      changed_by: "human:wes",
      version_then: then.version,
      version_then_at: then.at,
      version_then_by: "human:wes",
      version_now: now.version,
    });
    render(<UpstreamCompare change={revised} org="acme" namespace="team" onOpenSuccessor={() => {}} />);
    const headers = await screen.findAllByTestId("revision-compare-header");
    // The dashboard's UTC time, in the reader's locale ("Dec 17, 2026, 09:05 UTC").
    expect(listTimeTitle(then.at)).toMatch(/09:05 UTC$/);
    expect(headers.map((h) => h.textContent)).toEqual([
      `Before · human:wes · ${listTimeTitle(then.at)}`,
      `After · human:wes · ${listTimeTitle(now.at)}`,
    ]);
  });

  it("shows the text the rows rested on against what replaced it", async () => {
    vi.mocked(api.getMemory).mockResolvedValue(read("Postgres 15"));
    vi.mocked(api.getMemoryById).mockResolvedValue({
      found: true,
      memory_key: "assumption/pg2",
      value: "Postgres 16",
    } as Awaited<ReturnType<typeof api.getMemoryById>>);
    const successor = { key: "assumption/pg2", memory_id: "u-2", agent: "a", user_id: "-", session_id: "-" };
    render(
      <UpstreamCompare
        change={change({ change: "superseded", successor, version_then: "100" })}
        org="acme"
        namespace="team"
        onOpenSuccessor={() => {}}
      />,
    );
    expect(await screen.findByRole("button", { name: U.replacedWith("assumption/pg2") })).toBeInTheDocument();
    expect(api.getMemory).toHaveBeenCalledWith(expect.anything(), "assumption/pg", { version: "100" });
  });
});
