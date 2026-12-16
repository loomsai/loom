import type { ReactElement } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeDiagram, CodeUnit } from "../api";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { ExploreTab } from "./Code";

// Explore copies each definition's calls diagram: the click starts the clipboard write before
// the diagram is read, which Safari requires, and the source shows folded once read.

const codeSearch = vi.fn();
const codeSymbol = vi.fn();
const codeCallers = vi.fn();
const codeCallees = vi.fn();
const codeDiagram = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    codeSearch: (...a: unknown[]) => codeSearch(...a),
    codeSymbol: (...a: unknown[]) => codeSymbol(...a),
    codeCallers: (...a: unknown[]) => codeCallers(...a),
    codeCallees: (...a: unknown[]) => codeCallees(...a),
    codeDiagram: (...a: unknown[]) => codeDiagram(...a),
  };
});
// The symbol panel's Docs covering section reads too: no section covers it here.
vi.mock("../api/knowledgeCovering", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeCovering")>()),
  knowledgeCovering: async () => ({
    repo: "",
    code_namespace: "",
    rows: [],
    total: 0,
    checked: { state: "checked", reason: "", note: "" },
  }),
}));

// jsdom has no ClipboardItem: this one keeps what it was given, as the browser's would.
class FakeClipboardItem {
  constructor(readonly items: Record<string, Promise<Blob>>) {}
}

const ID = { org: "dev", namespace: "code-acme" };

const unit = (over: Partial<CodeUnit>): CodeUnit => ({
  unit_id: "",
  path: "src/app.py",
  start_line: 3,
  end_line: 9,
  symbol: "load",
  kind: "function",
  signature: "",
  body: "",
  elided: false,
  description: "",
  tier: "",
  score: 0,
  churn: 0,
  amp: 0,
  tested: false,
  ...over,
});

const diagram = (mermaid: string): CodeDiagram => ({
  summary: "Drew load's callers and callees.",
  as_of: "abcdef1234567890",
  tier: "mixed",
  epistemic: "exact",
  causes: [],
  mermaid,
  nodes: 3,
  edges: 2,
  truncated: false,
  omitted_nodes: 0,
  omitted_edges: 0,
  node_index: [],
  unplaced: [],
  cached: false,
  trace_run_id: "",
});

function deferred<T>() {
  let resolve: (v: T) => void = () => {};
  let reject: (e: unknown) => void = () => {};
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Searches, then opens `load` from the results: the symbol panel lists its definitions. */
async function openLoad(defs: CodeUnit[], wrap: (tab: ReactElement) => ReactElement = (tab) => tab) {
  codeSearch.mockResolvedValue({
    results: [unit({ unit_id: "u-hit" })],
    route: "hybrid",
    abstain: false,
    abstain_reason: "",
    retrieval_risk: "low",
    retrieval_confidence: 0.9,
    tokens_returned: 10,
  });
  codeSymbol.mockResolvedValue({ definitions: defs, ambiguous: defs.length > 1 });
  const view = render(wrap(<ExploreTab id={ID} />));
  fireEvent.change(screen.getByLabelText("Search code"), { target: { value: "load" } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  fireEvent.click(await screen.findByRole("button", { name: "load" }));
  await screen.findByText("Ambiguous");
  return view;
}

const copyButtons = () => screen.getAllByRole("button", { name: /^Copy calls diagram of / });

beforeEach(() => {
  for (const f of [codeSearch, codeSymbol, codeCallers, codeCallees, codeDiagram]) f.mockReset();
  codeCallers.mockResolvedValue({ edges: [], seed_symbols: [], truncated: false });
  codeCallees.mockResolvedValue({ edges: [], seed_symbols: [], truncated: false });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Explore calls diagram", () => {
  it("offers a copy under each definition, writing before the read answers", async () => {
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    const write = vi.fn(async (items: FakeClipboardItem[]) => {
      await items[0].items["text/plain"];
    });
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { write, writeText } });
    const read = deferred<CodeDiagram>();
    codeDiagram.mockReturnValue(read.promise);
    const { container } = await openLoad([unit({ unit_id: "u-1" }), unit({ unit_id: "u-2", path: "src/legacy.py" })]);
    // The symbol panel's definitions, not the search results.
    expect(copyButtons()).toHaveLength(2);

    fireEvent.click(copyButtons()[0]);
    expect(write).toHaveBeenCalledTimes(1);
    expect(write.mock.calls[0][0][0]).toBeInstanceOf(FakeClipboardItem);
    expect(codeDiagram).toHaveBeenCalledWith(ID, { kind: "calls", symbol_id: "u-1" });
    await act(async () => read.resolve(diagram("flowchart LR\n  a --> load")));
    expect(await (await write.mock.calls[0][0][0].items["text/plain"]).text()).toBe(
      "```mermaid\nflowchart LR\n  a --> load\n```\n",
    );
    const fold = screen.getByText("Calls diagram source").closest("details") as HTMLDetailsElement;
    expect(fold.open).toBe(false);
    expect(within(fold).getByLabelText("Calls diagram of load at src/app.py:3 as Mermaid")).toHaveTextContent(
      "a --> load",
    );
    expect(await axeViolations(container)).toEqual([]);

    // The second click copies what the first read, at once.
    await act(async () => {
      fireEvent.click(copyButtons()[0]);
    });
    expect(writeText).toHaveBeenCalledWith("```mermaid\nflowchart LR\n  a --> load\n```\n");
    expect(codeDiagram).toHaveBeenCalledTimes(1);
  });

  // The panel lists several definitions when a name is ambiguous, so each copy and each
  // source names its definition (axe: landmark-unique).
  it("names each definition's copy and source, so two open sources read apart", async () => {
    // A refused clipboard opens each source.
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) } });
    codeDiagram.mockResolvedValue(diagram("flowchart LR"));
    const { container } = await openLoad([
      unit({ unit_id: "u-1" }),
      unit({ unit_id: "u-2", path: "src/legacy.py", start_line: 12 }),
    ]);
    for (const at of ["src/app.py:3", "src/legacy.py:12"]) {
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: `Copy calls diagram of load at ${at}` }));
      });
      const source = await screen.findByRole("region", { name: `Calls diagram of load at ${at} as Mermaid` });
      await waitFor(() => expect(source).toBeVisible());
    }
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a failed read failed, on the button and under it", async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn() } });
    codeDiagram.mockRejectedValue(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "no symbol load in this index" }),
    );
    await openLoad([unit({ unit_id: "u-1" }), unit({ unit_id: "u-2" })]);
    await act(async () => {
      fireEvent.click(copyButtons()[0]);
    });
    expect(
      await screen.findByText(/^Couldn't draw the calls diagram: .*no symbol load in this index/),
    ).toBeInTheDocument();
    expect(copyButtons()[0].textContent).toContain("Copy failed — select the text");
    expect(screen.queryByText("Calls diagram source")).toBeNull();
  });

  it("asks by its place for a definition with no id", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    codeDiagram.mockResolvedValue(diagram("flowchart LR"));
    await openLoad([unit({ unit_id: "" }), unit({ unit_id: "u-2" })]);
    await act(async () => {
      fireEvent.click(copyButtons()[0]);
    });
    expect(codeDiagram).toHaveBeenCalledWith(ID, { kind: "calls", name: "src/app.py:3" });
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("```mermaid\nflowchart LR\n```\n"));
  });

  it("opens the source when the clipboard refuses, so it can be selected", async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) } });
    codeDiagram.mockResolvedValue(diagram("flowchart LR"));
    await openLoad([unit({ unit_id: "u-1" }), unit({ unit_id: "u-2" })]);
    await act(async () => {
      fireEvent.click(copyButtons()[0]);
    });
    const fold = (await screen.findByText("Calls diagram source")).closest("details") as HTMLDetailsElement;
    await waitFor(() => expect(fold.open).toBe(true));
  });

  it("keeps the source folded when a copy after a failed read works", async () => {
    const written = deferred<undefined>();
    const writeText = vi.fn().mockReturnValue(written.promise);
    Object.assign(navigator, { clipboard: { writeText } });
    codeDiagram
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE", message: "busy" }))
      .mockResolvedValueOnce(diagram("flowchart LR\n  a --> load"));
    await openLoad([unit({ unit_id: "u-1" }), unit({ unit_id: "u-2" })]);
    await act(async () => {
      fireEvent.click(copyButtons()[0]);
    });
    expect(copyButtons()[0].textContent).toContain("Copy failed — select the text");
    await act(async () => {
      fireEvent.click(copyButtons()[0]);
    });
    // The read has landed and the clipboard has not answered yet.
    expect(writeText).toHaveBeenCalledWith("```mermaid\nflowchart LR\n  a --> load\n```\n");
    const fold = screen.getByText("Calls diagram source").closest("details") as HTMLDetailsElement;
    expect(fold.open).toBe(false);
    await act(async () => written.resolve(undefined));
    expect(copyButtons()[0].textContent).toContain("Copied");
    expect(fold.open).toBe(false);
  });

  it("shows nothing once the server turns out to draw no diagrams, and hands the focus to the heading", async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn() } });
    codeDiagram.mockRejectedValue(new ApiError({ status: 404 }));
    await openLoad([unit({ unit_id: "u-1" }), unit({ unit_id: "u-2" })], (tab) => (
      <main id="main">
        <h1>acme/app</h1>
        {tab}
      </main>
    ));
    act(() => copyButtons()[0].focus());
    await act(async () => {
      fireEvent.click(copyButtons()[0]);
    });
    await waitFor(() => expect(copyButtons()).toHaveLength(1));
    expect(screen.queryByText(/Couldn't draw the calls diagram/)).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("heading", { level: 1, name: "acme/app" }));
  });
});
