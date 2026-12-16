// A toast raised with `stays` has no clock: it is read after the surface that raised it
// closed, and leaves when it is dismissed. Every other toast keeps its time.
import { act, cleanup, fireEvent, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ToastViewport, toast } from "./Toast";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("a toast that stays", () => {
  // Fails if the kind's clock still removes it, or if it cannot be dismissed.
  it("a toast raised to stay has no clock and leaves on Dismiss", () => {
    vi.useFakeTimers();
    render(<ToastViewport />);
    act(() => toast("Accepted deploy_window. 2 of its 5 citations were not found.", "info", { stays: true }));
    act(() => vi.advanceTimersByTime(60_000));
    expect(screen.getByText("Accepted deploy_window. 2 of its 5 citations were not found.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Dismiss notification" }));
    expect(screen.queryByText(/citations were not found/)).toBeNull();
  });

  // Fails if the option's check holds every toast on the screen.
  it("a toast raised without it leaves after its time", () => {
    vi.useFakeTimers();
    render(<ToastViewport />);
    act(() => toast("Accepted", "info"));
    expect(screen.getByText("Accepted")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(3_500));
    expect(screen.queryByText("Accepted")).toBeNull();
  });
});
