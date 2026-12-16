import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getMemoryById: vi.fn(),
}));
import { getMemoryById, type MemoryById, type SkillDetail, type SkillEvidenceEntry } from "../../api";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { EvidencePanel } from "./EvidencePanel";

// The Evidence section of a skill's page: which entries it lists and in what words, which
// of them link to a memory or a run, what a link that finds no row says, and what it says
// of the entries the reader may not read.

const MEMORY_ID = "0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11";
const GONE_ID = "5d2f1c77-9a41-4e0b-8c1d-7e6a4b3f2d10";
const ELSEWHERE_ID = "9c8b7a65-4d3e-4f2a-b1c0-d9e8f7a6b5c4";

/** A revision's evidence as a reader of `ns` and `journal` is answered it: a run and a
 *  memory of `ns` that exist, a memory of `ns` that is gone, and a memory of `journal`. */
const ENTRIES: SkillEvidenceEntry[] = [
  { position: 1, kind: "run", namespace: "ns", id: "run-2f4d8f0c", available: true },
  { position: 2, kind: "memory", namespace: "ns", id: MEMORY_ID, available: true },
  { position: 4, kind: "memory", namespace: "ns", id: GONE_ID, available: false },
  { position: 5, kind: "memory", namespace: "journal", id: ELSEWHERE_ID, available: true },
];

const detail = (over: Partial<SkillDetail> = {}): SkillDetail => ({
  found: true,
  namespace: "ns",
  name: "deploy-notes",
  kind: "team",
  description: "How this team deploys.",
  notice: "",
  content: "",
  files: [],
  revision: 3,
  contributors: ["human:bob", "carol"],
  evidence: ENTRIES,
  evidence_count: ENTRIES.length,
  evidence_withheld: false,
  ...over,
});

const ROW: MemoryById = {
  found: true,
  memory_id: MEMORY_ID,
  namespace: "ns",
  agent: "deploy-bot",
  user_id: "u-7",
  session_id: "s-9",
  memory_key: "deploy/rollback-steps",
  value: "",
  version: 1,
  pinned: false,
  created_at: null,
};

const rows = () => within(screen.getByRole("list", { name: "Evidence entries" })).getAllByRole("listitem");

describe("The Evidence section", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["viewer"] },
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      deniedNamespace: null,
      myNamespaces: null,
      view: "skills",
      inspectedMemoryKey: null,
    });
    vi.mocked(getMemoryById).mockResolvedValue(ROW);
    window.history.replaceState(null, "", "/skills?skill=ns/deploy-notes");
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if an entry is drawn without its stored position, its kind, its namespace or its
  // id, if the rows are in another order than the server's, or if a row reads "Available"
  // on anything but the server's `available: true`.
  it("lists readable entries with their position and state", async () => {
    const unknown = { position: 6, kind: "trace", namespace: "ns", id: "t-1" } as unknown as SkillEvidenceEntry;
    const { container } = render(
      <EvidencePanel detail={detail({ evidence: [...ENTRIES, unknown], evidence_count: 5 })} />,
    );
    const section = screen.getByRole("region", { name: "Evidence" });
    expect(
      within(section).getByText(
        "The runs and memories this revision was built from. It is published only while each still exists.",
      ),
    ).toBeVisible();
    expect(rows().map((li) => li.textContent)).toEqual([
      "1.Runnsrun-2f4d8f0cAvailableOpen run",
      `2.Memoryns${MEMORY_ID}AvailableOpen memory`,
      `4.Memoryns${GONE_ID}Gone`,
      `5.Memoryjournal${ELSEWHERE_ID}Available`,
      // A kind this build has no word for shows by its name, and an entry the server did
      // not call available is not drawn as one.
      "6.Tracenst-1Gone",
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if an entry of another namespace than the header's, or a gone entry, has a link:
  // the drawer and the Runs page read the header's namespace, so the link would open
  // nothing or another row.
  it("links a memory and a run of the header's namespace and no other", async () => {
    const user = userEvent.setup();
    render(<EvidencePanel detail={detail()} />);
    const [run, memory, gone, elsewhere] = rows();
    expect(within(run).getByRole("button", { name: "Open run run-2f4d8f0c" })).toBeVisible();
    expect(within(memory).getByRole("button", { name: `Open memory ${MEMORY_ID}` })).toBeVisible();
    expect(within(gone).queryByRole("button")).toBeNull();
    expect(within(elsewhere).queryByRole("button")).toBeNull();
    expect(screen.getAllByRole("button")).toHaveLength(2);

    await user.click(within(run).getByRole("button", { name: "Open run run-2f4d8f0c" }));
    expect(useStore.getState().view).toBe("runs");
    expect(new URLSearchParams(window.location.search).get("run")).toBe("run-2f4d8f0c");
    cleanup();

    // The header shows another namespace: the same entries of `ns` have no link now.
    useStore.setState({ identity: { org: "dev", namespace: "journal", agent: "loom-ui" }, view: "skills" });
    render(<EvidencePanel detail={detail()} />);
    expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      `Open memory ${ELSEWHERE_ID}`,
    ]);
  });

  // Fails if the link opens the drawer by the id (the drawer reads by key), on another
  // identity than the row's, reads a high-sensitivity value to name the row, or hands the
  // read a signal of its own: the client bounds a request only when its caller gives none,
  // so a read that stalls would then never say why the drawer did not open.
  it("opens the memory drawer on the row the id names", async () => {
    const user = userEvent.setup();
    render(<EvidencePanel detail={detail()} />);
    await user.click(screen.getByRole("button", { name: `Open memory ${MEMORY_ID}` }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("deploy/rollback-steps"));
    expect(vi.mocked(getMemoryById)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getMemoryById).mock.calls[0]).toEqual(["dev", MEMORY_ID, { omit_high_value: true }]);
    expect(useStore.getState().inspectedAgent).toBe("deploy-bot");
    expect(useStore.getState().inspectedOwner).toEqual({ user_id: "u-7", session_id: "s-9" });
    expect(screen.queryByRole("status")).toBeNull();
  });

  // Fails if a read that answers after a later press opens its memory over the one pressed
  // last, or draws its line under an entry the person has moved on from.
  it("opens the memory pressed last when an earlier read answers late", async () => {
    const second: SkillEvidenceEntry = {
      position: 3,
      kind: "memory",
      namespace: "ns",
      id: ELSEWHERE_ID,
      available: true,
    };
    let answerFirst: (row: MemoryById) => void = () => {};
    vi.mocked(getMemoryById).mockImplementation((_org, id) =>
      id === MEMORY_ID
        ? new Promise<MemoryById>((resolve) => {
            answerFirst = resolve;
          })
        : Promise.resolve({ ...ROW, memory_id: id, memory_key: "deploy/second" }),
    );
    const user = userEvent.setup();
    render(<EvidencePanel detail={detail({ evidence: [ENTRIES[1], second], evidence_count: 2 })} />);
    await user.click(screen.getByRole("button", { name: `Open memory ${MEMORY_ID}` }));
    await waitFor(() => expect(vi.mocked(getMemoryById)).toHaveBeenCalledTimes(1));
    await user.click(screen.getByRole("button", { name: `Open memory ${ELSEWHERE_ID}` }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("deploy/second"));

    // The first read answers now, with a row: the drawer stays on the memory pressed last.
    await act(async () => answerFirst(ROW));
    expect(useStore.getState().inspectedMemoryKey).toBe("deploy/second");
    expect(screen.queryByRole("status")).toBeNull();
  });

  // Fails if the line of a link that found no row stays on the page once it shows another
  // revision: it would stand under whichever entry holds that position there.
  it("drops the line of an unopened memory when another revision is shown", async () => {
    vi.mocked(getMemoryById).mockResolvedValue({ ...ROW, found: false, namespace: "", memory_key: "" });
    const user = userEvent.setup();
    const { rerender } = render(<EvidencePanel detail={detail()} />);
    await user.click(screen.getByRole("button", { name: `Open memory ${MEMORY_ID}` }));
    expect(await screen.findByRole("status")).toHaveTextContent("This memory can no longer be opened.");

    // Another revision, whose position 2 is another memory.
    const other: SkillEvidenceEntry = {
      position: 2,
      kind: "memory",
      namespace: "ns",
      id: ELSEWHERE_ID,
      available: true,
    };
    rerender(<EvidencePanel detail={detail({ revision: 4, evidence: [ENTRIES[0], other], evidence_count: 2 })} />);
    expect(screen.getByRole("button", { name: `Open memory ${ELSEWHERE_ID}` })).toBeVisible();
    expect(screen.queryByRole("status")).toBeNull();
  });

  // Fails if a read that finds no row, or a row of another namespace than the header's,
  // opens a drawer on it or says nothing, or if a failed read is said as a missing row.
  it("says when the memory can no longer be opened", async () => {
    const user = userEvent.setup();
    render(<EvidencePanel detail={detail()} />);
    const link = () => screen.getByRole("button", { name: `Open memory ${MEMORY_ID}` });

    vi.mocked(getMemoryById).mockResolvedValueOnce({ ...ROW, found: false, namespace: "", memory_key: "" });
    await user.click(link());
    const said = await screen.findByRole("status");
    expect(said).toHaveTextContent("This memory can no longer be opened.");
    // Under the row whose link was pressed.
    expect(rows()[1]).toContainElement(said);
    expect(useStore.getState().inspectedMemoryKey).toBeNull();

    vi.mocked(getMemoryById).mockResolvedValueOnce({ ...ROW, namespace: "journal" });
    await user.click(link());
    await waitFor(() => expect(vi.mocked(getMemoryById)).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("status")).toHaveTextContent("This memory can no longer be opened.");
    expect(useStore.getState().inspectedMemoryKey).toBeNull();

    vi.mocked(getMemoryById).mockRejectedValueOnce(new Error("network down"));
    await user.click(link());
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^Couldn't open this memory: /));
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
  });

  // Fails if the count of withheld entries is not the server's count less the entries it
  // answered, if a withheld entry's namespace, id or position is drawn, if the contributors
  // are named otherwise than the Contributors row names them, or if a revision without a
  // contributor names nobody yet keeps the second sentence.
  it("names who can read withheld evidence", async () => {
    const { container } = render(
      <EvidencePanel detail={detail({ evidence: ENTRIES.slice(0, 2), evidence_count: 5, evidence_withheld: true })} />,
    );
    expect(rows()).toHaveLength(2);
    expect(
      screen.getByText(
        "3 entries are in namespaces you cannot read. bob, carol could read them when they saved this revision.",
      ),
    ).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    // Every entry is withheld: the count and the names, and no list.
    render(<EvidencePanel detail={detail({ evidence: [], evidence_count: 1, evidence_withheld: true })} />);
    expect(screen.queryByRole("list", { name: "Evidence entries" })).toBeNull();
    expect(
      screen.getByText(
        "1 entry is in namespaces you cannot read. bob, carol could read them when they saved this revision.",
      ),
    ).toBeVisible();
    cleanup();

    render(
      <EvidencePanel detail={detail({ evidence: [], evidence_count: 2, evidence_withheld: true, contributors: [] })} />,
    );
    expect(screen.getByText("2 entries are in namespaces you cannot read.")).toBeVisible();
    expect(screen.queryByText(/could read them/)).toBeNull();
    cleanup();

    // Nothing withheld: no such line.
    render(<EvidencePanel detail={detail()} />);
    expect(screen.queryByText(/you cannot read/)).toBeNull();
  });

  // Fails if a revision that names no evidence, or an answer from a server that reads no
  // such flag, draws the heading or an empty list.
  it("is absent for a revision without evidence", () => {
    const { container, rerender } = render(
      <EvidencePanel detail={detail({ evidence: [], evidence_count: 0, evidence_withheld: false })} />,
    );
    expect(container).toBeEmptyDOMElement();
    const { evidence: _e, evidence_count: _c, evidence_withheld: _w, ...older } = detail();
    rerender(<EvidencePanel detail={older} />);
    expect(container).toBeEmptyDOMElement();
  });
});
