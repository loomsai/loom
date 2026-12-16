import { act, cleanup, fireEvent, render, screen } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CopyButton } from "./CopyButton";

afterEach(cleanup);

describe("CopyButton", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("copies and answers in place with a tick, then returns to its label", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<CopyButton text={() => "the-token"} label="Copy config" />);
    const btn = screen.getByRole("button", { name: "Copy config" });
    await act(async () => {
      fireEvent.click(btn);
    });
    expect(writeText).toHaveBeenCalledWith("the-token");
    expect(btn.textContent).toContain("Copied");
    await act(async () => {
      vi.advanceTimersByTime(2100);
    });
    expect(btn.textContent).toContain("Copy config");
  });

  it("says so when the clipboard refuses", async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) } });
    render(<CopyButton text="x" label="Copy" />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    });
    expect(screen.getByRole("button", { name: "Copy" }).textContent).toContain("Copy failed");
  });
});

// jsdom has no ClipboardItem: this one keeps what it was given, as the browser's would.
class FakeClipboardItem {
  constructor(readonly items: Record<string, Promise<Blob>>) {}
}

describe("CopyButton with text that arrives later", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  const later = () => {
    let answer: (t: string) => void = () => {};
    let refuse: (e: Error) => void = () => {};
    const text = vi.fn(
      () =>
        new Promise<string>((resolve, reject) => {
          answer = resolve;
          refuse = reject;
        }),
    );
    return { text, answer: (t: string) => answer(t), refuse: (e: Error) => refuse(e) };
  };
  const live = () => document.querySelector('[aria-live="polite"]') as HTMLElement;

  it("starts the clipboard write inside the click, before the text arrives", async () => {
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    const write = vi.fn(async (items: FakeClipboardItem[]) => {
      await items[0].items["text/plain"];
    });
    const writeText = vi.fn();
    Object.assign(navigator, { clipboard: { write, writeText } });
    const { text, answer } = later();
    render(<CopyButton text={text} label="Copy diagram" className="" />);
    const btn = screen.getByRole("button", { name: "Copy diagram" });
    fireEvent.click(btn);
    expect(write).toHaveBeenCalledTimes(1);
    await act(async () => answer("flowchart LR"));
    const blob = await write.mock.calls[0][0][0].items["text/plain"];
    expect(blob.type).toBe("text/plain");
    expect(await blob.text()).toBe("flowchart LR");
    expect(writeText).not.toHaveBeenCalled();
    expect(btn.textContent).toContain("Copied");
  });

  it("writes the text once it arrives where the browser has no ClipboardItem", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const { text, answer } = later();
    render(<CopyButton text={text} label="Copy diagram" className="" />);
    fireEvent.click(screen.getByRole("button", { name: "Copy diagram" }));
    expect(writeText).not.toHaveBeenCalled();
    await act(async () => answer("flowchart LR"));
    expect(writeText).toHaveBeenCalledWith("flowchart LR");
  });

  it("reads Copying… while the text is on its way, ignores a click meanwhile, and keeps its name", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const { text, answer } = later();
    render(<CopyButton text={text} label="Copy diagram" className="" />);
    expect(live().textContent).toBe("");
    const btn = screen.getByRole("button", { name: "Copy diagram" });
    await act(async () => {
      fireEvent.click(btn);
    });
    expect(btn.textContent).toContain("Copying…");
    expect(live().textContent).toBe("Copying…");
    await act(async () => {
      fireEvent.click(btn);
    });
    expect(text).toHaveBeenCalledTimes(1);
    await act(async () => answer("flowchart LR"));
    expect(live().textContent).toBe("Copied");
    expect(screen.getByRole("button", { name: "Copy diagram" })).toBe(btn);
    expect(btn).not.toHaveAttribute("aria-live");
    await act(async () => {
      vi.advanceTimersByTime(2100);
    });
    expect(live().textContent).toBe("");
    expect(btn.textContent).toContain("Copy diagram");
  });

  it("says the copy failed when the text never arrives, and tells the caller", async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn() } });
    const { text, refuse } = later();
    const onCopy = vi.fn();
    render(<CopyButton text={text} label="Copy diagram" className="" onCopy={onCopy} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy diagram" }));
    await act(async () => refuse(new Error("boom")));
    expect(screen.getByRole("button", { name: "Copy diagram" }).textContent).toContain("Copy failed — select the text");
    expect(live().textContent).toBe("Copy failed — select the text");
    expect(onCopy).toHaveBeenCalledWith(false);
  });
});
