// A toast's `onLeave` runs once when the toast leaves by any way but its action: its close
// button, `dismissToast`, pushed off the stack, or replaced under its key; never when its
// action runs, and once even where React runs a state updater twice.
import { StrictMode } from "react";
import userEvent from "@testing-library/user-event";
import { act, cleanup, render, screen, within } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { dismissToast, toast, ToastViewport } from "./Toast";

afterEach(() => {
  cleanup();
});

const card = (said: string) => screen.getByText(said).closest("[data-toast-kind]") as HTMLElement;

describe("a toast's onLeave", () => {
  it("runs once when its close button dismisses it", async () => {
    render(<ToastViewport />);
    const onLeave = vi.fn();
    act(() => void toast("Rejected order.", "ok", { onLeave, action: { label: "Undo", run: () => {} } }));
    await userEvent.click(within(card("Rejected order.")).getByRole("button", { name: "Dismiss notification" }));
    expect(onLeave).toHaveBeenCalledTimes(1);
  });

  it("never runs when its action runs", async () => {
    render(<ToastViewport />);
    const onLeave = vi.fn();
    const run = vi.fn();
    act(() => void toast("Rejected order.", "ok", { onLeave, action: { label: "Undo", run } }));
    await userEvent.click(within(card("Rejected order.")).getByRole("button", { name: "Undo" }));
    expect(run).toHaveBeenCalledTimes(1);
    expect(onLeave).not.toHaveBeenCalled();
    expect(screen.queryByText("Rejected order.")).toBeNull();
  });

  it("runs once when later toasts push it off the stack, under a doubled updater", () => {
    render(
      <StrictMode>
        <ToastViewport />
      </StrictMode>,
    );
    const onLeave = vi.fn();
    act(() => void toast("First", "ok", { onLeave, action: { label: "Undo", run: () => {} } }));
    act(() => {
      for (let i = 0; i < 3; i++) toast(`Later ${i}`, "info");
    });
    expect(onLeave).not.toHaveBeenCalled();
    act(() => void toast("Later 3", "info"));
    expect(screen.queryByText("First")).toBeNull();
    expect(onLeave).toHaveBeenCalledTimes(1);
  });

  it("runs once when a toast under its key replaces it", () => {
    render(<ToastViewport />);
    const onLeave = vi.fn();
    act(() => void toast("One", "ok", { key: "k", onLeave }));
    act(() => void toast("Two", "ok", { key: "k" }));
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("One")).toBeNull();
  });
});

describe("dismissToast", () => {
  it("removes the toast toast() returned, and only that one", () => {
    render(<ToastViewport />);
    const onLeave = vi.fn();
    let id = 0;
    act(() => {
      id = toast("Rejected order.", "ok", { onLeave, action: { label: "Undo", run: () => {} } });
      toast("Another", "info");
    });
    act(() => dismissToast(id));
    expect(screen.queryByText("Rejected order.")).toBeNull();
    expect(screen.getByText("Another")).toBeInTheDocument();
    expect(onLeave).toHaveBeenCalledTimes(1);
    act(() => dismissToast(id));
    expect(onLeave).toHaveBeenCalledTimes(1);
  });
});
