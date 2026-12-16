import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it } from "vitest";
import type { MarkOut } from "../../api/knowledge";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { calloutId, DocumentText, JumpList, jumpTitle, jumpToCallout } from "./DocumentText";
import { mark } from "./fixtures";

const TEXT = ["# Guide", "Intro.", "## Setup", "Run it.", "## Config", "Edit it."].join("\n");

const callout = (m: MarkOut) => (
  <section id={calloutId(m)} tabIndex={-1} aria-label={`callout ${m.section}`}>
    {m.section}
  </section>
);

describe("DocumentText", () => {
  afterEach(cleanup);

  it("draws each callout directly above the first line of its section, the document level above the text", () => {
    const marks = [
      mark({ mark_id: "m-cfg", section: "Config", line: 5 }),
      mark({ mark_id: "m-doc", section: "", line: 0 }),
      mark({ mark_id: "m-top", section: "Guide", line: 1 }),
    ];
    const { container } = render(<DocumentText text={TEXT} marks={marks} callout={callout} />);
    const order = [...container.querySelectorAll("section, pre")].map((el) =>
      el.tagName === "PRE" ? `pre:${el.textContent?.split("\n")[0]}` : el.getAttribute("aria-label"),
    );
    expect(order).toEqual(["callout ", "callout Guide", "pre:# Guide", "callout Config", "pre:## Config"]);
  });
});

describe("JumpList", () => {
  afterEach(cleanup);

  it("is titled by the trust word, with the marks back to their text named apart, with no axe violation", async () => {
    const marks = [mark(), mark({ mark_id: "m-2", trust: "code_moved" }), mark({ mark_id: "m-3", trust: "back" })];
    expect(jumpTitle(marks)).toBe("Possibly stale (1) · Code moved (1) · Code back to anchored text (1)");
    const { container } = render(<JumpList marks={marks} onJump={() => {}} />);
    expect(screen.getByRole("region", { name: jumpTitle(marks) })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("opens the closed text and moves focus to the callout", async () => {
    const m = mark({ section: "Config", line: 5 });
    function View() {
      const [shown, setShown] = useState(false);
      return (
        <>
          <JumpList marks={[m]} onJump={(x) => jumpToCallout(x, () => setShown(true))} />
          {shown && <DocumentText text={TEXT} marks={[m]} callout={callout} />}
        </>
      );
    }
    render(<View />);
    await userEvent.click(screen.getByRole("button", { name: /Config/ }));
    expect(screen.getByRole("region", { name: "callout Config" })).toHaveFocus();
  });
});
