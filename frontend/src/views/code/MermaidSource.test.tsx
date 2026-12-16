import { act, cleanup, fireEvent, render, screen } from "../../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CodeDiagram } from "../../api";
import { axeViolations } from "../../test/axe";
import { MermaidSource, mermaidBlock } from "./MermaidSource";

afterEach(cleanup);

const MERMAID = 'flowchart LR\n  n1["load"] --> n2["parse"]\n';

const diagram = (over: Partial<CodeDiagram> = {}): CodeDiagram => ({
  summary: "Drew 12 of 15 nodes; max_nodes=200 draws the rest.",
  as_of: "abcdef1234567890",
  tier: "treesitter",
  epistemic: "lower_bound",
  causes: ["treesitter_only_files", "truncated"],
  mermaid: MERMAID,
  nodes: 12,
  edges: 18,
  truncated: true,
  omitted_nodes: 3,
  omitted_edges: 0,
  node_index: [],
  unplaced: ["src/app.py:3", "src/cli.py:40"],
  cached: false,
  trace_run_id: "",
  ...over,
});

async function tipOf(el: HTMLElement): Promise<string> {
  const target = el.closest<HTMLElement>('[role="note"]');
  if (!target) throw new Error("no tooltip target");
  act(() => target.focus());
  return (await screen.findByRole("tooltip")).textContent ?? "";
}

describe("MermaidSource", () => {
  it("says what it drew, with the server's summary in the tip, and passes axe", async () => {
    const { container } = render(<MermaidSource diagram={diagram()} label="Change diagram" />);
    const counts = screen.getByText("12 nodes, 18 edges · cut to fit");
    expect(await tipOf(counts)).toContain("Drew 12 of 15 nodes; max_nodes=200 draws the rest.");
    expect(screen.getByText("abcdef123456")).toHaveClass("font-mono");
    expect(screen.getByText("· parser")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("counts one node and one edge in the singular", () => {
    render(<MermaidSource diagram={diagram({ nodes: 1, edges: 1, truncated: false })} label="Calls diagram" />);
    expect(screen.getByText("1 node, 1 edge")).toBeInTheDocument();
  });

  it("words why it may be incomplete and keeps the codes in the tip", async () => {
    render(<MermaidSource diagram={diagram()} label="Change diagram" />);
    expect(await tipOf(screen.getByText("may be incomplete"))).toContain(
      "Why: some calls matched by name only; cut to fit. Codes: treesitter_only_files, truncated.",
    );
  });

  it("keeps a cause it has no words for as its code", async () => {
    render(<MermaidSource diagram={diagram({ causes: ["a_later_cause"] })} label="Change diagram" />);
    expect(await tipOf(screen.getByText("may be incomplete"))).toContain("Why: a_later_cause. Codes: a_later_cause.");
  });

  it("draws no badge for an exact diagram, and no tier without edges", () => {
    render(
      <MermaidSource
        diagram={diagram({ epistemic: "exact", causes: [], tier: "", edges: 0, unplaced: [] })}
        label="Change diagram"
      />,
    );
    expect(screen.queryByText("may be incomplete")).toBeNull();
    expect(screen.queryByText(/^·/)).toBeNull();
    expect(screen.queryByText(/Lines the index could not place/)).toBeNull();
  });

  it("shows the source as text in a focusable region, and folds the lines it could not place", () => {
    render(<MermaidSource diagram={diagram()} label="Calls diagram" />);
    const source = screen.getByRole("region", { name: "Calls diagram as Mermaid" });
    expect(source.tabIndex).toBe(0);
    expect(source.querySelector("pre")?.textContent).toBe(MERMAID);
    const fold = screen.getByText("Lines the index could not place (2)").closest("details") as HTMLDetailsElement;
    expect(fold.open).toBe(false);
    expect(fold).toHaveTextContent("src/app.py:3");
    expect(fold).toHaveTextContent("src/cli.py:40");
  });

  it("copies the source as a mermaid block", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<MermaidSource diagram={diagram()} label="Change diagram" />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy as Mermaid" }));
    });
    expect(writeText).toHaveBeenCalledWith('```mermaid\nflowchart LR\n  n1["load"] --> n2["parse"]\n```\n');
    expect(screen.getByText("Paste it in a pull request comment and GitHub draws the diagram.")).toBeInTheDocument();
  });
});

describe("mermaidBlock", () => {
  it("fences the text once, trailing newlines trimmed", () => {
    expect(mermaidBlock("flowchart LR\n\n\n")).toBe("```mermaid\nflowchart LR\n```\n");
    expect(mermaidBlock("flowchart LR")).toBe("```mermaid\nflowchart LR\n```\n");
  });
});
