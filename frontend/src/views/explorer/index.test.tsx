import { act, cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, PathResponse, TraverseResponse } from "../../api";
import { useStore } from "../../lib/state";
import { GRAPH_DATE_COPY } from "./notices";
import { Explorer } from "./index";

// The line under the date control is the coverage sentence of the answer on screen. An
// answer names its own date, so the sentence of one date must never stand under another.

const traverseFacts = vi.hoisted(() => vi.fn());
const pathFacts = vi.hoisted(() => vi.fn());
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
  relatedFacts: vi.fn(async () => ({ entity: "", related: [] })),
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
