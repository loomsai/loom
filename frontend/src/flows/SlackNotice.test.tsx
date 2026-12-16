/**
 * The notice a person posts in each channel of a slack source: Loom's text with the
 * form's contact appended, read-only, copied whole by Copy notice; without a text it says
 * the notice could not be built and offers nothing to copy.
 */
import { act, cleanup, fireEvent, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../test/axe";
import { NO_NOTICE, SlackAttestation, SlackNotice } from "./SlackNotice";

const NOTICE =
  "Loom now reads the public messages of this channel posted from now on, so that people and agents with access to Engineering in Loom can search and cite them.";

afterEach(cleanup);

describe("SlackNotice", () => {
  it("shows the text with the contact, and copies both", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<SlackNotice notice={NOTICE} names={["#design"]} contact="#privacy" />);
    expect(screen.getByRole("heading", { name: "Notice to post in each channel" })).toBeInTheDocument();
    expect(screen.getByText("Post this in #design before you tick the box below.")).toBeInTheDocument();
    const text = `${NOTICE} You can also write to #privacy.`;
    expect(screen.getByText(text)).toBeInTheDocument();
    const copy = screen.getByRole("button", { name: "Copy notice" });
    await act(async () => {
      fireEvent.click(copy);
    });
    expect(writeText).toHaveBeenCalledWith(text);
    expect(copy.textContent).toContain("Copied");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("takes the lead its caller gives", () => {
    render(<SlackNotice notice={NOTICE} names={["#design"]} lead="Post this in a channel again." />);
    expect(screen.getByText("Post this in a channel again.")).toBeInTheDocument();
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
  });

  it("says when there is no notice", () => {
    render(<SlackNotice notice="" names={["#design"]} />);
    expect(screen.getByText(NO_NOTICE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy notice" })).toBeNull();
  });
});

describe("SlackAttestation", () => {
  it("ties the checkbox to its help, the notice and the line under it until ticked", async () => {
    const onChange = vi.fn();
    // In a landmark, as in the dialogs that hold it.
    const { rerender } = render(
      <main>
        <SlackAttestation notice={NOTICE} names={["#design"]} days={0} checked={false} onChange={onChange} />
      </main>,
    );
    const box = screen.getByRole("checkbox", {
      name: "I've told the members of #design that Loom reads this channel from now on",
    });
    const described = (box.getAttribute("aria-describedby") ?? "").split(" ");
    const texts = described.map((id) => document.getElementById(id)?.textContent ?? "");
    expect(texts[0]).toContain("Check first: Loom confirms each channel is public and has the app.");
    expect(texts[1]).toBe(NOTICE);
    expect(texts[2]).toBe("Tick this box once the notice is posted in each channel.");
    expect(screen.getByRole("link", { name: /Slack setup guide/ })).toBeInTheDocument();
    fireEvent.click(box);
    expect(onChange).toHaveBeenCalledWith(true);
    expect(await axeViolations(document.body)).toEqual([]);
    rerender(
      <main>
        <SlackAttestation notice={NOTICE} names={["#design"]} days={0} checked onChange={onChange} />
      </main>,
    );
    expect(screen.queryByText("Tick this box once the notice is posted in each channel.")).toBeNull();
  });

  it("keeps the checkbox off without a notice", () => {
    render(<SlackAttestation notice="" names={["#design"]} days={30} checked={false} onChange={vi.fn()} />);
    expect(screen.getByRole("checkbox", { name: /I've told the members of #design/ })).toBeDisabled();
  });
});
