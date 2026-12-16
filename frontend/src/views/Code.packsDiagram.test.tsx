import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeContextPackRow, CodeDiagram } from "../api";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { PacksTab } from "./Code";

// An expanded PR pack draws the PR's change diagram beside the pack, and a PR number with no
// pack (an open PR) offers to draw one.

const listCodeContextPacks = vi.fn();
const codeContextPack = vi.fn();
const codeDiagram = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listCodeContextPacks: (...a: unknown[]) => listCodeContextPacks(...a),
    codeContextPack: (...a: unknown[]) => codeContextPack(...a),
    codeDiagram: (...a: unknown[]) => codeDiagram(...a),
  };
});

const ID = { org: "dev", namespace: "code-acme" };

const pack = (pr: number): CodeContextPackRow => ({
  pr_number: pr,
  merge_commit_sha: "abcdef1234",
  pack_tokens: 1200,
  created_at: "2026-09-20 07:00:00",
  title: `PR ${pr}`,
  author: "dev",
  merged_at: "2026-09-20 07:00:00",
});

const diagram = (mermaid: string): CodeDiagram => ({
  summary: "Drew the change.",
  as_of: "abcdef1234567890",
  tier: "scip",
  epistemic: "exact",
  causes: [],
  mermaid,
  nodes: 2,
  edges: 1,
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

const openRow = (pr: number) => fireEvent.click(screen.getByText(`PR ${pr}`).closest("button") as HTMLElement);

/** With no pack listed, types PR #123 in the filter, focuses the Draw button and presses it. */
async function pressDraw() {
  fireEvent.change(screen.getByLabelText("Filter by PR number"), { target: { value: "123" } });
  const draw = await screen.findByRole("button", { name: "Draw the change diagram of PR #123" });
  act(() => draw.focus());
  fireEvent.click(draw);
}

beforeEach(() => {
  listCodeContextPacks.mockReset();
  codeContextPack.mockReset();
  codeDiagram.mockReset();
  localStorage.clear();
});
afterEach(cleanup);

describe("PR packs change diagram", () => {
  it("reads the pack and the diagram together, and shows the change diagram", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(7)], total: 1 });
    const packRead = deferred<unknown>();
    const diagramRead = deferred<CodeDiagram>();
    codeContextPack.mockReturnValue(packRead.promise);
    codeDiagram.mockReturnValue(diagramRead.promise);
    const { container } = render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 7");
    openRow(7);
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    expect(codeContextPack).toHaveBeenCalledTimes(1);
    expect(codeDiagram.mock.calls[0].slice(0, 2)).toEqual([ID, { kind: "change", pr_number: 7 }]);
    await act(async () => {
      packRead.resolve({ context: "the pack", tokens_used: 30, source: "pack" });
      diagramRead.resolve(diagram("flowchart LR\n  n1 --> n2"));
    });
    expect(await screen.findByRole("heading", { name: "Change diagram" })).toBeInTheDocument();
    expect(screen.getByText("the pack")).toBeInTheDocument();
    expect(screen.getByLabelText("Change diagram as Mermaid")).toHaveTextContent("n1 --> n2");
    // The mount's own read moves no focus.
    expect(document.activeElement).toBe(document.body);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a failed drawing failed, and Try again reads it again", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(7)], total: 1 });
    codeContextPack.mockResolvedValue({ context: "the pack", tokens_used: 30, source: "pack" });
    codeDiagram.mockRejectedValueOnce(
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: "the diff is too large" }),
    );
    codeDiagram.mockResolvedValueOnce(diagram("flowchart LR"));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 7");
    openRow(7);
    expect(await screen.findByText(/^Couldn't draw the change diagram: .*the diff is too large/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Change diagram" })).toBeInTheDocument();
    expect(codeDiagram).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/Couldn't draw the change diagram/)).toBeNull();
  });

  it("shows nothing when the server draws no diagrams yet", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(7)], total: 1 });
    codeContextPack.mockResolvedValue({ context: "the pack", tokens_used: 30, source: "pack" });
    codeDiagram.mockRejectedValue(new ApiError({ status: 404 }));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 7");
    openRow(7);
    expect(await screen.findByText("the pack")).toBeInTheDocument();
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    await act(async () => {});
    expect(screen.queryByText(/change diagram/i)).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("offers the diagram of a PR with no pack, reads it only on a click, and says the server's words", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [], total: 0 });
    codeDiagram.mockRejectedValueOnce(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "no open or merged PR #123 in this index" }),
    );
    codeDiagram.mockResolvedValueOnce(diagram("flowchart LR\n  open --> pr"));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("Packs appear as merges are ingested.");
    fireEvent.change(screen.getByLabelText("Filter by PR number"), { target: { value: "123" } });
    const draw = await screen.findByRole("button", { name: "Draw the change diagram of PR #123" });
    expect(codeDiagram).not.toHaveBeenCalled();
    fireEvent.click(draw);
    // A PR the index does not hold is the server's refusal, not a server without diagrams.
    expect(await screen.findByText(/no open or merged PR #123 in this index/)).toBeInTheDocument();
    expect(codeDiagram.mock.calls[0].slice(0, 2)).toEqual([ID, { kind: "change", pr_number: 123 }]);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByLabelText("Change diagram as Mermaid")).toHaveTextContent("open --> pr");
  });

  // The listing reads 0 as no filter, and code.diagram reads it as no PR.
  it("offers no diagram of PR #0", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [], total: 0 });
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("Packs appear as merges are ingested.");
    fireEvent.change(screen.getByLabelText("Filter by PR number"), { target: { value: "0" } });
    expect(await screen.findByText(/^No precomputed pack for PR #0\./)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Draw the change diagram/ })).toBeNull();
  });

  it("hands the focus to the source a click drew", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [], total: 0 });
    const read = deferred<CodeDiagram>();
    codeDiagram.mockReturnValue(read.promise);
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("Packs appear as merges are ingested.");
    await pressDraw();
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    await act(async () => read.resolve(diagram("flowchart LR\n  open --> pr")));
    expect(document.activeElement).toBe(screen.getByRole("region", { name: "Change diagram as Mermaid" }));
  });

  it("hands the focus to Try again when a click's read fails, then to the source it draws", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [], total: 0 });
    const failed = deferred<CodeDiagram>();
    codeDiagram.mockReturnValueOnce(failed.promise).mockResolvedValueOnce(diagram("flowchart LR"));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("Packs appear as merges are ingested.");
    await pressDraw();
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    await act(async () => failed.reject(new ApiError({ status: 503, code: "UNAVAILABLE", message: "busy" })));
    const retry = screen.getByRole("button", { name: "Try again" });
    expect(document.activeElement).toBe(retry);
    fireEvent.click(retry);
    const source = await screen.findByRole("region", { name: "Change diagram as Mermaid" });
    expect(document.activeElement).toBe(source);
  });

  it("hands the focus to the page's heading when a click finds a server without diagrams", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [], total: 0 });
    codeDiagram.mockRejectedValue(new ApiError({ status: 404 }));
    render(
      <main id="main">
        <h1>acme/app</h1>
        <PacksTab id={ID} repo="acme/app" />
      </main>,
    );
    await screen.findByText("Packs appear as merges are ingested.");
    await pressDraw();
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Draw the change diagram/ })).toBeNull());
    expect(document.activeElement).toBe(screen.getByRole("heading", { level: 1, name: "acme/app" }));
  });

  it("leaves the arrows to the source of an expanded pack, not the rows around it", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(3), pack(2)], total: 2 });
    codeContextPack.mockResolvedValue({ context: "the pack", tokens_used: 30, source: "pack" });
    codeDiagram.mockResolvedValue(diagram("flowchart LR\n  pr --> three"));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 3");
    openRow(3);
    const source = await screen.findByRole("region", { name: "Change diagram as Mermaid" });
    act(() => source.focus());
    for (const key of ["ArrowDown", "End"]) {
      // Not prevented, so the browser scrolls the source.
      expect(fireEvent.keyDown(source, { key })).toBe(true);
      expect(document.activeElement).toBe(source);
    }
    expect(screen.getByText("PR 2").closest("button")).not.toHaveFocus();
  });

  it("drops a late diagram of a row that was closed while another opened", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(3), pack(2)], total: 2 });
    codeContextPack.mockResolvedValue({ context: "the pack", tokens_used: 30, source: "pack" });
    const first = deferred<CodeDiagram>();
    const second = deferred<CodeDiagram>();
    codeDiagram.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 3");
    openRow(3);
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    openRow(3);
    openRow(2);
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(2));
    expect(codeDiagram.mock.calls[1][1]).toEqual({ kind: "change", pr_number: 2 });
    await act(async () => first.resolve(diagram("flowchart LR\n  late --> three")));
    expect(screen.queryByText(/late --> three/)).toBeNull();
    await act(async () => second.resolve(diagram("flowchart LR\n  pr --> two")));
    expect(await screen.findByLabelText("Change diagram as Mermaid")).toHaveTextContent("pr --> two");
    expect(screen.queryByText(/late --> three/)).toBeNull();
  });
});
