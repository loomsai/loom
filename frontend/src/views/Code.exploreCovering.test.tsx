import { act, cleanup, fireEvent, render, screen } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeUnit } from "../api";
import type { KnowledgeCovering } from "../api/knowledgeCovering";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ExploreTab } from "./Code";

// Explore asks Docs covering of a result's file when its disclosure opens, and of an opened
// symbol in the symbol panel, as the person's own namespace for the card's repository; a
// file nothing covers offers to draft a document of its directory.

const api = vi.hoisted(() => ({
  codeSearch: vi.fn(),
  codeSymbol: vi.fn(),
  codeCallers: vi.fn(),
  codeCallees: vi.fn(),
  codeDiagram: vi.fn(),
}));
const docs = vi.hoisted(() => ({ knowledgeCovering: vi.fn() }));
const drafts = vi.hoisted(() => ({ codeDraftTargets: vi.fn() }));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
vi.mock("../api/knowledgeCovering", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeCovering")>()),
  ...docs,
}));
vi.mock("../api/codeDrafts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/codeDrafts")>()),
  ...drafts,
}));

const ID = { org: "dev", namespace: "code-acme" };

const unit: CodeUnit = {
  unit_id: "u-1",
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
};

const covering: KnowledgeCovering = {
  repo: "0123456789",
  code_namespace: "code-acme",
  rows: [
    {
      namespace: "team",
      source_uri: "notes/loading.md",
      title: "Loading",
      text_owner: { kind: "loom" },
      location: "[notes/loading.md] Loading › The loader",
      section: "The loader",
      section_path: ["The loader"],
      anchor: { declared: "load", channel: "automatic", kind: "symbol", path: "src/app.py", name: "load" },
      mark: null,
      in_hook: true,
      not_in_hook: "",
    },
  ],
  total: 1,
  checked: { state: "checked", reason: "", note: "" },
};

async function search() {
  api.codeSearch.mockResolvedValue({
    results: [unit],
    route: "hybrid",
    abstain: false,
    abstain_reason: "",
    retrieval_risk: "low",
    retrieval_confidence: 0.9,
    tokens_returned: 10,
  });
  const view = render(<ExploreTab id={ID} />);
  fireEvent.change(screen.getByLabelText("Search code"), { target: { value: "load" } });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
  });
  return view;
}

beforeEach(() => {
  useStore.setState({ identity: { org: "dev", namespace: "team", agent: "dashboard" } });
  api.codeCallers.mockResolvedValue({ edges: [], seed_symbols: [], truncated: false });
  api.codeCallees.mockResolvedValue({ edges: [], seed_symbols: [], truncated: false });
  docs.knowledgeCovering.mockResolvedValue(covering);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ identity: null });
});

describe("Explore's Docs covering", () => {
  it("reads a result's file only when its disclosure opens", async () => {
    const { container } = await search();
    const toggle = screen.getByRole("button", { name: "Docs covering this file" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(docs.knowledgeCovering).not.toHaveBeenCalled();
    await act(async () => {
      fireEvent.click(toggle);
    });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(docs.knowledgeCovering).toHaveBeenCalledWith(
      { org: "dev", namespace: "team" },
      { path: "src/app.py" },
      { repo: "code-acme" },
      expect.any(AbortSignal),
    );
    expect(screen.getByRole("link", { name: "[notes/loading.md] Loading › The loader" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("reads an opened symbol's sections in the symbol panel", async () => {
    api.codeSymbol.mockResolvedValue({ definitions: [unit], ambiguous: false });
    await search();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "load" }));
    });
    expect(screen.getByRole("heading", { name: "Docs covering load" })).toBeInTheDocument();
    expect(docs.knowledgeCovering).toHaveBeenCalledWith(
      { org: "dev", namespace: "team" },
      { symbol: "load" },
      { repo: "code-acme" },
      expect.any(AbortSignal),
    );
  });

  it("explore file shows the draft buttons when nothing covers it", async () => {
    docs.knowledgeCovering.mockResolvedValue({ ...covering, rows: [], total: 0 });
    drafts.codeDraftTargets.mockResolvedValue({
      repo: "acme/app",
      namespace: "code-acme",
      may_draft: true,
      degraded: [],
      targets: [
        {
          path: "src",
          kind: "directory",
          files: 4,
          source_uri: "code-doc:src",
          state: "none",
          draft_id: "",
          review_url: "",
          command: "loom docs from-code src --repo acme/app",
        },
      ],
    });
    const { container } = await search();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Docs covering this file" }));
    });
    expect(screen.getByText(/No document section covers this file/)).toBeInTheDocument();
    expect(drafts.codeDraftTargets).toHaveBeenCalledWith("dev", "code-acme", "src/app.py", expect.any(AbortSignal));
    expect(screen.getByRole("button", { name: "Draft a document for src (4 files)" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks as the repository's namespace when the person has none picked", async () => {
    useStore.setState({ identity: { org: "dev", namespace: "", agent: "dashboard" } });
    await search();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Docs covering this file" }));
    });
    expect(docs.knowledgeCovering.mock.calls[0][0]).toEqual({ org: "dev", namespace: "code-acme" });
  });
});
