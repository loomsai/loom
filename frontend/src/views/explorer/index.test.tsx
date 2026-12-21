import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, PathResponse, RelatedEntity, TraversalNode, TraverseResponse } from "../../api";
import { useStore } from "../../lib/state";
import { GRAPH_DATE_COPY } from "./notices";
import { Explorer } from "./index";

// The line under the date control is the coverage sentence of the answer on screen. An
// answer names its own date, so the sentence of one date must never stand under another.

const traverseFacts = vi.hoisted(() => vi.fn());
const pathFacts = vi.hoisted(() => vi.fn());
const transitiveRelations = vi.hoisted(() => vi.fn(async () => ["depends_on"]));
const relatedFacts = vi.hoisted(() =>
  vi.fn(
    async (..._args: unknown[]): Promise<{ entity: string; related: RelatedEntity[] }> => ({
      entity: "",
      related: [],
    }),
  ),
);
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getTaxonomy: vi.fn(async () => ({
    tags: [],
    entities: [],
    memory_types: [],
    memory_count: 0,
    communities: [],
    communities_computed_at: "",
  })),
  trackerBinding: vi.fn(async () => ({
    tracker_namespace: "",
    restricted: false,
    kind: "none",
    authorized: false,
    templates: [],
  })),
  relatedFacts: (...args: unknown[]) => relatedFacts(...args),
  transitiveRelations: () => transitiveRelations(),
  traverseFacts: (...args: unknown[]) => traverseFacts(...args),
  pathFacts: (...args: unknown[]) => pathFacts(...args),
}));

const DAY_A = "2020-01-01";
const DAY_B = "2021-06-30";
const SENTENCE_A = `World time ${DAY_A} in team: incomplete. Graph is today's.`;

function block(summary: string): Coverage {
  return { summary, complete: false } as Coverage;
}

function walk(coverage: Coverage | null): TraverseResponse {
  return { seed: "alpha", seed_community_id: null, nodes: [], coverage };
}

function path(coverage: Coverage | null): PathResponse {
  return {
    entity_a: "alpha",
    entity_b: "beta",
    found: false,
    path: [],
    edges: [],
    hops: 0,
    truncated: false,
    coverage,
  };
}

/** The answer for a date: `opts` is the last argument of both reads. */
function asOfOf(args: unknown[]): string | undefined {
  return (args[args.length - 1] as { as_of?: string }).as_of;
}

/** A read that stays in flight until the test settles it. */
function held<T>(): { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void } {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function chooseDay(day: string): void {
  fireEvent.change(screen.getByLabelText("Valid as of", { selector: "input" }), { target: { value: day } });
}

function notice(): HTMLElement {
  return screen.getByTestId("graph-date-coverage");
}

beforeEach(() => {
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ identity: null });
  window.history.replaceState(null, "", "/");
});

describe("Explorer date coverage", () => {
  // Fails if the sentence of the walk at one date stays under another date while the
  // walk at that date is in flight.
  it("drops the sentence of the walk shown while the walk at another date loads", async () => {
    const second = held<TraverseResponse>();
    traverseFacts.mockImplementation(async (...args: unknown[]) => {
      const asOf = asOfOf(args);
      if (!asOf) return walk(null);
      return asOf.startsWith(DAY_A) ? walk(block(SENTENCE_A)) : second.promise;
    });
    window.history.replaceState(null, "", "/graph?seed=alpha");
    render(<Explorer />);
    await waitFor(() => expect(traverseFacts).toHaveBeenCalledTimes(1));

    chooseDay(DAY_A);
    expect(await screen.findByText(SENTENCE_A)).toBeInTheDocument();

    chooseDay(DAY_B);
    await waitFor(() => expect(traverseFacts).toHaveBeenCalledTimes(3));
    expect(screen.queryByText(SENTENCE_A)).not.toBeInTheDocument();
    expect(notice()).toHaveTextContent(GRAPH_DATE_COPY);

    const sentenceB = `World time ${DAY_B} in team: incomplete. Graph is today's.`;
    await act(async () => second.resolve(walk(block(sentenceB))));
    expect(await screen.findByText(sentenceB)).toBeInTheDocument();
  });

  // Fails if a walk that failed leaves the sentence of the walk before it on screen.
  it("shows no sentence after the walk at another date fails", async () => {
    traverseFacts.mockImplementation(async (...args: unknown[]) => {
      const asOf = asOfOf(args);
      if (asOf?.startsWith(DAY_B)) throw new Error("unreachable");
      return walk(asOf ? block(SENTENCE_A) : null);
    });
    window.history.replaceState(null, "", "/graph?seed=alpha");
    render(<Explorer />);
    chooseDay(DAY_A);
    expect(await screen.findByText(SENTENCE_A)).toBeInTheDocument();

    chooseDay(DAY_B);
    await waitFor(() => expect(traverseFacts).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(screen.queryByText(SENTENCE_A)).not.toBeInTheDocument());
    expect(notice()).toHaveTextContent(GRAPH_DATE_COPY);
  });

  // Fails if leaving the walk for no seed keeps the sentence of the walk that was shown.
  it("shows no sentence once no walk is shown", async () => {
    traverseFacts.mockImplementation(async (...args: unknown[]) => walk(asOfOf(args) ? block(SENTENCE_A) : null));
    window.history.replaceState(null, "", "/graph?seed=alpha");
    render(<Explorer />);
    chooseDay(DAY_A);
    expect(await screen.findByText(SENTENCE_A)).toBeInTheDocument();

    act(() => {
      window.dispatchEvent(new PopStateEvent("popstate", { state: { graphSeed: "", graphSelected: null } }));
    });
    await waitFor(() => expect(screen.queryByText(SENTENCE_A)).not.toBeInTheDocument());
    expect(notice()).toHaveTextContent(GRAPH_DATE_COPY);
  });

  // Fails if the sentence of the path at one date stays under another date while the
  // path at that date is in flight.
  it("drops the sentence of the path shown while the path at another date loads", async () => {
    const second = held<PathResponse>();
    pathFacts.mockImplementation(async (...args: unknown[]) => {
      const asOf = asOfOf(args);
      if (!asOf) return path(null);
      return asOf.startsWith(DAY_A) ? path(block(SENTENCE_A)) : second.promise;
    });
    window.history.replaceState(null, "", "/graph?path=alpha->beta");
    render(<Explorer />);
    await waitFor(() => expect(pathFacts).toHaveBeenCalledTimes(1));

    chooseDay(DAY_A);
    expect(await screen.findByText(SENTENCE_A)).toBeInTheDocument();

    chooseDay(DAY_B);
    await waitFor(() => expect(pathFacts).toHaveBeenCalledTimes(3));
    expect(screen.queryByText(SENTENCE_A)).not.toBeInTheDocument();
    expect(notice()).toHaveTextContent(GRAPH_DATE_COPY);

    await act(async () => second.reject(new Error("unreachable")));
    await waitFor(() => expect(screen.queryByText(SENTENCE_A)).not.toBeInTheDocument());
  });
});

// Follow one relation: the closure replaces the walk's picture, the polite status says what
// it reached in the words of its direction, and Back to the walk brings the walk, its
// selection and the focus back. An error or an older server leaves the picture as it was.

function reached(entity: string, path: string[]): TraversalNode {
  return {
    entity,
    hop: path.length - 1,
    cumulative_weight: 1,
    via_co_occur: 1,
    via_relation: "",
    via_direction: "",
    community_id: null,
    path,
  };
}

const WALK: TraverseResponse = {
  seed: "checkout",
  seed_community_id: null,
  nodes: [reached("cart", ["checkout", "cart"]), reached("ledger", ["checkout", "ledger"])],
};

function closureOf(direction: "out" | "in", truncated = false): TraverseResponse {
  const edge = (a: string, b: string) => ({
    entity_a: a,
    entity_b: b,
    relation: "depend_on",
    direction,
    co_occur: 1,
    valid_from: null,
    valid_to: null,
  });
  const node = (entity: string, path: string[]) => ({
    ...reached(entity, path),
    via_relation: "depend_on",
    via_direction: direction,
    chain: path.slice(1).map((name, i) => edge(path[i], name)),
  });
  return {
    seed: "checkout",
    seed_community_id: null,
    truncated,
    nodes: [node("tax", ["checkout", "tax"]), node("pricing", ["checkout", "tax", "pricing"])],
  };
}

/** The walk from checkout, then the closure the test scripts for each Follow. */
function scripted(closure: (opts: { closure?: string }) => Promise<TraverseResponse>) {
  traverseFacts.mockImplementation(async (...args: unknown[]) => {
    const opts = args[args.length - 1] as { closure?: string };
    return opts.closure ? closure(opts) : WALK;
  });
}

/** The polite summary line above the picture, once it says `text`; the outline's
 *  description repeats it. */
async function saidPolitely(text: string) {
  const said = await screen.findAllByText(text);
  expect(said.some((el) => el.closest('[aria-live="polite"]'))).toBe(true);
  expect(screen.getByRole("tree", { name: "Walk outline" })).toHaveAccessibleDescription(text);
}

async function walkThenFollow(direction: "out" | "in" = "out") {
  window.history.replaceState(null, "", "/graph?seed=checkout");
  render(<Explorer />);
  const row = await screen.findByRole("treeitem", { name: /^ledger/ });
  fireEvent.click(row);
  if (direction === "in") {
    fireEvent.click(await screen.findByRole("button", { name: "Direction" }));
    await waitFor(() => expect(document.querySelector('[cui-select-item][data-value="in"]')).not.toBeNull());
    fireEvent.click(document.querySelector('[cui-select-item][data-value="in"]') as HTMLElement);
  }
  fireEvent.click(await screen.findByRole("button", { name: "Follow" }));
}

describe("Explorer Follow one relation", () => {
  it("draws the closure with its chain, says what it reached, and goes back to the walk", async () => {
    scripted(async () => closureOf("out"));
    await walkThenFollow();
    const said = "checkout reaches 2 entities by depends_on, from facts recorded in memories.";
    await saidPolitely(said);
    const [, opts] = [traverseFacts.mock.calls[1][1], traverseFacts.mock.calls[1][2]];
    expect(traverseFacts.mock.calls[1][1]).toBe("checkout");
    expect(opts).toMatchObject({ relations: ["depends_on"], closure: "out" });
    expect(opts).not.toHaveProperty("max_hops");
    const pricing = screen.getByRole("treeitem", { name: /^pricing/ });
    expect(pricing).toHaveTextContent("hop 2 · via: checkout -depends_on-> tax -depends_on-> pricing");
    expect(screen.queryByRole("treeitem", { name: /^ledger/ })).not.toBeInTheDocument();
    // Hovering a node in the picture names its chain too.
    const readout = document.querySelector<HTMLElement>(".graph-readout");
    const dots = [...document.querySelectorAll<SVGGElement>("g.graph-node:not([data-id='s'])")];
    const readouts = dots.map((g) => {
      fireEvent.mouseOver(g);
      return readout?.textContent;
    });
    expect(readouts).toContain("pricing · hop 2 · via: checkout -depends_on-> tax -depends_on-> pricing");

    fireEvent.click(screen.getByRole("button", { name: "Back to the walk" }));
    const ledger = await screen.findByRole("treeitem", { name: /^ledger/ });
    expect(ledger).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(document.activeElement).toBe(ledger));
    expect(screen.queryByText(said)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Back to the walk" })).not.toBeInTheDocument();
  });

  it("counts only what the closure reached after an expand, and names an expanded node's co-mention", async () => {
    scripted(async () => closureOf("out"));
    await walkThenFollow();
    const said = "checkout reaches 2 entities by depends_on, from facts recorded in memories.";
    await saidPolitely(said);
    relatedFacts.mockResolvedValueOnce({
      entity: "pricing",
      related: [{ entity: "logger", co_occur: 3, role: "both" }],
    });
    fireEvent.click(screen.getByRole("treeitem", { name: /^pricing/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Expand pricing in place" }));
    await screen.findByRole("treeitem", { name: /^logger/ });
    await saidPolitely(said);
    // No depends_on fact reached logger: its readout names the co-mention, not a chain.
    const readout = document.querySelector<HTMLElement>(".graph-readout");
    const readouts = [...document.querySelectorAll<SVGGElement>("g.graph-node:not([data-id='s'])")].map((g) => {
      fireEvent.mouseOver(g);
      return readout?.textContent;
    });
    expect(readouts).toContain("logger · hop 3 · co-mentioned 3×");
    expect(readouts).toContain("pricing · hop 2 · via: checkout -depends_on-> tax -depends_on-> pricing");
  });

  it("waits while the walk is read again, Back to the walk with it", async () => {
    scripted(async () => closureOf("out"));
    await walkThenFollow();
    await saidPolitely("checkout reaches 2 entities by depends_on, from facts recorded in memories.");
    const followed = () => traverseFacts.mock.calls.filter((c) => (c[c.length - 1] as { closure?: string }).closure);
    let land: (r: TraverseResponse) => void = () => {};
    traverseFacts.mockImplementationOnce(
      () =>
        new Promise<TraverseResponse>((resolve) => {
          land = resolve;
        }),
    );
    fireEvent.click(screen.getByRole("checkbox", { name: "Typed edges only" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Follow" })).toBeDisabled());
    expect(screen.getByRole("button", { name: "Back to the walk" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Follow" }));
    expect(followed()).toHaveLength(1);

    await act(async () => land(WALK));
    await screen.findByRole("treeitem", { name: /^ledger/ });
    expect(screen.getByRole("button", { name: "Follow" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Back to the walk" })).not.toBeInTheDocument();
  });

  it("draws every closure edge as the typed fact it is, with typed edges only unticked", async () => {
    scripted(async () => closureOf("out"));
    await walkThenFollow();
    await saidPolitely("checkout reaches 2 entities by depends_on, from facts recorded in memories.");
    const readout = document.querySelector<HTMLElement>(".graph-readout");
    const edges = [...document.querySelectorAll<SVGGElement>("g.graph-edge")].map((g) => {
      fireEvent.mouseOver(g);
      return readout?.textContent;
    });
    expect(edges).toContain("tax — pricing · depend on (outgoing)");
    expect(edges.join("\n")).not.toContain("co-mentioned");
  });

  it("words an in closure by what reaches the seed, and names the command past the node limit", async () => {
    scripted(async () => closureOf("in", true));
    await walkThenFollow("in");
    await saidPolitely("2 entities reach checkout by depends_on, from facts recorded in memories.");
    expect(screen.getByRole("treeitem", { name: /^pricing/ })).toHaveTextContent(
      "via: pricing -depends_on-> tax -depends_on-> checkout",
    );
    const status = within(screen.getByRole("region", { name: "Follow one relation" })).getByRole("status");
    expect(status).toHaveTextContent(
      "Stopped at 2 nodes. To read more, run loom ontology closure depends_on --from checkout --direction in " +
        "--max-nodes N --namespace team (up to 5000).",
    );
    // The Graph has no node-limit control: the command is the way to read more.
    expect(screen.queryByRole("spinbutton")).not.toBeInTheDocument();
  });

  it("keeps the walk when the server answered a plain walk or the read failed", async () => {
    let answer: () => Promise<TraverseResponse> = async () => ({ ...WALK, ignored_args: ["closure"] });
    scripted(() => answer());
    await walkThenFollow();
    const status = within(screen.getByRole("region", { name: "Follow one relation" })).getByRole("status");
    await waitFor(() => expect(status).toHaveTextContent("This server cannot follow one relation yet."));
    expect(screen.getByRole("treeitem", { name: /^ledger/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Back to the walk" })).not.toBeInTheDocument();

    answer = async () => {
      throw new Error("the server is unreachable");
    };
    fireEvent.click(screen.getByRole("button", { name: "Follow" }));
    await waitFor(() => expect(status).not.toHaveTextContent("This server cannot follow one relation yet."));
    await waitFor(() => expect(status).not.toBeEmptyDOMElement());
    expect(screen.getByRole("treeitem", { name: /^ledger/ })).toBeInTheDocument();
  });
});
