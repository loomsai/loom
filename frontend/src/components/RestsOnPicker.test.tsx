// Rests on…: a key the row already rests on cannot be picked, and when its upstream changed
// the picker leads to its line in the Upstream changes section.
import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SearchHit } from "../api/search";
import * as U from "../lib/upstream";
import { RestsOnPicker } from "./RestsOnPicker";

vi.mock("../api/search", () => ({ searchMemory: vi.fn() }));
vi.mock("../api/upstream", () => ({ linkEdge: vi.fn(), countDependents: vi.fn() }));
import { searchMemory } from "../api/search";
import { linkEdge } from "../api/upstream";

const hit = (memory_key: string) => ({ memory_key }) as SearchHit;
const identity = { org: "acme", namespace: "team", agent: "loom-ui" };

afterEach(cleanup);

describe("RestsOnPicker", () => {
  it("leads from a flagged key the row rests on to its line, and never links it again", async () => {
    vi.mocked(searchMemory).mockResolvedValue({
      results: [hit("assumption/x"), hit("assumption/y"), hit("assumption/z")],
    } as Awaited<ReturnType<typeof searchMemory>>);
    render(
      <>
        <p tabIndex={-1} data-upstream-line="assumption/x">
          assumption/x was revised
        </p>
        <RestsOnPicker
          identity={identity}
          memoryKey="decisions/db"
          restsOn={["assumption/x", "assumption/y"]}
          flagged={["assumption/x"]}
          reason={null}
          onLinked={() => {}}
        />
      </>,
    );
    await userEvent.click(screen.getByRole("button", { name: U.RESTS_ON }));
    await userEvent.type(screen.getByLabelText(U.RESTS_ON_LABEL), "assumption");
    await userEvent.click(await screen.findByRole("button", { name: U.seeChangeName("assumption/x") }));
    expect(screen.getByText("assumption/x was revised")).toHaveFocus();
    // Both keys it rests on read "Already rests on this"; only the flagged one leads on.
    expect(screen.getAllByText(U.ALREADY)).toHaveLength(2);
    expect(screen.queryByRole("button", { name: U.seeChangeName("assumption/y") })).toBeNull();
    expect(screen.queryByRole("button", { name: U.restOnName("assumption/x") })).toBeNull();
    expect(screen.getByRole("button", { name: U.restOnName("assumption/z") })).toBeInTheDocument();
    expect(linkEdge).not.toHaveBeenCalled();
  });
});
