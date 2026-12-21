// The Library on a repository's trunk code namespace: its shelf, titled by the repository,
// once code.repos names the namespace a trunk; the review of its drafts with Publish, Reject
// and Still accurate needing the repository's maintainer; every other write left out for a
// reader and a maintainer alike; and the empty trunk's words.
import userEvent from "@testing-library/user-event";
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import type { CodeRepoSummary } from "../api/code";
import { mark } from "../components/docs/fixtures";
import { needsMaintainer } from "../lib/callReason";
import { docsText } from "../lib/docsText";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { sharedCodeRepos } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { Documents } from "./Documents";

vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));
// The document's panels read on their own: their own tests cover them.
vi.mock("../components/docs/DocumentPanels", () => ({ DocumentPanels: () => null }));

const NS = "code-shop";
const BRANCH = "code-shop-b1";
const MAINTAINER = needsMaintainer("acme/shop");
const REPOS = [
  { org: "acme", namespace: NS, repo: "github.com/acme/shop", branch: "main", primary_namespace: NS },
  { org: "acme", namespace: BRANCH, repo: "github.com/acme/shop", branch: "b1", primary_namespace: NS },
] as CodeRepoSummary[];

const URI = "docs/setup.md";
const TEXT = ["# Setup", "Intro.", "## Config", "Edit config.yaml."].join("\n");
const CONFIG = mark({ mark_id: "m-cfg", section: "Setup > Config", line: 3 });
const ROW = {
  namespace: NS,
  source_uri: URI,
  title: "Setup",
  original_filename: "setup.md",
  tags: [],
  has_blob: false,
  ingested_at: "2026-12-01T10:00:00Z",
  marks: [CONFIG],
  open_drafts: [],
};
// A code draft as the server serves it to a trunk's reader: its text, no publish lines.
const HELD = {
  draft_id: "d1",
  namespace: NS,
  source_uri: URI,
  title: "Setup",
  author: "process:docs-from-code",
  author_kind: "agent",
  session_id: "s1",
  base_revision: 4,
  content_sha256: "d".repeat(64),
  change_note: "Describe the new config key",
  state: "open",
  created_at: "2026-12-13 10:00:00",
  updated_at: "2026-12-13 10:00:00",
  content: `${TEXT}\nSet retries.`,
  drafted_from: "code",
  review: null,
};

// The trunk's deleted documents: one a person deleted, one its source's exclusion list names.
const GONE = [
  { ...ROW, source_uri: "docs/old.md", title: "Old", deleted_at: "2026-12-03T14:12:00Z", deleted_reason: "person" },
  {
    ...ROW,
    source_uri: "docs/calls.md",
    title: "Calls",
    deleted_at: "2026-12-03T14:12:00Z",
    deleted_reason: "excluded",
    deleted_source: "board-calls",
  },
];

let rows: (typeof ROW)[] = [];

function stubNetwork() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
      const sent = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      let body: unknown = { rows: [], entries: [], sources: [], total: 0, next_cursor: null, status: "ok" };
      if (path === "/v1/knowledge.list") body = { rows: sent.deleted_only ? GONE : rows, next_cursor: null };
      else if (path === "/v1/knowledge.get")
        body = {
          found: true,
          source_uri: URI,
          title: "Setup",
          tags: [],
          content: TEXT,
          revision: 4,
          text_owner: { kind: "loom" },
          stale_sections: [CONFIG],
          draft: sent.draft_id ? HELD : null,
          drafts: null,
        };
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
}

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

function seed(role: MyNamespaceEntry["role"], namespace = NS) {
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "maya", org: "acme", roles: [], namespaces: [NS, BRANCH] },
    myNamespaces: [NS, BRANCH].map(
      (n) => ({ namespace: n, role, status: "active", visibility: "private", kind: "code" }) as MyNamespaceEntry,
    ),
    identity: { org: "acme", namespace, agent: "loom-ui" },
    view: "knowledge",
  });
}

const EMPTY_LINE =
  "Documents appear here from the repository's Markdown files when Markdown files as documents is on (the repository card, under Docs), from documents drafted from its code (the Explore tab, or loom docs from-code), and from what agents write here.";

describe("The Library on a trunk", () => {
  beforeEach(() => {
    rows = [ROW];
    resetNamespaceRoleCache();
    vi.mocked(sharedCodeRepos).mockResolvedValue(REPOS);
    stubNetwork();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
    window.history.replaceState(null, "", "/");
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
  });

  it("trunk shows the shelf titled Documents in acme/shop; branch keeps noPlace", async () => {
    seed("viewer");
    render(<Documents />);
    expect(
      await screen.findByRole("heading", { level: 1, name: "Documents in acme/shop" }, { timeout: 5000 }),
    ).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Preview Setup" })).toBeInTheDocument();
    cleanup();
    seed("viewer", BRANCH);
    render(<Documents />);
    expect(await screen.findByText(new RegExp(`${BRANCH} holds no documents`))).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /Documents in/ })).toBeNull();
  });

  // Fails when the rail's Document sources, which opens the Sources panel on any place,
  // opens nothing on a trunk while the rail marks it as the page shown.
  it("a trunk opened on its Sources panel says it has no document sources", async () => {
    window.history.replaceState(null, "", `/library?namespace=${NS}&sources=open`);
    seed("viewer");
    render(<Documents />);
    const panel = await screen.findByRole("region", { name: "Sources" }, { timeout: 5000 });
    expect(panel).toHaveTextContent("A repository's documents come from its own files: it has no document sources.");
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
  });

  // Fails if a trunk reads "holds no documents" before code.repos says it is a trunk.
  it("a code namespace shows the skeleton until code.repos answers, never noPlace first", async () => {
    let answer: (r: CodeRepoSummary[]) => void = () => {};
    vi.mocked(sharedCodeRepos).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    seed("viewer");
    render(<Documents />);
    expect(await screen.findByRole("status", { name: "Loading documents" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Documents" })).toBeInTheDocument();
    expect(screen.queryByText(/holds no documents/)).toBeNull();
    await act(async () => answer(REPOS));
    expect(await screen.findByRole("heading", { level: 1, name: "Documents in acme/shop" })).toBeInTheDocument();
    expect(screen.queryByText(/holds no documents/)).toBeNull();
  });

  // Fails if a reader is offered a decision the server refuses, or reads it in writer words a
  // repository does not grant.
  it("a reader sees Publish, Reject and Still accurate disabled with Needs maintainer on acme/shop, never Needs writer", async () => {
    window.history.replaceState(null, "", `/documents?namespace=${NS}&doc=${encodeURIComponent(URI)}&draft=d1`);
    seed("viewer");
    useStore.getState().bootView("knowledge");
    render(<Documents />);
    await settle();
    const review = await screen.findByRole("dialog", { name: docsText("ui.review.title", { uri: URI }) });
    for (const name of [docsText("ui.review.publish"), docsText("ui.review.reject")]) {
      const button = await within(review).findByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(MAINTAINER);
    }
    expect(within(review).queryByText(/Needs writer/)).toBeNull();
    await userEvent.click(within(review).getByRole("button", { name: "Close" }));
    await settle();
    const preview = screen.getByRole("dialog", { name: "Setup" });
    const callout = await within(preview).findByRole("region", { name: "Setup > Config" });
    const still = within(callout).getByRole("button", { name: "Still accurate" });
    expect(still).toHaveAttribute("aria-disabled", "true");
    expect(still).toHaveAccessibleDescription(MAINTAINER);
    expect(within(preview).queryByText(/Needs writer/)).toBeNull();
    for (const name of [
      "Edit content",
      "Report a problem…",
      "Schema check",
      docsText("ui.links.replaces"),
      docsText("ui.checks.leave_out"),
    ])
      expect(within(preview).queryByRole("button", { name })).toBeNull();
    // The document view's controls are there: only its writes are not.
    expect(within(preview).getByRole("button", { name: /^Download/ })).toBeInTheDocument();
  });

  // Fails if the Possibly stale list tells a reader they need writer, a role a repository
  // does not grant.
  it("a reader's group confirm in the Possibly stale list names the maintainer, never Needs writer", async () => {
    const back = mark({ mark_id: "m-back", section: "Setup", line: 1, trust: "back", demotes: false });
    rows = [{ ...ROW, marks: [CONFIG, back] }];
    seed("viewer");
    render(<Documents />);
    await screen.findByRole("button", { name: "Preview Setup" }, { timeout: 5000 });
    await userEvent.click(screen.getByRole("button", { name: docsText("ui.label.possibly_stale") }));
    const group = await screen.findByRole("button", { name: docsText("ui.callout.confirm_back", { n: "0" }) });
    expect(group).toHaveAttribute("aria-disabled", "true");
    await waitFor(() => expect(group).toHaveAccessibleDescription(MAINTAINER));
    expect(screen.queryByText(/Needs writer/)).toBeNull();
  });

  for (const role of ["viewer", "admin"] as const) {
    it(`on a trunk Add document, upload, Move, Replace, Delete and Share are absent for reader and maintainer (${role})`, async () => {
      seed(role);
      render(<Documents />);
      await screen.findByRole("button", { name: "Preview Setup" }, { timeout: 5000 });
      await settle();
      expect(screen.queryByRole("button", { name: "Add document" })).toBeNull();
      expect(screen.queryByRole("button", { name: "New collection" })).toBeNull();
      expect(screen.queryByRole("button", { name: /^Share/ })).toBeNull();
      expect(screen.queryByRole("checkbox", { name: "Select Setup" })).toBeNull();
      expect(screen.queryByText("Sources")).toBeNull();
      await userEvent.click(screen.getByRole("button", { name: "Actions for Setup" }));
      const menu = await screen.findByRole("menu", { name: "Actions for Setup" });
      const items = within(menu)
        .getAllByRole("menuitem")
        .map((i) => i.textContent ?? "");
      expect(items).toContain("Preview");
      expect(items).toContain("Copy URI");
      for (const write of [
        "Replace content",
        "Edit details",
        "Move to…",
        "Stewardship…",
        "Place legal hold…",
        "Delete",
      ])
        expect(items).not.toContain(write);
    });

    // Fails if a trunk's Recently deleted offers Restore or Let back in, writes its review
    // leaves out.
    it(`on a trunk Recently deleted lists the deleted documents with no Restore or Let back in (${role})`, async () => {
      seed(role);
      render(<Documents />);
      await screen.findByRole("button", { name: "Preview Setup" }, { timeout: 5000 });
      // The toolbar draws the button twice: one for a phone, one beside the sort.
      await userEvent.click(screen.getAllByRole("button", { name: "Recently deleted" })[0]);
      const list = await screen.findByRole("list", { name: "Deleted documents" });
      expect(within(list).getByText("Old")).toBeInTheDocument();
      expect(within(list).getByText("Calls")).toBeInTheDocument();
      expect(within(list).queryByRole("button")).toBeNull();
      expect(screen.getByRole("heading", { level: 1, name: "Documents in acme/shop" })).toBeInTheDocument();
      expect(screen.getByText(/^Deleted documents of acme\/shop, newest first/)).toBeInTheDocument();
    });

    it(`an empty trunk shows the trunk copy for reader and maintainer (${role})`, async () => {
      rows = [];
      seed(role);
      render(<Documents />);
      const title = await screen.findByRole("heading", { name: "No documents in acme/shop yet" }, { timeout: 5000 });
      expect(screen.getByText(EMPTY_LINE)).toBeInTheDocument();
      expect(title).toBeInTheDocument();
      expect(screen.queryByTestId("library-empty-drop")).toBeNull();
      expect(screen.queryByRole("button", { name: "Add document" })).toBeNull();
      expect(screen.queryByText(/Upload/)).toBeNull();
      expect(screen.queryByText("Nothing has been added yet. Its members who write can add documents.")).toBeNull();
      await waitFor(() => expect(screen.queryByText(/No documents yet/)).toBeNull());
    });
  }
});
