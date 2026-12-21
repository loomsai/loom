import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BrowseEntry, MineRows, MyNamespaceEntry, OrgNamespace, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { confirmAction } from "../components/ConfirmDialog";
import { Browse } from "./Browse";

// An org admin manages every memory namespace of its org (`authz.org_reach`): Namespaces in
// your org lists the org's namespaces (`namespace.list`) under those it manages. A public
// namespace the caller already belongs to says the role it holds there.

const pub = (namespace: string): BrowseEntry => ({
  namespace,
  description: "",
  kind: "memory",
  owner_email: "",
  member_count: 2,
  created_at: "",
  join_policy: "approval",
});
const mineRow = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
});
const org = (namespace: string, kind = "memory", classification?: "restricted"): OrgNamespace => ({
  namespace,
  kind,
  classification,
  owner_email: "",
  description: `${namespace} notes`,
  tags: [],
  visibility: "private",
});

// Leave asks first: the test reads what it asks, and answers no.
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => false) }));
// The dialog a row's Settings opens: the test reads which namespace it opened on.
vi.mock("../flows/NamespaceSettingsDialog", () => ({
  NamespaceSettingsDialog: ({ namespace }: { namespace: string }) => <div data-testid="settings-of">{namespace}</div>,
}));

const listMine = vi.fn<() => Promise<MineRows>>();
const listOrgNamespaces = vi.fn<() => Promise<{ rows: OrgNamespace[]; truncated: boolean }>>();
let browse: BrowseEntry[] = [];
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    browseNamespaces: vi.fn(async () => browse),
    listMine: () => listMine(),
    listOrgNamespaces: () => listOrgNamespaces(),
  };
});

const who = (roles: string[], reads_org: boolean): WhoAmI => ({
  authenticated: true,
  subject: "ann@adm.test",
  org: "adm",
  namespaces: ["annadmin"],
  roles,
  reads_org,
});
const managed = async () =>
  (await screen.findByRole("heading", { name: /Namespaces you manage/ })).closest("section") as HTMLElement;

beforeEach(() => {
  invalidateShared();
  listMine.mockReset();
  listOrgNamespaces.mockReset();
  browse = [];
  useStore.setState({
    authed: true,
    identity: { org: "adm", namespace: "annadmin", agent: "loom-ui" },
    view: "browse",
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ identity: null, whoami: null });
});

describe("Namespaces in your org for an org admin", () => {
  it("lists the org's memory namespaces under those it manages, with Invite", async () => {
    useStore.setState({ whoami: who(["ORG_ADMIN"], true) });
    listMine.mockResolvedValue([mineRow("annadmin", "admin")]);
    listOrgNamespaces.mockResolvedValue({
      rows: [org("annadmin"), org("team-x"), org("repo-x", "code"), org("bench-1", "bench")],
      truncated: false,
    });
    render(<Browse />);
    expect(await screen.findByRole("button", { name: "team-x" })).toBeInTheDocument();
    const section = await managed();
    expect(within(section).getByRole("button", { name: "team-x" })).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Invite people to team-x" })).toBeInTheDocument();
    expect(within(section).getByText("you administer adm")).toBeInTheDocument();
    // Its own namespace once; a repository and a benchmark namespace are not managed here.
    expect(within(section).getAllByRole("button", { name: "annadmin" })).toHaveLength(1);
    expect(within(section).queryByRole("button", { name: "repo-x" })).toBeNull();
    expect(within(section).queryByRole("button", { name: "bench-1" })).toBeNull();
  });

  it("offers its public namespaces to manage, not to join", async () => {
    useStore.setState({ whoami: who(["ORG_ADMIN"], true) });
    browse = [pub("team-pub")];
    listMine.mockResolvedValue([]);
    listOrgNamespaces.mockResolvedValue({ rows: [org("team-pub")], truncated: false });
    render(<Browse />);
    const list = await screen.findByTestId("browse-list");
    expect(await within(list).findByRole("button", { name: "Invite people to team-pub" })).toBeInTheDocument();
    expect(within(list).queryByRole("button", { name: "Join" })).toBeNull();
  });

  it("offers Leave only where a grant is held, never for what the reach alone manages", async () => {
    useStore.setState({ whoami: who(["ORG_ADMIN"], true) });
    browse = [pub("team-pub"), pub("team-v")];
    listMine.mockResolvedValue([mineRow("annadmin", "admin"), mineRow("team-v", "viewer")]);
    listOrgNamespaces.mockResolvedValue({
      rows: [org("annadmin"), org("team-x"), org("team-pub"), org("team-v")],
      truncated: false,
    });
    const user = userEvent.setup();
    render(<Browse />);
    const section = await managed();
    const list = await screen.findByTestId("browse-list");
    const leaves = async (where: HTMLElement, ns: string) => {
      await user.click(await within(where).findByRole("button", { name: `Actions for ${ns}` }));
      const menu = await screen.findByRole("menu");
      const offered = within(menu).queryByRole("menuitem", { name: "Leave" }) !== null;
      await user.keyboard("{Escape}");
      return offered;
    };
    expect(await leaves(section, "annadmin")).toBe(true);
    expect(await leaves(section, "team-x")).toBe(false);
    expect(await leaves(list, "team-pub")).toBe(false);
    expect(await leaves(list, "team-v")).toBe(true);
    // Leaving a grant the reach also covers keeps the namespace readable, and says so.
    await user.click(within(list).getByRole("button", { name: "Actions for team-v" }));
    await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Leave" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalled());
    expect(vi.mocked(confirmAction).mock.lastCall?.[0].message).toMatch(
      /As an admin of the org you still read and manage it/,
    );
  });

  it("leaves out a restricted namespace it holds only a viewer grant on: the reach covers none", async () => {
    useStore.setState({ whoami: who(["ORG_ADMIN"], true) });
    listMine.mockResolvedValue([mineRow("annadmin", "admin"), mineRow("vault", "viewer")]);
    listOrgNamespaces.mockResolvedValue({
      rows: [org("annadmin"), org("team-x"), org("vault", "memory", "restricted")],
      truncated: false,
    });
    render(<Browse />);
    const section = await managed();
    expect(await within(section).findByRole("button", { name: "team-x" })).toBeInTheDocument();
    expect(within(section).queryByRole("button", { name: "vault" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Invite people to vault" })).toBeNull();
  });

  it("draws the first rows of a long managed list, then all of them on Show all", async () => {
    useStore.setState({ whoami: who(["ORG_ADMIN"], true) });
    listMine.mockResolvedValue([]);
    const names = Array.from({ length: 60 }, (_, i) => `team-${String(i).padStart(2, "0")}`);
    listOrgNamespaces.mockResolvedValue({ rows: names.map((n) => org(n)), truncated: false });
    const user = userEvent.setup();
    render(<Browse />);
    const section = await managed();
    expect(within(section).queryByRole("button", { name: "team-59" })).toBeNull();
    await user.click(within(section).getByRole("button", { name: "Show all 60" }));
    expect(within(section).getByRole("button", { name: "team-59" })).toBeInTheDocument();
  });

  it("says when the org holds more namespaces than the page read", async () => {
    useStore.setState({ whoami: who(["ORG_ADMIN"], true) });
    listMine.mockResolvedValue([]);
    listOrgNamespaces.mockResolvedValue({ rows: [org("team-x")], truncated: true });
    render(<Browse />);
    expect(await screen.findByTestId("org-cut")).toBeInTheDocument();
  });

  it("reads no org list for a token the server says reaches nothing past its claim", async () => {
    // An org admin token of org `*` holds the role and administers no org.
    useStore.setState({ whoami: who(["ORG_ADMIN"], false) });
    listMine.mockResolvedValue([mineRow("annadmin", "admin")]);
    render(<Browse />);
    expect(within(await managed()).getByRole("button", { name: "annadmin" })).toBeInTheDocument();
    expect(listOrgNamespaces).not.toHaveBeenCalled();
  });
});

describe("Namespaces in your org: where you stand on a public namespace", () => {
  it("names the role held on a public namespace you belong to", async () => {
    useStore.setState({ whoami: who(["WRITER"], false) });
    browse = [pub("team-a"), pub("team-b"), pub("team-c")];
    listMine.mockResolvedValue([mineRow("team-a", "viewer"), mineRow("team-b", "writer")]);
    render(<Browse />);
    const list = await screen.findByTestId("browse-list");
    const rowOf = (ns: string) =>
      within(list).getByRole("button", { name: ns }).closest<HTMLElement>(".list-row") as HTMLElement;
    expect(await within(rowOf("team-a")).findByText("You: viewer")).toBeInTheDocument();
    expect(within(rowOf("team-b")).getByText("You: writer")).toBeInTheDocument();
    expect(within(rowOf("team-c")).queryByText(/^You:/)).toBeNull();
    expect(screen.getByRole("heading", { name: "Public namespaces" })).toBeInTheDocument();
  });
});

describe("Namespaces in your org: a namespace a first write registered", () => {
  const completable = (namespace: string) => ({
    namespace,
    kind: "memory",
    visibility: "private" as const,
    title: "",
    description: "",
  });

  it("lists one its owner sets up under those it manages, with Settings opening its settings", async () => {
    useStore.setState({ whoami: who(["WRITER"], false) });
    // The owner holds no grant on it: list_mine's completes_registration names it apart.
    listMine.mockResolvedValue(
      Object.assign([mineRow("team-b", "writer")], { completes_registration: [completable("rae-team")] }),
    );
    render(<Browse />);
    const section = await managed();
    expect(within(section).queryByRole("button", { name: "team-b" })).toBeNull();
    // A writer invites nobody: Settings is its one action.
    expect(within(section).queryByRole("button", { name: /Invite people/ })).toBeNull();
    await userEvent.hover(within(section).getByRole("button", { name: "Settings" }));
    expect(
      await screen.findAllByText(
        "You created rae-team by saving to it. You can change its settings until someone else joins.",
      ),
    ).not.toHaveLength(0);
    await userEvent.click(within(section).getByRole("button", { name: "Settings" }));
    expect(screen.getByTestId("settings-of")).toHaveTextContent("rae-team");
  });

  it("says No owner only on an org namespace a first write registered with no person named", async () => {
    useStore.setState({ whoami: who(["ORG_ADMIN"], true) });
    listMine.mockResolvedValue([]);
    listOrgNamespaces.mockResolvedValue({
      rows: [
        { ...org("bot-team"), tags: ["auto-registered"] },
        { ...org("rae-team"), owner_email: "rae@adm.test", tags: ["auto-registered"] },
        org("made-team"),
      ],
      truncated: false,
    });
    render(<Browse />);
    const section = await managed();
    const rowOf = (ns: string) =>
      within(section).getByRole("button", { name: ns }).closest<HTMLElement>(".list-row") as HTMLElement;
    expect(await within(rowOf("bot-team")).findByText("No owner")).toBeInTheDocument();
    expect(within(rowOf("rae-team")).queryByText("No owner")).toBeNull();
    expect(within(rowOf("made-team")).queryByText("No owner")).toBeNull();
  });
});
