import userEvent from "@testing-library/user-event";
import { useLayoutEffect, useRef, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { keepFocusThroughLoading } from "../../lib/clickUiFixes";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { Modal } from "./Modal";
import { RowMenu } from "./RowMenu";

describe("Modal", () => {
  // main.tsx starts the Click UI focus correction the opener fallback reads.
  let stop = () => {};
  beforeEach(() => {
    stop = keepFocusThroughLoading();
  });
  afterEach(() => stop());

  it("closes on one Escape, even with focus on its close button", async () => {
    const onOpenChange = vi.fn();
    render(
      <Modal open onOpenChange={onOpenChange} title="Help">
        <p>Body</p>
      </Modal>,
    );
    const close = screen.getByRole("button", { name: "Close" });
    close.focus();
    fireEvent.focus(close);
    // Click UI's own close has no tooltip, so nothing else answers the first Escape.
    expect(close).not.toHaveAttribute("data-state");
    fireEvent.keyDown(close, { key: "Escape" });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("returns focus to a busy button that lost focus before the dialog opened", async () => {
    function Generate() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>
            Generate token
          </button>
          <Modal open={open} onOpenChange={setOpen} title="Token generated" />
        </>
      );
    }
    render(<Generate />);
    const opener = screen.getByRole("button", { name: "Generate token" });
    opener.focus();
    fireEvent.keyDown(opener, { key: "Enter" });
    // Click UI disables a loading button, which drops focus to the body before the dialog opens.
    opener.blur();
    expect(document.activeElement).toBe(document.body);
    act(() => opener.click());
    fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(opener).toHaveFocus());
  });

  it("returns focus to the button a click pressed, not to an earlier focus", async () => {
    function Page() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <input aria-label="Search Loom" />
          <button type="button" onClick={() => setOpen(true)}>
            Add memory
          </button>
          <Modal open={open} onOpenChange={setOpen} title="Add memory" />
        </>
      );
    }
    render(<Page />);
    screen.getByRole("textbox", { name: "Search Loom" }).focus();
    screen.getByRole("textbox", { name: "Search Loom" }).blur();
    // Safari: a click presses a button without focusing it.
    const add = screen.getByRole("button", { name: "Add memory" });
    fireEvent.pointerDown(add);
    act(() => add.click());
    fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(add).toHaveFocus());
  });

  // styles.css pads the title clear of the close button by Click UI's test id; a Click UI
  // release that drops the id would let a long title run under the button.
  it("draws its title on the element styles.css pads", () => {
    render(<Modal open onOpenChange={() => {}} title="A long title that would reach the close button" />);
    expect(
      screen.getByText("A long title that would reach the close button").closest("[data-testid='click-dialog-title']"),
    ).not.toBeNull();
  });
});

describe("Modal opened from the assistant panel", () => {
  it("sends the focus to the page's h1 when the panel that opened it has closed", async () => {
    function Page() {
      const [open, setOpen] = useState(false);
      const [panelOpen, setPanelOpen] = useState(true);
      return (
        <>
          <main id="main">
            <h1>Documents</h1>
          </main>
          <section data-assistant-panel="" data-open={panelOpen ? "" : undefined}>
            <button type="button" onClick={() => setOpen(true)}>
              spec.pdf
            </button>
          </section>
          <button type="button" onClick={() => setPanelOpen(false)}>
            close panel
          </button>
          <Modal
            open={open}
            onOpenChange={(v) => {
              setOpen(v);
              if (!v) setPanelOpen(false);
            }}
            title="Preview"
          />
        </>
      );
    }
    render(<Page />);
    const opener = screen.getByRole("button", { name: "spec.pdf" });
    opener.focus();
    fireEvent.click(opener);
    await screen.findByRole("dialog");
    fireEvent.keyDown(screen.getByRole("button", { name: "Close" }), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(screen.getByRole("heading", { name: "Documents" })).toHaveFocus());
  });
});

// Each page is drawn in <main id="main"> under an h1, as the app draws a view: the heading is
// where a dialog with no opener left sends the focus.
describe("Modal whose opener is gone", () => {
  /** A 0 ms timer queued now runs after every one a closing dialog has queued. */
  const afterClose = () => act(() => new Promise<void>((done) => setTimeout(done, 0)));

  // The record of the control last pressed, which a dialog opened with the focus on the
  // body reads.
  let stop = () => {};
  beforeEach(() => {
    stop = keepFocusThroughLoading();
  });
  afterEach(async () => {
    stop();
    // A dialog still open leaves with its page, and its close places the focus in a timer,
    // or in a second one when the dialog under it left too: both run before the next page
    // is drawn.
    cleanup();
    await afterClose();
    await afterClose();
  });

  const heading = () => screen.getByRole("heading", { name: "Rules" });
  /** Counts the times the page's heading takes the focus. */
  const headingFocused = () => {
    const focused = vi.fn();
    heading().addEventListener("focus", focused);
    return focused;
  };

  // Fails when a dialog whose opener is no longer in the document leaves the focus on the body.
  it("gives the focus to the page's heading when its opener left the page while it was open", async () => {
    function Page() {
      const [open, setOpen] = useState(false);
      const [empty, setEmpty] = useState(true);
      return (
        <main id="main">
          <h1>Rules</h1>
          {empty && (
            <button type="button" onClick={() => setOpen(true)}>
              Add rule
            </button>
          )}
          <Modal open={open} onOpenChange={setOpen} title="Add rule">
            <button
              type="button"
              onClick={() => {
                setEmpty(false);
                setOpen(false);
              }}
            >
              Save
            </button>
          </Modal>
        </main>
      );
    }
    const user = userEvent.setup();
    render(<Page />);
    await user.click(screen.getByRole("button", { name: "Add rule" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(heading()).toHaveFocus());
  });

  // Fails when the dialog records the menu's item, which leaves with its menu, as its
  // opener, or when the focus it gives back opens the tooltip over the control beside the
  // menu's button.
  it("gives the focus back to the button of the menu whose item opened it", async () => {
    function Page() {
      const [open, setOpen] = useState(false);
      return (
        <main id="main">
          <h1>Rules</h1>
          <RowMenu name="runbooks" items={[{ label: "Delete…", onSelect: () => setOpen(true) }]} />
          <button type="button">Next</button>
          <Modal open={open} onOpenChange={setOpen} title="Delete runbooks?">
            <button type="button" onClick={() => setOpen(false)}>
              Cancel
            </button>
          </Modal>
        </main>
      );
    }
    const user = userEvent.setup();
    render(<Page />);
    const trigger = screen.getByRole("button", { name: "Actions for runbooks" });

    trigger.focus();
    await user.keyboard("{Enter}");
    await waitFor(() => expect(screen.getByRole("menuitem", { name: "Delete…" })).toHaveFocus());
    await user.keyboard("{Enter}");
    await screen.findByRole("dialog", { name: "Delete runbooks?" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("tooltip")).toBeNull();
    // The next focus is the person's own, and it opens the tooltip.
    await user.tab();
    await user.tab({ shift: true });
    expect(trigger).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("More actions");

    await user.click(trigger);
    await user.click(await screen.findByRole("menuitem", { name: "Delete…" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete runbooks?" });
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  // Fails when a dialog opened by the address leaves the focus on the body, or takes a
  // control of a dialog that closed earlier for its opener.
  it("gives the focus to the page's heading when no control opened it", async () => {
    // What holds the focus once the dialog's close has been handled, before any later timer.
    const heldAtClose = vi.fn();
    function Page({ fromAddress }: { fromAddress: boolean }) {
      const [first, setFirst] = useState(false);
      const [closed, setClosed] = useState(false);
      return (
        <main id="main">
          <h1>Rules</h1>
          <button type="button" onClick={() => setFirst(true)}>
            Add rule
          </button>
          <Modal open={first} onOpenChange={setFirst} title="Add rule">
            <button type="button" onClick={() => setFirst(false)}>
              Cancel
            </button>
          </Modal>
          <Modal
            open={fromAddress && !closed}
            onOpenChange={(open) => setClosed(!open)}
            title="Problem report"
            onCloseAutoFocus={() => queueMicrotask(() => heldAtClose(document.activeElement))}
          />
        </main>
      );
    }
    const user = userEvent.setup();
    render(<Page fromAddress />);
    await screen.findByRole("dialog", { name: "Problem report" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(heading()).toHaveFocus());
    cleanup();

    // The control last pressed is the Cancel of a dialog that has closed.
    const page = render(<Page fromAddress={false} />);
    const add = screen.getByRole("button", { name: "Add rule" });
    await user.click(add);
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(add).toHaveFocus());
    add.blur();
    expect(document.activeElement).toBe(document.body);
    heldAtClose.mockClear();
    page.rerender(<Page fromAddress />);
    await screen.findByRole("dialog", { name: "Problem report" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(heading()).toHaveFocus());
    // At once: the dialog that held the Cancel was never under this one, so nothing is waited for.
    expect(heldAtClose.mock.calls).toEqual([[heading()]]);
  });

  // Fails when the focus is left on the body, or goes to the page behind a dialog that is
  // still open.
  it("gives the focus to the dialog under it when its opener there is gone", async () => {
    function Page() {
      const [outer, setOuter] = useState(false);
      const [inner, setInner] = useState(false);
      const [listed, setListed] = useState(true);
      return (
        <main id="main">
          <h1>Rules</h1>
          <button type="button" onClick={() => setOuter(true)}>
            Edit rule
          </button>
          <Modal open={outer} onOpenChange={setOuter} title="Edit rule">
            {listed && (
              <button type="button" onClick={() => setInner(true)}>
                Remove condition
              </button>
            )}
          </Modal>
          <Modal open={inner} onOpenChange={setInner} title="Remove condition?" layer="confirm">
            <button type="button" onClick={() => setListed(false)}>
              Remove
            </button>
          </Modal>
        </main>
      );
    }
    const user = userEvent.setup();
    render(<Page />);
    const focused = headingFocused();
    await user.click(screen.getByRole("button", { name: "Edit rule" }));
    await user.click(await screen.findByRole("button", { name: "Remove condition" }));
    // The opener leaves a step before the close: one that leaves in the closing commit is
    // answered by the outer dialog's own focus trap.
    await user.click(await screen.findByRole("button", { name: "Remove" }));
    expect(screen.queryByRole("button", { name: "Remove condition" })).toBeNull();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.getByRole("dialog", { name: "Edit rule" })).toHaveFocus());
    expect(screen.queryByRole("dialog", { name: "Remove condition?" })).toBeNull();
    expect(focused).not.toHaveBeenCalled();
  });

  // Fails when the dialog sends the focus to the heading although the page has placed it.
  it("leaves a focus the page placed as the opener left", async () => {
    function Page() {
      const [open, setOpen] = useState(false);
      const [empty, setEmpty] = useState(true);
      const search = useRef<HTMLInputElement>(null);
      useLayoutEffect(() => {
        if (!empty) search.current?.focus();
      }, [empty]);
      return (
        <main id="main">
          <h1>Rules</h1>
          <input aria-label="Search rules" ref={search} />
          {empty && (
            <button type="button" onClick={() => setOpen(true)}>
              Add rule
            </button>
          )}
          {open && (
            <Modal open onOpenChange={setOpen} title="Add rule">
              <button
                type="button"
                onClick={() => {
                  setEmpty(false);
                  setOpen(false);
                }}
              >
                Save
              </button>
            </Modal>
          )}
        </main>
      );
    }
    const user = userEvent.setup();
    render(<Page />);
    const focused = headingFocused();
    await user.click(screen.getByRole("button", { name: "Add rule" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await afterClose();
    expect(screen.getByRole("textbox", { name: "Search rules" })).toHaveFocus();
    expect(focused).not.toHaveBeenCalled();
  });

  // Fails when the inner dialog, whose opener left with the outer one, sends the focus to
  // the heading before the outer dialog gives it back to the page's button.
  it("moves no focus when the dialog under it closes with it", async () => {
    function Page() {
      const [outer, setOuter] = useState(false);
      const [inner, setInner] = useState(false);
      return (
        <main id="main">
          <h1>Rules</h1>
          <button type="button" onClick={() => setOuter(true)}>
            Edit rule
          </button>
          {/* Drawn before the outer dialog, so its close is handled first. */}
          <Modal open={inner} onOpenChange={setInner} title="Discard changes?" layer="confirm">
            <button
              type="button"
              onClick={() => {
                setInner(false);
                setOuter(false);
              }}
            >
              Discard
            </button>
          </Modal>
          <Modal open={outer} onOpenChange={setOuter} title="Edit rule">
            <button type="button" onClick={() => setInner(true)}>
              Cancel
            </button>
          </Modal>
        </main>
      );
    }
    const user = userEvent.setup();
    render(<Page />);
    const focused = headingFocused();
    const edit = screen.getByRole("button", { name: "Edit rule" });
    await user.click(edit);
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    await user.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(edit).toHaveFocus());
    await afterClose();
    expect(edit).toHaveFocus();
    expect(focused).not.toHaveBeenCalled();
  });

  // Fails when a dialog whose opener sat in a dialog that closed earlier moves no focus.
  it("gives the focus to the page's heading when it took over from the dialog that held its opener", async () => {
    function Page() {
      const [first, setFirst] = useState(true);
      const [second, setSecond] = useState(false);
      return (
        <main id="main">
          <h1>Rules</h1>
          <Modal open={first} onOpenChange={setFirst} title="Edit rule">
            <button
              type="button"
              onClick={() => {
                setFirst(false);
                setSecond(true);
              }}
            >
              Delete
            </button>
          </Modal>
          <Modal open={second} onOpenChange={setSecond} title="Delete rule?" />
        </main>
      );
    }
    const user = userEvent.setup();
    render(<Page />);
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    await screen.findByRole("dialog", { name: "Delete rule?" });
    expect(screen.queryByRole("dialog", { name: "Edit rule" })).toBeNull();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(heading()).toHaveFocus());
  });
});
