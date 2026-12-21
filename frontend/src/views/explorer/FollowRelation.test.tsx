import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import {
  closureCommand,
  closureResult,
  FOLLOW_HELP,
  FollowRelation,
  NONE_MARKED,
  type FollowRelationProps,
} from "./FollowRelation";

// Follow one relation: the picker lists the namespace's transitive relations, says where
// to mark one when there is none, words each direction by what it lists, and names the
// relation it follows while the read runs.

const transitiveRelations = vi.hoisted(() => vi.fn());
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  transitiveRelations: (...args: unknown[]) => transitiveRelations(...args),
}));

const ID = { org: "acme", namespace: "team" };
// Click UI's Select items carry no option role; they are addressed by value.
const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);

function follow(over: Partial<FollowRelationProps> = {}) {
  const props: FollowRelationProps = {
    identity: ID,
    seed: "checkout",
    following: null,
    drawn: false,
    status: null,
    disabled: false,
    onFollow: vi.fn(),
    onBack: vi.fn(),
    ...over,
  };
  return { props, ...render(<FollowRelation {...props} />) };
}

beforeEach(() => {
  useStore.setState({ identity: { ...ID, agent: "loom-ui" } });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("FollowRelation", () => {
  it("follows the chosen relation in the chosen direction, each worded by what it lists", async () => {
    transitiveRelations.mockResolvedValue(["depends_on", "part_of"]);
    const { props, container } = follow();
    await screen.findByRole("button", { name: "Follow" });
    expect(screen.getByText(FOLLOW_HELP)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Relation" }));
    await waitFor(() => expect(item("part_of")).not.toBeNull());
    await userEvent.click(item("part_of") as HTMLElement);
    await userEvent.click(screen.getByRole("button", { name: "Direction" }));
    await waitFor(() => expect(item("in")).not.toBeNull());
    expect(item("out")).toHaveTextContent("What checkout reaches");
    expect(item("in")).toHaveTextContent("What reaches checkout");
    await userEvent.click(item("in") as HTMLElement);
    await userEvent.click(screen.getByRole("button", { name: "Follow" }));
    expect(props.onFollow).toHaveBeenCalledWith("part_of", "in");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says where to mark a relation when none is transitive, with no Follow", async () => {
    transitiveRelations.mockResolvedValue([]);
    follow();
    expect(await screen.findByText(NONE_MARKED, { exact: false })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Open Structure" }));
    expect(useStore.getState().view).toBe("setup");
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("structure");
    expect(screen.queryByRole("button", { name: "Follow" })).not.toBeInTheDocument();
  });

  it("names the relation while it is followed, and offers the way back once drawn", async () => {
    transitiveRelations.mockResolvedValue(["depends_on"]);
    const { props } = follow({ following: "depends_on", drawn: true, status: "Stopped at 200 nodes." });
    const busy = await screen.findByRole("button", { name: "Following depends_on…" });
    expect(busy).toHaveAttribute("aria-busy", "true");
    await userEvent.click(busy);
    expect(props.onFollow).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("Stopped at 200 nodes.");
    await userEvent.click(screen.getByRole("button", { name: "Back to the walk" }));
    expect(props.onBack).toHaveBeenCalled();
  });

  it("waits while the walk is read again: neither Follow nor Back to the walk acts", async () => {
    transitiveRelations.mockResolvedValue(["depends_on"]);
    const { props } = follow({ drawn: true, disabled: true });
    const button = await screen.findByRole("button", { name: "Follow" });
    expect(button).toBeDisabled();
    await userEvent.click(button);
    await userEvent.click(screen.getByRole("button", { name: "Back to the walk" }));
    expect(props.onFollow).not.toHaveBeenCalled();
    expect(props.onBack).not.toHaveBeenCalled();
  });
});

describe("closure texts", () => {
  it("say what the direction lists, in the singular for one", () => {
    expect(closureResult("checkout", "depends_on", "out", 5)).toBe(
      "checkout reaches 5 entities by depends_on, from facts recorded in memories.",
    );
    expect(closureResult("checkout", "depends_on", "out", 1)).toBe(
      "checkout reaches 1 entity by depends_on, from facts recorded in memories.",
    );
    expect(closureResult("checkout", "depends_on", "in", 5)).toBe(
      "5 entities reach checkout by depends_on, from facts recorded in memories.",
    );
    expect(closureResult("checkout", "depends_on", "in", 1)).toBe(
      "1 entity reaches checkout by depends_on, from facts recorded in memories.",
    );
    expect(closureResult("checkout", "depends_on", "out", 0)).toBe("checkout reaches nothing by depends_on.");
    expect(closureResult("checkout", "depends_on", "in", 0)).toBe("Nothing reaches checkout by depends_on.");
  });

  it("name the command that reads past the node limit, quoted for a shell", () => {
    expect(closureCommand("checkout", "depends_on", "out", "team")).toBe(
      "loom ontology closure depends_on --from checkout --max-nodes N --namespace team",
    );
    expect(closureCommand("payment service", "depends_on", "in", "team")).toBe(
      "loom ontology closure depends_on --from 'payment service' --direction in --max-nodes N --namespace team",
    );
  });
});
