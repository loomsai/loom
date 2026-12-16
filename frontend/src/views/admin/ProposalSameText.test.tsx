import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, within } from "../../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MemoryProposal } from "../../api";
import { MetaList } from "../../components/ui/Meta";
import { ProposalSameText } from "./ProposalSameText";

afterEach(cleanup);

const P: MemoryProposal = {
  content_sha256: "a".repeat(64),
  memory_key: "deploy_window",
  memory_id: "m1",
  agent: "claude-code",
  value_preview: "Deploys run on Tuesdays",
  sensitivity: "",
  created_at: "2000-01-01 00:00:00",
  graded_passes: 0,
  graded_fails: 0,
  ready: "",
};

/** The Same text row's value for a proposal with `fields`, or null when no row is drawn. */
function row(fields: Partial<MemoryProposal>, onOpen: (key: string) => void = () => {}): HTMLElement | null {
  cleanup();
  render(
    <MetaList>
      <ProposalSameText proposal={{ ...P, ...fields }} onOpen={onOpen} />
    </MetaList>,
  );
  const term = screen.queryByText("Same text", { selector: "dt" });
  return term ? (term.nextElementSibling as HTMLElement) : null;
}

describe("The Same text row of a proposal's review", () => {
  // Fails when a key is left out or drawn out of the server's order, when the keys past
  // the ones listed are not counted, or when a total the keys already show is counted.
  it("the review lists the other keys and how many more", () => {
    const five = ["deploy_day", "deploy_rule", "deploys", "release_day", "release_window"];
    expect(row({ same_text_keys: five, same_text_total: 1203 })).toHaveTextContent(
      "Also proposed under deploy_day, deploy_rule, deploys, release_day, release_window and 1,198 more",
    );
    const pair = row({ same_text_keys: ["deploy_day"], same_text_total: 1 });
    expect(pair?.textContent).toBe("Also proposed under deploy_day");
    expect(within(pair as HTMLElement).getAllByRole("button")).toHaveLength(1);
  });

  // Fails when a key is plain text, or its link opens another key than the one it names.
  it("a key opens its proposal", async () => {
    const onOpen = vi.fn();
    const value = row({ same_text_keys: ["deploy_day", "deploys"], same_text_total: 2 }, onOpen);
    await userEvent.click(within(value as HTMLElement).getByRole("button", { name: "deploys" }));
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onOpen).toHaveBeenCalledWith("deploys");
  });

  // Fails when a proposal no other key shares its text with draws an empty row.
  it("a row with no same text draws nothing", () => {
    expect(row({ same_text_keys: [], same_text_total: 0 })).toBeNull();
  });

  // Fails when an answer of a server a release behind, which sends neither field, draws
  // a row or fails to draw.
  it("an answer without the fields draws nothing", () => {
    expect(row({})).toBeNull();
    expect(row({ same_text_keys: ["deploy_day"] })).toBeNull();
  });
});
