import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { RestsOnOut } from "../../api/knowledge";
import { UNDECIDED_TIP } from "../../lib/format";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { D2_SCENARIO, D_KEY, D_SCENARIO } from "./fixtures";
import { RestsOnPanel } from "./RestsOnPanel";

const entry = (over: Partial<RestsOnOut>): RestsOnOut => ({
  state: "current",
  readable: true,
  namespace: "code-shop",
  key: D_KEY,
  declared: `code-shop/${D_KEY}`,
  scenario: D_SCENARIO,
  stage: "decided",
  message: "Current",
  ...over,
});

const UNREADABLE = entry({
  state: "unreadable",
  readable: false,
  namespace: "",
  key: "",
  declared: "",
  scenario: "",
  stage: "",
  message: "A decision you can't read",
});
const UNREAD = { ...UNREADABLE, state: "unread", message: "Couldn't read this decision just now; try again." } as const;

function panel(restsOn: RestsOnOut[] | null | undefined, over: { onShowMark?: () => void; onRetry?: () => void } = {}) {
  return render(
    <RestsOnPanel
      restsOn={restsOn}
      owner={{ kind: "loom" }}
      onShowMark={over.onShowMark ?? (() => {})}
      onRetry={over.onRetry ?? (() => {})}
    />,
  );
}

describe("RestsOnPanel", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists each key with scenario, state and Undecided", async () => {
    const proposed = entry({
      key: "decision:0000000000000002",
      scenario: "Chunk uploads at 8 MiB",
      stage: "proposed",
    });
    const { container } = panel([entry({}), proposed]);
    const region = screen.getByRole("region", { name: "Rests on" });
    const [first, second] = within(region).getAllByRole("listitem");
    expect(first).toHaveTextContent(`code-shop/${D_KEY}${D_SCENARIO}Current`);
    expect(within(first).queryByText("Undecided")).toBeNull();
    expect(within(second).getByText("Undecided")).toBeInTheDocument();
    expect(within(second).getByRole("button", { name: "About undecided" })).toBeInTheDocument();
    await userEvent.hover(within(second).getByRole("button", { name: "About undecided" }));
    expect((await screen.findAllByText(UNDECIDED_TIP)).length).toBeGreaterThan(0);
    expect(region).toHaveTextContent("Set by decisions: in this document's frontmatter.");
    // Read-only: no field, and no button but the info button.
    expect(within(region).queryByRole("textbox")).toBeNull();
    expect(
      within(region)
        .getAllByRole("button")
        .map((b) => b.textContent || b.getAttribute("aria-label")),
    ).toEqual(["About undecided"]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("unreadable entry shows no key", () => {
    panel([UNREADABLE]);
    const item = screen.getByRole("listitem");
    expect(item).toHaveTextContent("A decision you can't read");
    expect(item.textContent).not.toMatch(/decision:/);
  });

  it("every changed kind offers see Possibly stale", async () => {
    const onShowMark = vi.fn();
    const messages = [
      `Changed: superseded by ${D2_SCENARIO} on 2026-12-14`,
      "Changed: revised on 2026-12-14",
      "Changed: outcome recorded: it worked on 2026-12-14",
      "Changed: outcome recorded: it did not work on 2026-12-14",
      "Changed: withdrawn on 2026-12-14",
      "Changed: expired on 2026-12-14",
    ];
    panel(
      messages.map((message, i) => entry({ state: "changed", key: `decision:000000000000000${i}`, message })),
      { onShowMark },
    );
    const items = screen.getAllByRole("listitem");
    expect(items).toHaveLength(messages.length);
    for (const [i, item] of items.entries()) {
      expect(item).toHaveTextContent(`${messages[i]}; see Possibly stale`);
      await userEvent.click(within(item).getByRole("button", { name: "see Possibly stale" }));
    }
    expect(onShowMark).toHaveBeenCalledTimes(messages.length);
  });

  it("Retry moves the focus to the heading once the decisions are read", async () => {
    const onRetry = vi.fn();
    const { rerender } = panel([UNREAD, UNREAD], { onRetry });
    const answer = (restsOn: RestsOnOut[]) =>
      rerender(<RestsOnPanel restsOn={restsOn} owner={null} onShowMark={() => {}} onRetry={onRetry} />);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    // The read fails again: the line stays and Retry keeps the focus.
    answer([UNREAD, UNREAD]);
    const retry = screen.getByRole("button", { name: "Retry" });
    expect(document.activeElement).toBe(retry);
    await userEvent.click(retry);
    expect(onRetry).toHaveBeenCalledTimes(2);
    answer([entry({})]);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Rests on" }));
  });

  it("a read another Retry asked for leaves the focus where it is", async () => {
    const { rerender } = panel([UNREAD]);
    const answer = (restsOn: RestsOnOut[]) =>
      rerender(<RestsOnPanel restsOn={restsOn} owner={null} onShowMark={() => {}} onRetry={() => {}} />);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    answer([UNREAD]);
    // The callout's Retry, pressed next, reads the document again and succeeds.
    const elsewhere = document.body.appendChild(document.createElement("button"));
    elsewhere.focus();
    answer([entry({})]);
    expect(document.activeElement).toBe(elsewhere);
    elsewhere.remove();
  });

  it("an unknown bare key shows the namespace hint", () => {
    const message = `Not linked: not found in team-arch, or not readable. Write code-shop/${D_KEY}.`;
    panel([
      entry({
        state: "not_linked",
        reason: "unknown",
        namespace: "team-arch",
        scenario: "",
        stage: "",
        declared: D_KEY,
        message,
      }),
    ]);
    expect(screen.getByRole("listitem")).toHaveTextContent(message);
  });

  it("unread entries show the retry line, not the access line", async () => {
    const onRetry = vi.fn();
    panel([UNREAD, UNREAD], { onRetry });
    const region = screen.getByRole("region", { name: "Rests on" });
    expect(region).toHaveTextContent("Couldn't read the decisions this document rests on; try again.");
    expect(within(region).getAllByText("Couldn't read this decision just now; try again.")).toHaveLength(2);
    expect(region).not.toHaveTextContent("A decision you can't read");
    expect(region.textContent).not.toMatch(/decision:/);
    await userEvent.click(within(region).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("draws nothing for a document that names no decision", () => {
    expect(panel([]).container).toBeEmptyDOMElement();
  });

  it("absent field renders nothing", () => {
    const { container } = panel(undefined);
    expect(container).toBeEmptyDOMElement();
    cleanup();
    expect(panel(null).container).toBeEmptyDOMElement();
  });
});
