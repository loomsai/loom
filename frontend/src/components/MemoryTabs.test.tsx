import { cleanup, fireEvent, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { MemoryTabs } from "./MemoryTabs";

describe("MemoryTabs", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("marks the current tab and switches route on a plain click only", async () => {
    const setView = vi.fn();
    useStore.setState({ setView });
    const { container } = render(<MemoryTabs active="memories" />);
    const memories = screen.getByRole("tab", { name: "Memories" });
    const recall = screen.getByRole("tab", { name: "Recall" });
    expect(memories).toHaveAttribute("aria-selected", "true");
    expect(memories).toHaveAttribute("aria-current", "page");
    expect(recall).toHaveAttribute("href");

    fireEvent.mouseDown(recall, { button: 0, metaKey: true });
    expect(setView).not.toHaveBeenCalled();
    fireEvent.mouseDown(recall, { button: 0 });
    expect(setView).toHaveBeenCalledWith("recall");
    expect(await axeViolations(container)).toEqual([]);
  });

  // What the namespace's usage says as a whole is the assistant's starters, not a tab.
  it("has the Memories, Recall and Copy rules tabs only", () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    render(<MemoryTabs active="recall" />);
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Memories", "Recall", "Copy rules"]);
    expect(screen.queryByRole("tab", { name: "Insights" })).toBeNull();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Memories" }), { button: 0 });
    expect(navigate).toHaveBeenCalledWith("memories", { query: {} });
  });

  // Fails if the third tab is not a link to its own route, or a plain click goes elsewhere.
  it("opens Copy rules at its own address", async () => {
    const setView = vi.fn();
    useStore.setState({ setView });
    const { container } = render(<MemoryTabs active="copy-rules" />);
    const rules = screen.getByRole("tab", { name: "Copy rules" });
    expect(rules).toHaveAttribute("aria-current", "page");
    expect(rules.getAttribute("href")).toMatch(/^\/copy-rules/);
    expect(screen.getByRole("tab", { name: "Recall" }).getAttribute("href")).toMatch(/^\/recall/);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Recall" }), { button: 0 });
    expect(setView).toHaveBeenCalledWith("recall");
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    render(<MemoryTabs active="memories" />);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Copy rules" }), { button: 0 });
    expect(setView).toHaveBeenLastCalledWith("copy-rules");
  });
});
