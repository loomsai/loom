import { act, cleanup, fireEvent, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { InYourSessions } from "./InYourSessions";

// What a namespace's or a collection's row says it gives the caller's agent sessions once
// it is taken up.

const noTakeUp = () => Promise.resolve();

describe("InYourSessions", () => {
  afterEach(cleanup);

  it("says the plugins add a namespace's file rules and covering documents", () => {
    render(<InYourSessions entry={{ in_sessions: true }} onTakeUp={noTakeUp} />);
    expect(screen.getByText("In your sessions: its guide and pinned memories at session start.")).toBeTruthy();
    expect(
      screen.getByText(
        "With the Loom coding plugins: its file rules and the documents that cover a file you read or edit.",
      ),
    ).toBeTruthy();
  });

  it("says nothing of file rules for a namespace that is not taken up", () => {
    render(<InYourSessions entry={{ in_sessions: false }} onTakeUp={noTakeUp} />);
    expect(screen.getByText("Not in your sessions.")).toBeTruthy();
    expect(screen.queryByText(/file rules/)).toBeNull();
  });

  it("says a taken-up collection's documents reach the file hook", () => {
    render(<InYourSessions entry={{ in_sessions: true }} kind="documents" onTakeUp={noTakeUp} />);
    expect(
      screen.getByText(
        "In your sessions: with the Loom coding plugins, its documents that cover a file you read or edit.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/pinned memories/)).toBeNull();
  });

  it("offers a collection's take-up with the hook's hint", async () => {
    render(<InYourSessions entry={{ in_sessions: false }} kind="documents" onTakeUp={noTakeUp} />);
    const button = screen.getByRole("button", { name: "Take it up" });
    act(() => button.focus());
    fireEvent.focus(button);
    expect(
      await screen.findAllByText(
        "The coding plugins' file hook offers its documents that cover a file you read or edit.",
      ),
    ).not.toHaveLength(0);
  });

  it("states nothing for a row that says nothing", () => {
    const { container } = render(<InYourSessions entry={{ in_sessions: null }} kind="documents" onTakeUp={noTakeUp} />);
    expect(container.textContent).toBe("");
  });
});
