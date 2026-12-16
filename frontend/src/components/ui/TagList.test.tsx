import { fireEvent, render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { UNDECIDED_TIP } from "../../lib/format";
import { ListRow } from "./ListRow";
import { TagList } from "./TagList";

/** The chips' printed labels, in order. */
const chipLabels = (container: HTMLElement) =>
  Array.from(container.querySelectorAll(".chip .truncate")).map((label) => label.textContent);

describe("TagList", () => {
  it("shows three tags, then +N naming the rest; an applied tag reads as pressed", () => {
    const onTagClick = vi.fn();
    render(
      <TagList
        tags={["api", "Limits", "v3", "gateway", "edge"]}
        activeTags={new Set(["limits"])}
        onTagClick={onTagClick}
      />,
    );
    expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      "Filter by tag api",
      "Filter by tag Limits",
      "Filter by tag v3",
    ]);
    expect(screen.getByRole("button", { name: "Filter by tag Limits" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("2 more tags: gateway, edge")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Filter by tag api" }));
    expect(onTagClick).toHaveBeenCalledWith("api");
  });

  it("renders nothing for a row without tags, so no empty line is left", () => {
    const { container } = render(<TagList tags={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("TagList on an undecided row", () => {
  const CAPTURED = ["source:claude-code", "decision:proposed", "source_role:assistant"];

  it("leads with an undecided chip that applies the Undecided status and says how to decide it", async () => {
    const onStageClick = vi.fn();
    const onTagClick = vi.fn();
    const { rerender } = render(
      <TagList tags={CAPTURED} stage="undecided" onStageClick={onStageClick} onTagClick={onTagClick} />,
    );
    const chip = screen.getByRole("button", { name: "Filter by Undecided" });
    expect(screen.getAllByRole("button")[0]).toBe(chip);
    expect(chip).toHaveAttribute("aria-pressed", "false");
    expect(chip).not.toHaveAttribute("title");
    await userEvent.setup().tab();
    expect(chip).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(UNDECIDED_TIP);
    expect(chip).toHaveAccessibleDescription(UNDECIDED_TIP);
    await userEvent.click(chip);
    expect(onStageClick).toHaveBeenCalledTimes(1);
    expect(onTagClick).not.toHaveBeenCalled();
    // The stage chip stands for the tag: no tag chip of its own.
    expect(screen.queryByRole("button", { name: /decision:proposed|Filter by tag undecided/ })).toBeNull();

    rerender(<TagList tags={CAPTURED} stage="undecided" onStageClick={onStageClick} stageActive />);
    expect(screen.getByRole("button", { name: "Filter by Undecided" })).toHaveAttribute("aria-pressed", "true");
  });

  it("shows no stage chip and no proposed tag once the row is decided", () => {
    render(
      <TagList tags={[...CAPTURED, "pinned-idea"]} stage="decided" onStageClick={() => {}} onTagClick={() => {}} />,
    );
    expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      "Filter by tag said=assistant",
      "Filter by tag source:claude-code",
      "Filter by tag pinned-idea",
    ]);
  });

  it("reads the proposed tag as undecided and filters by the stored tag from a server a release behind", () => {
    const onTagClick = vi.fn();
    render(<TagList tags={["decision:proposed", "ci"]} onTagClick={onTagClick} onStageClick={() => {}} />);
    expect(screen.queryByRole("button", { name: "Filter by Undecided" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Filter by tag undecided" }));
    expect(onTagClick).toHaveBeenCalledWith("decision:proposed");
  });

  it("never prints proposed, whatever the stage", () => {
    for (const stage of [undefined, "", "decided", "undecided"] as const) {
      const { container, unmount } = render(<TagList tags={CAPTURED} stage={stage} onTagClick={() => {}} />);
      expect(container.textContent).not.toMatch(/proposed/);
      unmount();
    }
  });

  it("reads the assistant's role tag as said=assistant only when no user turn is cited", () => {
    const onTagClick = vi.fn();
    const { container, unmount } = render(
      <TagList tags={["source_role:mixed", "source_role:tool", "source_role:assistant"]} onTagClick={onTagClick} />,
    );
    expect(chipLabels(container)).toEqual(["said=assistant", "source_role:mixed", "source_role:tool"]);
    fireEvent.click(screen.getByRole("button", { name: "Filter by tag said=assistant" }));
    expect(onTagClick).toHaveBeenCalledWith("source_role:assistant");
    unmount();

    const user = render(<TagList tags={["source_role:assistant", "source_role:user"]} onTagClick={() => {}} />);
    expect(chipLabels(user.container)).toEqual(["source_role:assistant", "source_role:user"]);
  });

  it("keeps the stage chip and the worded tags among the three shown", () => {
    const tags = ["ci", "source:claude-code", "redis", "decision:proposed", "source_role:assistant"];
    render(<TagList tags={tags} stage="undecided" onStageClick={() => {}} onTagClick={() => {}} />);
    expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      "Filter by Undecided",
      "Filter by tag said=assistant",
      "Filter by tag ci",
    ]);
    expect(screen.getByText("2 more tags: source:claude-code, redis")).toBeInTheDocument();
  });
});

describe("ListRow", () => {
  it("carries its states as data attributes the stylesheet draws", () => {
    render(
      <ListRow active checked deleted data-testid="row">
        body
      </ListRow>,
    );
    const row = screen.getByTestId("row");
    expect(row).toHaveClass("list-row");
    expect(row).toHaveAttribute("data-active");
    expect(row).toHaveAttribute("data-checked");
    expect(row).toHaveAttribute("data-deleted");
  });
});
