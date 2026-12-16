import { cleanup, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { DiffView } from "./DiffView";

// The memory history panel's line diff: what it shows for equal versions, the marker and
// order of each changed line, the two labels, and an empty version on either side.

afterEach(cleanup);

/** Each diff line as it reads: its marker, then its text. */
function lines(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll(".whitespace-pre-wrap > div"), (l) => l.textContent ?? "");
}

describe("DiffView", () => {
  it("says there is no difference when the versions are equal, and draws no diff", () => {
    const { container } = render(<DiffView prev={"a\nb"} next={"a\nb"} prevLabel="v1" nextLabel="v2" />);
    expect(screen.getByText("No textual difference between these versions.")).toBeTruthy();
    expect(screen.queryByText("− v1")).toBeNull();
    expect(lines(container)).toEqual([]);
  });

  it("marks a removed line with − and an added one with +, in the order they occur", () => {
    const { container } = render(
      <DiffView prev={"keep\nold\ntail"} next={"keep\nnew\ntail\nend"} prevLabel="v1" nextLabel="v2" />,
    );
    expect(lines(container)).toEqual([" keep", "−old", "+new", " tail", "+end"]);
  });

  it("names both versions in its header", () => {
    render(<DiffView prev="before" next="after" prevLabel="version 3" nextLabel="version 4" />);
    expect(screen.getByText("− version 3")).toBeTruthy();
    expect(screen.getByText("+ version 4")).toBeTruthy();
  });

  it("renders an empty version on either side", () => {
    const added = render(<DiffView prev="" next={"one\ntwo"} prevLabel="empty" nextLabel="filled" />);
    expect(lines(added.container).filter((l) => l.startsWith("+"))).toEqual(["+one", "+two"]);
    expect(screen.getByText("− empty")).toBeTruthy();
    cleanup();
    const removed = render(<DiffView prev={"one\ntwo"} next="" prevLabel="filled" nextLabel="empty" />);
    expect(lines(removed.container).filter((l) => l.startsWith("−"))).toEqual(["−one", "−two"]);
    expect(screen.getByText("+ empty")).toBeTruthy();
  });

  // Fails if the tall diff, which scrolls inside its own box and holds no control, takes
  // no keyboard focus: the keys would not scroll it.
  it("lets the keyboard scroll a tall diff, named by its two versions", () => {
    render(<DiffView prev="old" next="new" prevLabel="SKILL.md, revision 2" nextLabel="SKILL.md, revision 3" tall />);
    const box = screen.getByRole("group", { name: "Changes from SKILL.md, revision 2 to SKILL.md, revision 3" });
    expect(box).toHaveAttribute("tabindex", "0");
    expect(box.textContent).toBe("−old+new");
  });

  // Fails if two texts past the edit cap are drawn line by line rather than refused.
  it("says when the versions differ too much to diff", () => {
    const many = (tag: string) => Array.from({ length: 2_001 }, (_, i) => `${tag}${i}`).join("\n");
    const { container } = render(<DiffView prev={many("a")} next={many("b")} prevLabel="v1" nextLabel="v2" />);
    expect(screen.getByText("Too many changes to show a diff; compare the two sides.")).toBeTruthy();
    expect(lines(container)).toEqual([]);
  });

  // Fails if a character that renders as nothing reaches the page raw.
  it("writes a character that does not display as its escape", () => {
    const { container } = render(<DiffView prev="run" next={"run\u{E0041}"} prevLabel="v1" nextLabel="v2" />);
    expect(container.textContent).not.toContain("\u{E0041}");
    expect(container.querySelector('mark.invisible-char[title="invisible character U+E0041"]')).not.toBeNull();
  });
});
