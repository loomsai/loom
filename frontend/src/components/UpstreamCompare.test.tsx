// Compare on an upstream change: what it shows when the key held no live row while the rows
// rested on it, and the text the rows stood behind against what replaced it.
import { cleanup, render, screen } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail } from "../api";
import type { UpstreamChange } from "../api/upstream";
import * as U from "../lib/upstream";
import { axeViolations } from "../test/axe";
import { UpstreamCompare } from "./UpstreamCompare";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  getMemoryById: vi.fn(),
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
