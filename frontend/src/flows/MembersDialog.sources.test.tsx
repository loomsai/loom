/** The members dialog tells whoever can change the members what a change does to the
 *  documents the place's sources imported, and Remove's confirm on a person says a
 *  connected source they own stops. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "../test/rtl";
import * as api from "../api";
import * as sources from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { MembersDialog } from "./MembersDialog";

vi.mock("../api/knowledgeSources", () => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => false) }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, listGrants: vi.fn(), listCollections: vi.fn(), revokeGrant: vi.fn(async () => ({})) };
});

const ORG = "acme";
const PLACE = "col-plans";
const at = "2026-09-17T14:50:28Z";
const grant = (subject: string, role = "writer") => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: "alice",
});
const ROWS = [
  grant("alice", "admin"),
  grant("carol"),
  grant("group:eng", "viewer"),
  grant("agent:ci"),
  grant("sa:deploy"),
  grant("everyone", "viewer"),
];

const source = (name: string, policy: string, credential_mode = "shared"): KnowledgeSource => ({
  name,
  kind: "gdrive",
  credential_mode,
  access: "namespace",
  access_rule: { reader_policy: policy },
  config: {},
  created_by: "",
  created_at: at,
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
});

const listed = (...rows: KnowledgeSource[]) =>
  vi.mocked(sources.listKnowledgeSources).mockResolvedValue({ enabled: true, sources: rows });

const WIDE = "Anyone you add can read every copy imported by handbook, whatever the provider permits.";
const STOPS =
  "Removing a person, or lowering them below writer, stops a connected source they own here and deletes its copies.";
const CONFIRM_STOPS = "If they own a connected source here, it stops and its copies are deleted.";
// What Remove says of carol without a source: the grant to everyone still lets her in.
const REVOKED = `Their grant here is revoked. Everyone in ${ORG} can still see it.`;

const dialog = (open = true, manage = true) => (
  <MembersDialog open={open} onOpenChange={() => {}} org={ORG} namespace={PLACE} label="Plans" manage={manage} />
);

/** The message Remove's confirm showed for `name`'s row. */
async function removeMessage(name: string): Promise<string> {
  vi.mocked(confirmAction).mockClear();
  fireEvent.click(screen.getByRole("button", { name }));
  await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
  return vi.mocked(confirmAction).mock.calls[0]?.[0].message ?? "";
}

beforeEach(() => {
  vi.clearAllMocks();
  invalidateShared();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: ORG, roles: [] } });
  vi.mocked(api.listGrants).mockResolvedValue({ rows: ROWS } as never);
  vi.mocked(api.listCollections).mockResolvedValue({
    collections: [{ namespace: PLACE, parent: "", personal: false, role: "admin" }],
    next_cursor: null,
  });
});

describe("MembersDialog and the place's sources", () => {
  it("shows the note to a caller who can manage, above the add controls", async () => {
    listed(source("handbook", "collection_wide"));
    render(dialog());
    const note = await screen.findByText(WIDE);
    expect(sources.listKnowledgeSources).toHaveBeenCalledWith({ org: ORG, namespace: PLACE }, expect.anything());
    // Under the member rows, and above the add field once it opens.
    fireEvent.click(screen.getByRole("button", { name: "Add member" }));
    const field = await screen.findByLabelText(/to share with$/);
    const after = (a: Node, b: Node) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    expect(after(screen.getByText("carol"), note)).toBe(true);
    expect(after(note, field)).toBe(true);
  });

  it("reads no sources for a caller who cannot manage, and shows no note", async () => {
    listed(source("handbook", "collection_wide"));
    render(dialog(true, false));
    // The members are on screen, with Add member unavailable.
    await screen.findByText("carol");
    expect(screen.getByRole("button", { name: "Add member" })).toHaveAttribute("aria-disabled", "true");
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
    expect(screen.queryByText(WIDE)).toBeNull();
  });

  it("reads the sources again at each open", async () => {
    listed(source("handbook", "collection_wide"));
    const { rerender } = render(dialog());
    await screen.findByText(WIDE);
    rerender(dialog(false));
    listed(source("handbook", "collection_wide"), source("wiki", "collection_wide"));
    rerender(dialog());
    expect(
      await screen.findByText(
        "Anyone you add can read every copy imported by handbook and wiki, whatever the provider permits.",
      ),
    ).toBeInTheDocument();
    expect(sources.listKnowledgeSources).toHaveBeenCalledTimes(2);
  });

  it("says a connected source stops when its owner is removed or lowered", async () => {
    listed(source("handbook", "collection_wide"), source("mine", "owner_only", "connected"));
    const { unmount } = render(dialog());
    await screen.findByText(WIDE);
    expect(screen.getByText(STOPS)).toBeInTheDocument();
    unmount();
    // No connected source listed: the note is there, without the sentence.
    listed(source("handbook", "collection_wide"));
    render(dialog());
    await screen.findByText(WIDE);
    expect(screen.queryByText(STOPS)).toBeNull();
  });

  it("Remove's confirm on a person names the connected source", async () => {
    listed(source("mine", "owner_only", "connected"));
    render(dialog());
    await screen.findByText(STOPS);
    expect(await removeMessage("Remove carol")).toBe(`${REVOKED} ${CONFIRM_STOPS}`);
    // Only a signed-in person connects an account: a group, an agent, a service account
    // and the grant to everyone own no source.
    expect(await removeMessage("Remove group eng")).not.toContain("connected source");
    expect(await removeMessage("Remove agent ci")).not.toContain("connected source");
    expect(await removeMessage("Remove Deploy bot")).not.toContain("connected source");
    expect(await removeMessage(`Stop sharing with everyone in ${ORG}`)).not.toContain("connected source");
  });

  it("Remove's confirm says nothing of a source when none listed is connected", async () => {
    listed(source("handbook", "collection_wide"));
    render(dialog());
    await screen.findByText(WIDE);
    expect(await removeMessage("Remove carol")).toBe(REVOKED);
  });

  it("Remove's confirm names the connected source when the sources could not be read", async () => {
    vi.mocked(sources.listKnowledgeSources).mockRejectedValue(new Error("refused"));
    render(dialog());
    await screen.findByText(/could not be read/);
    expect(await removeMessage("Remove carol")).toBe(`${REVOKED} ${CONFIRM_STOPS}`);
    expect(await removeMessage("Remove agent ci")).not.toContain("connected source");
    // The dialog's own controls stay available.
    expect(screen.getByRole("button", { name: "Add member" })).not.toHaveAttribute("aria-disabled");
  });

  it("words a namespace's and a repository's note without the collections read", async () => {
    // Held open: the loading line is where the place's noun shows.
    let answer: (list: { enabled: boolean; sources: KnowledgeSource[] }) => void = () => {};
    vi.mocked(sources.listKnowledgeSources).mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    const handbook = { enabled: true, sources: [source("handbook", "collection_wide")] };
    const { unmount } = render(<MembersDialog open onOpenChange={() => {}} org={ORG} namespace="team" manage />);
    expect(await screen.findByText("Loading the namespace's document sources")).toBeInTheDocument();
    answer(handbook);
    await screen.findByText(WIDE);
    unmount();
    render(<MembersDialog open onOpenChange={() => {}} org={ORG} namespace="code-x" kind="code" manage />);
    expect(await screen.findByText("Loading the repository's document sources")).toBeInTheDocument();
    answer(handbook);
    await screen.findByText(WIDE);
    expect(api.listCollections).not.toHaveBeenCalled();
  });
});
