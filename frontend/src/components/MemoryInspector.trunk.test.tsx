/** The drawer on a repository's trunk code namespace: a reader reads every row and edits or
 *  deletes the rows they wrote; deciding and judging need the repository's maintainer; the
 *  writes outside the review are not drawn; a decision read from a pull request links it and
 *  shows its quote. */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MemoryProvenance, MyNamespaceEntry, WhoAmI } from "../api";
import type { CodeRepoSummary } from "../api/code";
import type { UpstreamChange } from "../api/upstream";
import { needsMaintainer } from "../lib/callReason";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared, sharedCodeRepos } from "../lib/sharedReads";
import * as U from "../lib/upstream";
import { useStore } from "../lib/state";
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import { MemoryInspector } from "./MemoryInspector";
import { toast } from "./Toast";

vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(),
    pinMemory: vi.fn(async () => ({ version: 4, pinned: true })),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
vi.mock("../api/memoryLifecycle", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/memoryLifecycle")>()),
  recordMemoryOutcome: vi.fn(),
}));
import { getMemory, getProvenance, pinMemory } from "../api";
import { recordMemoryOutcome } from "../api/memoryLifecycle";

const NS = "code-shop";
const MAINTAINER = needsMaintainer("acme/shop");
const identity = { org: "acme", namespace: NS, agent: "loom-ui" };
const KEY = "decision/retry-budget";

const ROW: MemoryDetail = {
  found: true,
  memory_id: "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee",
  value: "Retries stay under the client's budget.",
  memory_type: "decision",
  confidence: 0.9,
  version: 3,
  pinned: false,
  created_at: "2026-12-01T09:00:00Z",
  updated_at: "2026-12-01T09:00:00Z",
  tags: ["source-kind:pr_description"],
  status: "active",
  agent: "pr-reader",
  actor: "human:dana",
  stage: "undecided",
  kept_tags: ["source-kind:pr_description"],
};

const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: NS,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "code",
});
const maya: WhoAmI = { authenticated: true, subject: "maya", org: "acme", roles: [], namespaces: [NS] };

function seed(role: MyNamespaceEntry["role"], row: MemoryDetail = ROW) {
  vi.mocked(getMemory).mockResolvedValue(row);
  useStore.setState({
    authed: true,
    whoami: maya,
    myNamespaces: [member(role)],
    identity,
    inspectedMemoryKey: KEY,
  });
}

const trunkRows = (host = "github.com") =>
  [
    { org: "acme", namespace: NS, repo: `${host}/acme/shop`, branch: "main", primary_namespace: NS },
  ] as CodeRepoSummary[];

const draw = () =>
  render(<MemoryInspector identity={identity} memoryKey={KEY} onClose={() => {}} onChanged={() => {}} />);

async function open(host = "github.com") {
  vi.mocked(sharedCodeRepos).mockResolvedValue(trunkRows(host));
  draw();
  await screen.findByText("Retries stay under the client's budget.", {}, { timeout: 5000 });
  // The trunk is known once code.repos answers: the footer then names its maintainer.
  await waitFor(() => expect(sharedCodeRepos).toHaveBeenCalled());
}

/** The Provenance section, opened: it reads memory.provenance only then. */
const provenance = () => userEvent.click(screen.getByRole("button", { name: /Provenance/ }));
const footer = () => screen.getByRole("button", { name: "More actions" }).closest("footer") as HTMLElement;
async function menu() {
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
  return screen.findByRole("menu", { name: "More actions" });
}

describe("MemoryInspector on a trunk", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    // The drawer remembers for the session which sections were open.
    sessionStorage.clear();
  });
  afterEach(() => {
    cleanup();
    invalidateShared();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  // Fails if a reader is offered a decision the server refuses, or reads it in writer words.
  it("reader on a trunk: pin, helped, misled disabled with Needs maintainer on acme/shop", async () => {
    seed("viewer");
    await open();
    const items = await menu();
    for (const name of ["Pin and decide", "This helped", "This misled"]) {
      const item = await within(items).findByRole("menuitem", { name });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAccessibleDescription(MAINTAINER);
    }
    expect(within(items).queryByText(/Needs writer/)).toBeNull();
    await userEvent.click(within(items).getByRole("menuitem", { name: "Pin and decide" }));
    expect(pinMemory).not.toHaveBeenCalled();
    expect(recordMemoryOutcome).not.toHaveBeenCalled();
  });

  // Fails if the drawer spells the caller other than the server does, and locks a member out
  // of the rows the member rule lets them change.
  it("reader keeps Edit and Delete on own row, compared with callerActor", async () => {
    seed("viewer", { ...ROW, actor: "human:maya" });
    await open();
    for (const name of ["Edit", "Delete"])
      await waitFor(() => expect(within(footer()).getByRole("button", { name })).not.toHaveAttribute("aria-disabled"));
  });

  it("reader sees Edit and Delete disabled on another member's row", async () => {
    seed("viewer");
    await open();
    for (const name of ["Edit", "Delete"]) {
      const button = within(footer()).getByRole("button", { name });
      await waitFor(() => expect(button).toHaveAccessibleDescription(MAINTAINER));
      expect(button).toHaveAttribute("aria-disabled", "true");
    }
  });

  for (const role of ["viewer", "admin"] as const) {
    it(`on a trunk the drawer hides Stewardship, Apply everywhere, Copy to, Lock, Share, Rename, Report and Mark as wrong (${role})`, async () => {
      seed(role);
      await open();
      await waitFor(() => expect(screen.queryByRole("button", { name: "Still true" })).toBeNull());
      const items = await menu();
      await within(items).findByRole("menuitem", { name: "Copy as text" });
      const names = within(items)
        .getAllByRole("menuitem")
        .map((i) => i.textContent);
      expect(names).toEqual(["Pin and decide", "Copy as text", "This helped", "This misled"]);
    });
  }

  // Fails if a trunk offers Confirm, which writes the attestation of the Verify it leaves out,
  // or shows a reader a refusal in writer words, a role a repository does not have.
  const served: [MyNamespaceEntry["role"], Partial<MemoryDetail>][] = [
    ["admin", { review_actions: ["confirm"], review_refusals: {}, review_refusal_text: {} }],
    [
      "viewer",
      {
        review_actions: [],
        review_refusals: { confirm: "writer_required" },
        review_refusal_text: { confirm: "Confirming needs write access to this namespace." },
      },
    ],
  ];
  for (const [role, review] of served) {
    it(`on a trunk a decision whose read serves review actions offers no Confirm (${role})`, async () => {
      seed(role, { ...ROW, origin: "document", content_sha256: "abc", ...review });
      await open();
      const items = await menu();
      await within(items).findByRole("menuitem", { name: "Copy as text" });
      expect(within(items).queryByRole("menuitem", { name: "Verify" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
      expect(screen.queryByText(/write access/)).toBeNull();
    });
  }

  // Fails if a trunk's meeting decision whose reviews went unread reads as unconfirmed, or
  // as nothing, once its review actions are not drawn.
  it("on a trunk a decision whose reviews went unread says so in its confirmation label", async () => {
    seed("viewer", {
      ...ROW,
      origin: "meeting",
      confirmation: {
        state: "unconfirmed",
        by: [],
        process_checked: false,
        stale_review: false,
        needs_evidence: false,
        marked_wrong: null,
      },
      review_actions: [],
      review_refusals: {},
      review_refusal_text: {},
      degraded: ["decision_trust: review_records_unread (TimeoutError)"],
    });
    await open();
    expect(await screen.findByText("Reviews could not be read")).toBeInTheDocument();
    expect(screen.queryByText(/Unconfirmed/)).toBeNull();
  });

  // Fails if a drawer a link opens at boot, whose memory.get answers before code.repos does,
  // draws the writes a trunk leaves out, or Edit on another member's row, in the meantime.
  it("a drawer opened while code.repos is read waits for it before drawing any action", async () => {
    seed("viewer");
    let answer: (rows: CodeRepoSummary[]) => void = () => {};
    vi.mocked(sharedCodeRepos).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    draw();
    await waitFor(() => expect(getMemory).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.getByRole("status", { name: "Loading memory" })).toBeInTheDocument();
    expect(screen.queryByText("Retries stay under the client's budget.")).toBeNull();
    for (const name of ["More actions", "Edit", "Delete", "Still true"])
      expect(screen.queryByRole("button", { name })).toBeNull();
    act(() => answer(trunkRows()));
    await screen.findByRole("button", { name: "More actions" }, { timeout: 5000 });
    const edit = within(footer()).getByRole("button", { name: "Edit" });
    expect(edit).toHaveAttribute("aria-disabled", "true");
    expect(edit).toHaveAccessibleDescription(MAINTAINER);
    const items = await menu();
    await within(items).findByRole("menuitem", { name: "Copy as text" });
    for (const name of ["Verify", "Stewardship…"]) expect(within(items).queryByRole("menuitem", { name })).toBeNull();
  });

  // Fails if a trunk's drawer hides that a row this one rests on changed, or offers the
  // link writes its review leaves out.
  it("on a trunk the upstream changes are listed with no settle", async () => {
    const changed: UpstreamChange = {
      key: "decision/timeouts",
      memory_id: "u-1",
      agent: "pr-reader",
      user_id: "-",
      session_id: "-",
      relation: "depends_on",
      change: "revised",
      changed_at: "2026-12-12 14:05:00",
      since: "2026-12-03 09:00:00",
      also_settles_other_writers: 0,
      keep_call: {
        op: "memory.link",
        arguments: {
          namespace: NS,
          from_key: KEY,
          to_key: "decision/timeouts",
          relation: "depends_on",
          reaffirm: true,
        },
      },
    };
    seed("admin", { ...ROW, upstream_changes: [changed] });
    await open();
    const section = await screen.findByRole("region", { name: U.SECTION });
    expect(within(section).getByRole("button", { name: U.lineNames.openUpstream("decision/timeouts") })).toBeVisible();
    expect(within(section).queryByRole("button", { name: U.lineNames.stillHolds("decision/timeouts") })).toBeNull();
    expect(screen.queryByRole("button", { name: "Still true" })).toBeNull();
  });

  // Fails if a maintainer is told a trunk's decided row loads at session start, which no
  // trunk row does.
  it("toast and edit form name the repository, not session start", async () => {
    seed("admin");
    await open();
    await userEvent.click(within(footer()).getByRole("button", { name: "Edit" }));
    expect(
      await screen.findByText(
        "On acme/shop, a decided row is served before an edit of its files and in searches from a checkout, not at session start.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    const items = await menu();
    await userEvent.click(await within(items).findByRole("menuitem", { name: "Pin and decide" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Pinned and decided on acme/shop: it is served before an edit of its files and in searches from a checkout, not at session start.",
        "ok",
      ),
    );
    expect(vi.mocked(toast).mock.calls.some(([text]) => String(text).includes("session start "))).toBe(false);
  });

  for (const [host, url] of [
    ["github.com", "https://github.com/acme/shop/pull/7"],
    ["git.example.com", "https://git.example.com/acme/shop/pulls/7"],
  ] as const) {
    it(`pr: citation links to /pull/<n> on GitHub and /pulls/<n> elsewhere (${host})`, async () => {
      seed("viewer");
      vi.mocked(getProvenance).mockResolvedValue({
        found: true,
        source_kind: "document",
        source_resource_id: `pr:${host}/acme/shop#7`,
        links: [],
      } as unknown as MemoryProvenance);
      await open(host);
      await provenance();
      const link = await screen.findByRole("link", { name: new RegExp(`${host}/acme/shop#7`) });
      expect(link).toHaveAttribute("href", url);
    });
  }

  // Fails if the drawer of a decision read back from a merged PR throws on its quote (no
  // turn, no link) or leaves out where it came from.
  it("a read-back decision's drawer shows From a document, the PR and its quote", async () => {
    seed("viewer", {
      ...ROW,
      origin: "document",
      quote: {
        text: "Retries stay under the client's budget.",
        turn_id: null,
        speaker: "",
        offset_start_ms: null,
        offset_end_ms: null,
        said_at: null,
        permalink: "",
        recording_file: 0,
        recording_files: 0,
        offset_text: "",
        link: "",
        link_kind: "",
        time_precision: "section",
        section_window: "",
      },
    });
    vi.mocked(getProvenance).mockResolvedValue({
      found: true,
      source_kind: "document",
      source_resource_id: "pr:github.com/acme/shop#7",
      links: [],
    } as unknown as MemoryProvenance);
    await open();
    expect(await screen.findByText("From a document")).toBeInTheDocument();
    await provenance();
    const link = await screen.findByRole("link", { name: /github\.com\/acme\/shop#7/ });
    expect(link).toHaveAttribute("href", "https://github.com/acme/shop/pull/7");
    expect(screen.getByText("“Retries stay under the client's budget.”")).toBeInTheDocument();
  });
});
