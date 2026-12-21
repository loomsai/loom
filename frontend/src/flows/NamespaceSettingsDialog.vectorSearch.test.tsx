/** The settings dialog shows a namespace's document vector search method with what each
 *  method found and took in the benchmark and what an index of this namespace costs, all
 *  from the status the server answers. A pick sends nothing: the index is built or
 *  removed from its own button. A method that may not be set is a disabled entry with
 *  the server's sentence under the control, and the state of an index is said in words.
 *  Under the state of a ready index, one line says what it is built of, when it was built
 *  and last verified, its parts and its dead rows, each from a field the status answers. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import type { MyNamespaceEntry, NamespaceInfo, VectorSearchStatus } from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const WAIT = { timeout: 5000 };
const CONTROL = "Vector search method";
const BRUTE_FORCE = "Brute force (full scan)";
const HNSW = "HNSW index";

const info: NamespaceInfo = {
  namespace: "docs",
  owner_email: "owner@example.com",
  description: "the handbook",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  requires_approval: false,
  created_at: "",
  updated_at: "",
};

/** A namespace on brute force that may take an index, on a deployment whose vector width
 *  the benchmark has a row for. */
const OFF: VectorSearchStatus = {
  method: "brute_force",
  state: "off",
  serving: false,
  detail: "",
  chunks_live: 1_200_000,
  chunks_indexed: 0,
  checked_recall: null,
  index_bytes: 0,
  memory_bytes: 0,
  estimate: { storage_bytes: 8_053_063_680, memory_bytes: 790_835_200, build_seconds: 1_740 },
  reference: {
    chunks: 1_000_000,
    recall_hnsw: 0.962,
    recall_brute_force: 1,
    p95_hnsw_ms: 41.26,
    p95_brute_force_ms: 388.9,
  },
  eligible: true,
  refusal: "",
};
const BUILDING: VectorSearchStatus = { ...OFF, method: "hnsw", state: "building", chunks_indexed: 300_000 };
const READY: VectorSearchStatus = {
  ...OFF,
  method: "hnsw",
  state: "ready",
  serving: true,
  chunks_indexed: 1_200_000,
  checked_recall: 0.97,
  index_bytes: 8_160_437_862,
  memory_bytes: 805_306_368,
};

// The server's times carry their zone; these are minutes before the call.
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

/** `READY` with what the status answers about the build. Each case calls it: a list time
 *  floors to the minute, so times fixed when the file loads would read a minute older
 *  once the cases before have run for one. */
function built(): VectorSearchStatus {
  return {
    ...READY,
    reason: "",
    embedding_model: "text-embedding-3-small",
    embedding_dim: 1536,
    parts: 12,
    dead_share: 0.025,
    built_at: ago(3 * 24 * 60),
    verified_at: ago(2),
  };
}
// The line under the state of the index `built()` answers.
const BUILT_LINE =
  "text-embedding-3-small, 1,536 dimensions · built 3d ago · last verified 2m ago · 12 parts · 2.5% of rows are dead";

// The dialog runs on the real clients over a fake `fetch`, so a test reads the body the
// server would receive. `status` is what the status op answers: null answers as a server
// without the op, and a set answers what the server would hold after it.
let status: VectorSearchStatus | null;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });
  if (path === "/v1/namespace.get") return answer({ found: true, ...info });
  // The dialog's extraction rules, refused: that panel shows nothing.
  if (path === "/v1/extraction_policy.get")
    return answer({ detail: { code: "AUTH_INSUFFICIENT", message: "refused" } }, 403);
  if (path === "/v1/knowledge.vector_search_status")
    return status ? answer(status) : answer({ detail: { code: "NOT_FOUND", message: "unknown operation" } }, 404);
  // The dialog's SQL read access line, from a server without the operation: no line.
  if (path === "/v1/insights.sql_access")
    return answer({ detail: { code: "NOT_FOUND", message: "unknown operation" } }, 404);
  if (path !== "/v1/knowledge.vector_search_set") throw new Error(`unexpected call: ${path}`);
  const { method } = JSON.parse(init.body) as { method: VectorSearchStatus["method"] };
  status = method === "hnsw" ? { ...BUILDING, chunks_indexed: 0 } : OFF;
  return answer({ ...status, changed: true });
});

// What each call of `op` sent, without the name the dashboard signs every call with.
const sent = (op: string) =>
  fetchMock.mock.calls
    .filter(([path]) => path === `/v1/${op}`)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });

// A read or a set is several promise turns: a task later, every one of them has run.
const settle = () =>
  act(async () => {
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
    else await new Promise((resolve) => setTimeout(resolve, 0));
  });

async function open(answers: VectorSearchStatus | null, role: MyNamespaceEntry["role"] = "admin") {
  status = answers;
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [
      {
        namespace: info.namespace,
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });
  render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace={info.namespace} />);
  await settle();
  // An admin's settings open on General: the method is on its own tab. A viewer's pane
  // stacks it under General.
  if (role === "admin") {
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Vector search" }));
    await settle();
  }
}

// Click UI's Select opens its options in a popover dialog, the last one open.
async function options(): Promise<HTMLElement> {
  await userEvent.click(screen.getByLabelText(CONTROL));
  return (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
}
async function pick(option: string) {
  await userEvent.click(await within(await options()).findByText(option, undefined, WAIT));
  await settle();
}

const block = () => screen.getByRole("group", { name: "Document vector search" });
const state = () => within(block()).getByRole("status");
const button = (name: string) => within(block()).queryByRole("button", { name });
const index = () => within(block()).queryByTestId("vector-search-index");

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("NamespaceSettingsDialog document vector search", () => {
  // Fails when a figure is written in the dashboard, when either method lacks its recall or
  // the index its time, storage and memory, or when the read of the trade sets anything.
  it("shows both methods with their measured recall and time before anything is sent", async () => {
    await open(OFF);
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(BRUTE_FORCE);
    expect(screen.getByLabelText(CONTROL)).toBeEnabled();
    // The trade is the control's description, so it is read with the control.
    expect(screen.getByLabelText(CONTROL)).toHaveAccessibleDescription(
      expect.stringMatching(/^Brute force \(full scan\), the default\..* it found 962 of every 1,000 .*brute force\.$/),
    );
    expect(within(block()).getByTestId("vector-search-brute-force")).toHaveTextContent(
      "Brute force (full scan), the default. Compares your query with every chunk in this namespace. " +
        "In the benchmark it found 1,000 of every 1,000 true top-ten results.",
    );
    expect(within(block()).getByTestId("vector-search-hnsw")).toHaveTextContent(
      "HNSW index. Takes candidates from a graph index and ranks them exactly. " +
        "In the benchmark at 1,000,000 chunks it found 962 of every 1,000 true top-ten results, " +
        "and a search took 41.3 ms against 388.9 ms for brute force (p95, default search, synthetic vectors). " +
        "For this namespace: about 7.5 GiB more storage, 754.2 MiB of ClickHouse memory and about 29 minutes to build. " +
        "Searches with a tag, date, class, format or source filter keep using brute force.",
    );
    expect(sent("knowledge.vector_search_status")).toEqual([{ org: "dev", namespace: "docs" }]);
    expect(sent("knowledge.vector_search_set")).toEqual([]);
    // Off: nothing beyond the control.
    expect(state()).toBeEmptyDOMElement();
    expect(button("Build index")).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when the pick itself sets the method, or the button sends anything but one set
  // to `hnsw` for this namespace.
  it("builds only after the button", async () => {
    await open(OFF);
    await pick(HNSW);
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(HNSW);
    expect(sent("knowledge.vector_search_set")).toEqual([]);
    await userEvent.click(button("Build index") as HTMLElement);
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: false },
    ]);
    // The dialog shows what the server answers after the set.
    expect(state()).toHaveTextContent(
      "Building: 0 of 1,200,000 chunks. Searches use brute force until the index is ready.",
    );
    expect(button("Build index")).toBeNull();
    // The settings save was not used: it registers the namespace.
    expect(sent("namespace.register")).toEqual([]);
  });

  // Fails when the index is removed by the pick, or without saying what a removal does.
  it("removes the index only after the button", async () => {
    await open(READY);
    await pick(BRUTE_FORCE);
    expect(sent("knowledge.vector_search_set")).toEqual([]);
    expect(block()).toHaveTextContent("The index is removed. Searches use brute force within about 30 seconds.");
    await userEvent.click(button("Remove index") as HTMLElement);
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "brute_force", dry_run: false },
    ]);
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(BRUTE_FORCE);
    expect(state()).toBeEmptyDOMElement();
    expect(button("Remove index")).toBeNull();
  });

  // Fails when a refused method can be picked, or its reason is not in the page's text.
  it("a refusal disables the entry and shows its sentence", async () => {
    const refusal = "This namespace has 1,200 chunks. The index is offered from 200,000.";
    await open({ ...OFF, chunks_live: 1_200, eligible: false, refusal });
    expect(block()).toHaveTextContent(refusal);
    // The reason is the control's description, ahead of the methods' trade.
    expect(screen.getByLabelText(CONTROL)).toHaveAccessibleDescription(
      expect.stringMatching(/^This namespace has 1,200 chunks\. The index is offered from 200,000\. Brute force/),
    );
    // The entry is listed and takes no pick.
    await userEvent.click(await within(await options()).findByText(HNSW, undefined, WAIT));
    await userEvent.keyboard("{Escape}");
    await settle();
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(BRUTE_FORCE);
    expect(button("Build index")).toBeNull();
    expect(sent("knowledge.vector_search_set")).toEqual([]);
  });

  // Fails when a missing benchmark row locks the method, prints a figure, or hides what
  // the index costs this namespace.
  it("a width without a benchmark row keeps the entry enabled and says so", async () => {
    await open({ ...OFF, reference: null });
    expect(within(block()).getByTestId("vector-search-brute-force")).toHaveTextContent(
      /^Brute force \(full scan\), the default\. Compares your query with every chunk in this namespace\.$/,
    );
    expect(within(block()).getByTestId("vector-search-hnsw")).toHaveTextContent(
      "HNSW index. Takes candidates from a graph index and ranks them exactly. " +
        "The benchmark has no row at this vector width. " +
        "The build checks recall on this namespace's own vectors before it serves a search. " +
        "For this namespace: about 7.5 GiB more storage, 754.2 MiB of ClickHouse memory and about 29 minutes to build.",
    );
    await pick(HNSW);
    expect(button("Build index")).toBeEnabled();
  });

  // Fails when a build in progress reads as an index in use, or is read once and never again.
  it("building shows progress and says searches use brute force", async () => {
    vi.useFakeTimers();
    await open(BUILDING);
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(HNSW);
    expect(state()).toHaveTextContent(
      "Building: 300,000 of 1,200,000 chunks. Searches use brute force until the index is ready.",
    );
    // Read again every ten seconds while it builds, and not once it is ready.
    status = READY;
    await act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
    expect(state()).toHaveTextContent(
      "Ready. Checked on 30 of this namespace's own chunks: 291 of 300 true results found. " +
        "The index takes 7.6 GiB on disk and 768.0 MiB of ClickHouse memory.",
    );
    await act(async () => void (await vi.advanceTimersByTimeAsync(30_000)));
    expect(sent("knowledge.vector_search_status")).toHaveLength(2);
  });

  // Fails when a failed build, or a ready index no search reads, shows as ready, or
  // without the server's reason.
  it("a failed build shows the server's sentence", async () => {
    const detail =
      "The index failed the recall check on this namespace's own chunks. Set the method to hnsw again to build it again.";
    await open({ ...READY, state: "failed", serving: false, detail });
    expect(state()).toHaveTextContent(`${detail} Searches use brute force.`);
    expect(state()).not.toHaveTextContent("Ready.");
    // The method is `hnsw` already, so the build starts again from its button.
    await userEvent.click(button("Build index") as HTMLElement);
    await settle();
    expect(sent("knowledge.vector_search_set")).toEqual([
      { org: "dev", namespace: "docs", method: "hnsw", dry_run: false },
    ]);
  });

  it("a ready index no search reads shows the server's sentence once", async () => {
    const detail =
      "The index has not been verified in the last ten minutes. Searches use brute force until the index worker verifies it.";
    await open({ ...READY, serving: false, detail });
    expect(state().textContent).toBe(detail);
    expect(button("Build index")).toBeNull();
  });

  // Fails when a build waiting for a slot, or held for the memory budget, reads as copying
  // chunks, or without the server's sentence naming the setting.
  it("a queued or a held build shows the server's sentence and no progress", async () => {
    const queued =
      "The build waits for a free slot under vector_index_builds_in_flight. It starts on its own, oldest first.";
    await open({
      ...BUILDING,
      chunks_indexed: 0,
      reason: "queued",
      budget_limit: "vector_index_builds_in_flight",
      detail: queued,
    });
    expect(state().textContent).toBe(`${queued} Searches use brute force.`);
    cleanup();
    const held =
      "The build is held: its loaded bytes would pass vector_index_memory_org_share_max. Searches use brute force until memory is freed or the limit is raised.";
    await open({ ...BUILDING, reason: "held", budget_limit: "vector_index_memory_org_share_max", detail: held });
    expect(state().textContent).toBe(held);
    expect(state()).not.toHaveTextContent("Building:");
  });

  // Fails when a ready index's memory does not say how the server counted it, or a server
  // that does not say is given a word it did not answer.
  it("a ready index says whether its memory was observed or modelled", async () => {
    await open({ ...READY, memory_counted_by: "observed" });
    expect(state()).toHaveTextContent("768.0 MiB of ClickHouse memory loaded (observed).");
    cleanup();
    await open({ ...READY, memory_counted_by: "block_capacity" });
    expect(state()).toHaveTextContent("768.0 MiB of ClickHouse memory loaded (block model).");
  });

  // Fails when a ready index shows less than the status answers about it, when a figure or
  // a time is not the answer's, or when the line joins the announced state sentence.
  it("a ready index shows its model, when it was built and verified, its parts and its dead rows", async () => {
    const answer = built();
    await open(answer);
    expect(index()?.textContent).toBe(BUILT_LINE);
    expect([...(index() as HTMLElement).querySelectorAll("time")].map((t) => t.getAttribute("datetime"))).toEqual([
      answer.built_at,
      answer.verified_at,
    ]);
    expect(state().textContent).toBe(
      "Ready. Checked on 30 of this namespace's own chunks: 291 of 300 true results found. " +
        "The index takes 7.6 GiB on disk and 768.0 MiB of ClickHouse memory.",
    );
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when an absent field is drawn as a guess or as "never", when a zero the server
  // answered is dropped, or when the model is named without its width.
  it("a part whose field is absent is left out", async () => {
    await open({ ...READY, parts: 1, dead_share: 0 });
    expect(index()?.textContent).toBe("1 part · 0.0% of rows are dead");
    cleanup();
    await open({ ...built(), built_at: null, verified_at: null });
    expect(index()?.textContent).toBe("text-embedding-3-small, 1,536 dimensions · 12 parts · 2.5% of rows are dead");
    cleanup();
    await open({ ...built(), embedding_dim: undefined });
    expect(index()?.textContent).toBe("built 3d ago · last verified 2m ago · 12 parts · 2.5% of rows are dead");
  });

  // Fails when an answer with none of the fields leaves an empty paragraph under the state.
  it("an answer without the fields shows no line", async () => {
    await open(built());
    expect(index()?.textContent).toBe(BUILT_LINE);
    cleanup();
    await open(READY);
    expect(state()).toHaveTextContent("Ready.");
    expect(index()).toBeNull();
  });

  // Fails when a build in progress, a failed build or a removed index reads as built.
  it("an index that is not ready shows no line", async () => {
    await open(built());
    expect(index()?.textContent).toBe(BUILT_LINE);
    for (const answer of [
      { ...built(), state: "building" },
      { ...built(), state: "failed", serving: false, detail: "The build failed." },
      { ...built(), state: "off", serving: false },
    ]) {
      cleanup();
      await open(answer);
      expect(screen.getByLabelText(CONTROL)).toHaveTextContent(HNSW);
      expect(index()).toBeNull();
    }
  });

  // Fails when a ready index no search reads loses the line that explains the sentence
  // above it, or when the line replaces or joins that sentence.
  it("a ready index no search reads keeps the line under the server's sentence", async () => {
    const detail =
      "The index has not been verified in the last ten minutes. Searches use brute force until the index worker verifies it.";
    await open({ ...built(), serving: false, detail });
    expect(state().textContent).toBe(detail);
    expect(index()?.textContent).toBe(BUILT_LINE);
    expect(state().nextElementSibling).toBe(index());
  });

  // Fails when a viewer is offered a set the server refuses, or is shown no state.
  it("a viewer sees the state and no button", async () => {
    await open({ ...READY, state: "failed", serving: false, detail: "The build failed." }, "viewer");
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(HNSW);
    expect(screen.getByLabelText(CONTROL)).toBeDisabled();
    expect(screen.getByLabelText(CONTROL)).toHaveAccessibleDescription(/Needs admin on docs/);
    expect(state()).toHaveTextContent("The build failed. Searches use brute force.");
    expect(within(block()).queryAllByRole("button", { name: /index/ })).toEqual([]);
    expect(sent("knowledge.vector_search_set")).toEqual([]);
  });

  // Fails when a namespace whose method is `hnsw`, on a deployment with the index turned
  // off, shows the method and no word that searches use brute force.
  it("an index turned off for the deployment says searches use brute force", async () => {
    const DISABLED = "Vector indexes are turned off for this deployment: vector_index_memory_budget_bytes is 0.";
    await open(
      { ...READY, state: "off", serving: false, eligible: false, refusal: DISABLED, detail: DISABLED },
      "viewer",
    );
    expect(screen.getByLabelText(CONTROL)).toHaveTextContent(HNSW);
    expect(state()).toHaveTextContent(`${DISABLED} Searches use brute force.`);
  });

  // Fails when a server one release behind turns the dialog's block into an error.
  it("a server without the op shows no block", async () => {
    await open(null);
    expect(sent("knowledge.vector_search_status")).toHaveLength(1);
    expect(screen.queryByRole("group", { name: "Document vector search" })).toBeNull();
    expect(screen.queryByLabelText(CONTROL)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    // The tab says there is nothing to set, and the rest of the dialog is there.
    expect(screen.getByRole("tabpanel", { name: "Vector search" })).toHaveTextContent("Nothing to set here yet.");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "General" }));
    expect(screen.getByLabelText("Description")).toBeInTheDocument();
  });

  // Fails when a namespace that holds no documents is offered an index of nothing.
  it("a namespace with no documents shows no block", async () => {
    await open({
      ...OFF,
      chunks_live: 0,
      eligible: false,
      refusal: "This namespace has 0 chunks. The index is offered from 200,000.",
    });
    // The status was read: the absence follows from what it answered.
    expect(sent("knowledge.vector_search_status")).toHaveLength(1);
    expect(screen.queryByRole("group", { name: "Document vector search" })).toBeNull();
  });

  it("passes the accessibility checks with a choice waiting for its button", async () => {
    await open(OFF);
    await pick(HNSW);
    expect(button("Build index")).toBeEnabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
