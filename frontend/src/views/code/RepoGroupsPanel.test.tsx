import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { ApiError, type CodeRepoSummary } from "../../api";
import { deleteRepoGroup, listRepoGroups, setRepoGroup, type RepositoryGroup } from "../../api/repoGroups";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { invalidateShared } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { codeRepoFixture, stubCodeFetch } from "../../test/codeRepos";
import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { CodeView } from "../Code";
import { RepoGroupsPanel } from "./RepoGroupsPanel";

// The Repositories page's groups section: the org's groups with their members, Join or
// Request access on a member the caller cannot read through the page's join dialog, and Edit
// and Delete for a maintainer of every member.

vi.mock("../../api/repoGroups", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/repoGroups")>()),
  listRepoGroups: vi.fn(),
  setRepoGroup: vi.fn(),
  deleteRepoGroup: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

const row = (
  namespace: string,
  repo: string,
  branch: string,
  over: Partial<CodeRepoSummary> = {},
): CodeRepoSummary => ({
  ...codeRepoFixture,
  namespace,
  repo,
  branch,
  ...over,
});

const REPOS = [
  row("code-app", "acme/app", "main", { my_role: "admin" }),
  row("code-app-dev", "acme/app", "dev", { my_role: "admin" }),
  row("code-web", "acme/web", "main", { my_role: "viewer" }),
  row("code-vault", "acme/vault", "main", {
    readable: false,
    my_status: "none",
    my_role: "",
    join_policy: "approval",
  }),
  row("code-ledger", "acme/ledger", "main", { readable: false, my_status: "none", my_role: "", join_policy: "open" }),
];

const group = (repo_group: string, over: Partial<RepositoryGroup> = {}): RepositoryGroup => ({
  repo_group,
  members: ["code-app", "code-app-dev"],
  description: "",
  readable: true,
  maintainer: true,
  unreadable: [],
  hidden_members: 0,
  not_indexed: 0,
  version: 7,
  updated_at: "",
  ...over,
});

const GROUPS = [
  group("checkout", {
    members: ["code-app", "code-web", "code-vault", "code-ledger"],
    description: "The checkout path",
    readable: false,
    maintainer: false,
    unreadable: ["code-vault", "code-ledger"],
  }),
  group("platform"),
  group("search", { members: ["code-web"], readable: false, maintainer: false, hidden_members: 1 }),
];

beforeEach(() => {
  vi.mocked(listRepoGroups).mockReset().mockResolvedValue(GROUPS);
  vi.mocked(setRepoGroup).mockReset();
  vi.mocked(deleteRepoGroup).mockReset();
  vi.mocked(confirmAction).mockClear();
  vi.mocked(toast).mockClear();
});
afterEach(() => cleanup());

function renderPanel(repos = REPOS) {
  const onRequest = vi.fn();
  const view = render(<RepoGroupsPanel org="dev" repos={repos} onRequest={onRequest} />);
  return { onRequest, ...view };
}

const groupRow = async (name: string) => (await screen.findByText(name, { selector: ".font-mono" })).closest("li")!;

describe("the repository groups section", () => {
  // Fails if a member is drawn with the wrong standing, a hidden member is named, or the
  // section reads anything but the org's whole list.
  it("lists each group with its members, readable ones as chips", async () => {
    const { container } = renderPanel();
    const checkout = within(await groupRow("checkout"));
    expect(vi.mocked(listRepoGroups)).toHaveBeenCalledWith("dev", expect.anything());
    expect(checkout.getByText("The checkout path")).toBeInTheDocument();
    expect(checkout.getByText("acme/app @ main")).toBeInTheDocument();
    expect(checkout.getByText("acme/web @ main")).toBeInTheDocument();
    expect(checkout.getByRole("button", { name: "Request access: acme/vault @ main" })).toBeInTheDocument();
    expect(checkout.getByRole("button", { name: "Join: acme/ledger @ main" })).toBeInTheDocument();
    const search = within(await groupRow("search"));
    expect(search.getByText("and 1 repository you cannot see")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New group" })).not.toHaveAttribute("aria-disabled");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks for a member it cannot read through the page's join dialog, as a reader", async () => {
    const user = userEvent.setup();
    const { onRequest } = renderPanel();
    await user.click(await screen.findByRole("button", { name: "Request access: acme/vault @ main" }));
    expect(onRequest).toHaveBeenLastCalledWith(REPOS[3], "viewer");
    await user.click(screen.getByRole("button", { name: "Join: acme/ledger @ main" }));
    expect(onRequest).toHaveBeenLastCalledWith(REPOS[4], "viewer");
  });

  // Fails if a caller who does not maintain every member is offered an edit the server
  // refuses, or is not told whom to ask.
  it("keeps Edit and Delete unavailable with the members the caller does not maintain", async () => {
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Actions for checkout" }));
    const menu = within(await screen.findByRole("menu"));
    expect(menu.getByRole("menuitem", { name: /Edit/ })).toHaveAttribute("aria-disabled", "true");
    expect(menu.getByRole("menuitem", { name: /Delete/ })).toHaveAttribute("aria-disabled", "true");
    expect(
      menu.getByText(
        "Needs maintainer on acme/web @ main, acme/vault @ main and acme/ledger @ main. A maintainer of each can grant that.",
      ),
    ).toBeInTheDocument();
  });

  // Fails if a closed member blames the branch's rule where the repository's card says this
  // token is what shuts it out.
  it("says why a member is closed to a delegated token as the repository's card does", async () => {
    onTestFinished(() => useStore.setState({ whoami: null }));
    useStore.setState({ whoami: { authenticated: true, subject: "sa:t", org: "dev", delegated: true } });
    renderPanel(
      REPOS.map((r) =>
        r.namespace === "code-vault"
          ? { ...r, classification: "restricted" as const, unreadable_reason: "token_scope" as const }
          : r,
      ),
    );
    const checkout = within(await groupRow("checkout"));
    expect(checkout.queryByRole("button", { name: /^(Join|Request access): / })).toBeNull();
    expect(checkout.getByText("Restricted, and this token does not name it")).toBeInTheDocument();
    expect(checkout.getByText("Not joinable with this token — the account that created it joins")).toBeInTheDocument();
    expect(checkout.queryByText("closed to new readers")).toBeNull();
  });

  // Fails if each poll of the page's rows reads the groups again, though nothing the caller
  // reads or maintains changed.
  it("does not read the groups again for rows that come back the same", async () => {
    const { onRequest, rerender } = renderPanel();
    await groupRow("checkout");
    rerender(<RepoGroupsPanel org="dev" repos={REPOS.map((r) => ({ ...r }))} onRequest={onRequest} />);
    await groupRow("checkout");
    expect(vi.mocked(listRepoGroups)).toHaveBeenCalledTimes(1);
  });

  // Fails if Edit opens the dialog on another group, or a save leaves the dialog open or the
  // list as it was read before the save.
  it("edits a group, closes the dialog on save and reads the list again", async () => {
    vi.mocked(setRepoGroup).mockResolvedValue({ group: GROUPS[1], created: false, added: [], removed: [] });
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Actions for platform" }));
    await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: /Edit/ }));
    const dialog = within(await screen.findByRole("dialog", { name: "Edit platform" }));
    await user.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(setRepoGroup)).toHaveBeenCalledWith("dev", expect.objectContaining({ repo_group: "platform" }));
    expect(vi.mocked(listRepoGroups)).toHaveBeenCalledTimes(2);
  });

  // Fails if a group changed meanwhile closes the dialog, or the list keeps the version the
  // save was refused for.
  it("keeps the dialog open on a group changed meanwhile and reads the list again", async () => {
    vi.mocked(setRepoGroup).mockRejectedValue(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "repository group changed since it was read" }),
    );
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Actions for platform" }));
    await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: /Edit/ }));
    const dialog = within(await screen.findByRole("dialog", { name: "Edit platform" }));
    await user.click(dialog.getByRole("button", { name: "Save" }));
    expect(
      await dialog.findByText("platform changed since you opened it. Close this and open it again."),
    ).toBeInTheDocument();
    await waitFor(() => expect(vi.mocked(listRepoGroups)).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("dialog", { name: "Edit platform" })).toBeInTheDocument();
  });

  // Fails if the focus the row's menu held falls to the page when the read after the delete
  // takes the row away.
  it("deletes a group after a confirm, says so, reads the list again and focuses the heading", async () => {
    vi.mocked(deleteRepoGroup).mockResolvedValue({ repo_group: "platform", deleted: true, members: [] });
    vi.mocked(listRepoGroups)
      .mockResolvedValueOnce(GROUPS)
      .mockResolvedValueOnce(GROUPS.filter((g) => g.repo_group !== "platform"));
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Actions for platform" }));
    await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: /Delete/ }));
    expect(vi.mocked(confirmAction)).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Delete the group platform?", confirmLabel: "Delete group", danger: true }),
    );
    await waitFor(() => expect(vi.mocked(deleteRepoGroup)).toHaveBeenCalledWith("dev", "platform"));
    await waitFor(() => expect(vi.mocked(toast)).toHaveBeenCalledWith("Deleted platform", "ok"));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Actions for platform" })).toBeNull());
    expect(vi.mocked(listRepoGroups)).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("heading", { name: "Repository groups" })).toHaveFocus();
  });

  // Fails if the first group's create leaves the focus on the page: the dialog hands it back
  // to New group, which must still be there once the empty state goes.
  it("keeps the focus on New group once the first group is created", async () => {
    vi.mocked(listRepoGroups).mockResolvedValueOnce([]).mockResolvedValueOnce([GROUPS[1]]);
    vi.mocked(setRepoGroup).mockResolvedValue({ group: GROUPS[1], created: true, added: [], removed: [] });
    const user = userEvent.setup();
    renderPanel();
    expect(await screen.findByText(/No repository group yet\./)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "New group" }));
    const dialog = within(await screen.findByRole("dialog", { name: "New repository group" }));
    await user.type(dialog.getByRole("textbox", { name: "Name" }), "platform");
    await user.click(dialog.getByRole("checkbox", { name: "acme/app @ main" }));
    await user.click(dialog.getByRole("checkbox", { name: "acme/app @ dev" }));
    await user.click(dialog.getByRole("button", { name: "Create group" }));
    expect(await groupRow("platform")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "New group" })).toHaveFocus());
  });

  // Fails if a read after a write keeps the old rows without saying they are being read
  // again, or drops them when the read fails.
  it("keeps the groups on screen, marked busy, while a read after a write runs and when it fails", async () => {
    vi.mocked(deleteRepoGroup).mockResolvedValue({ repo_group: "platform", deleted: true, members: [] });
    let fail: (e: unknown) => void = () => {};
    vi.mocked(listRepoGroups)
      .mockResolvedValueOnce(GROUPS)
      .mockReturnValueOnce(
        new Promise((_, reject) => {
          fail = reject;
        }),
      );
    const user = userEvent.setup();
    renderPanel();
    await groupRow("checkout");
    const list = screen.getByRole("list", { name: "Repository groups" });
    expect(list).not.toHaveAttribute("aria-busy");
    await user.click(screen.getByRole("button", { name: "Actions for platform" }));
    await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: /Delete/ }));
    await waitFor(() => expect(list).toHaveAttribute("aria-busy", "true"));
    fail(new ApiError({ status: 503, code: "OVERLOADED", message: "busy" }));
    expect(
      await screen.findByText(/^Showing the last read; couldn't refresh the repository groups: /),
    ).toBeInTheDocument();
    expect(list).not.toHaveAttribute("aria-busy");
    expect(await groupRow("checkout")).toBeInTheDocument();
  });

  it("sends nothing when the delete is not confirmed", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Actions for platform" }));
    await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: /Delete/ }));
    await waitFor(() => expect(vi.mocked(confirmAction)).toHaveBeenCalled());
    expect(vi.mocked(deleteRepoGroup)).not.toHaveBeenCalled();
  });

  // Fails if Show more puts the focus on the first button of the row it adds, which for a
  // member the caller cannot read is its Join, not the group.
  it("puts the focus on the added group's menu after the last Show more", async () => {
    vi.mocked(listRepoGroups).mockResolvedValue([
      ...Array.from({ length: 10 }, (_, i) => group(`g${i}`)),
      group("ledger", { members: ["code-ledger", "code-app"], readable: false, unreadable: ["code-ledger"] }),
    ]);
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: "Show 1 more" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Actions for ledger" })).toHaveFocus());
  });

  it("keeps New group unavailable for a caller who maintains fewer than two branches", async () => {
    vi.mocked(listRepoGroups).mockResolvedValue([]);
    renderPanel(REPOS.map((r) => (r.namespace === "code-app-dev" ? { ...r, my_role: "viewer" as const } : r)));
    expect(await screen.findByText(/No repository group yet\./)).toBeInTheDocument();
    const button = screen.getByRole("button", { name: "New group" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription("A group needs two branches you maintain.");
  });

  it("says a server without the op does not serve groups, with no error", async () => {
    vi.mocked(listRepoGroups).mockRejectedValue(new ApiError({ status: 404, code: "NOT_FOUND" }));
    renderPanel();
    expect(await screen.findByText("This server does not serve repository groups yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "New group" })).toBeNull();
  });

  it("says a failed read failed, and Retry reads again", async () => {
    vi.mocked(listRepoGroups)
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", message: "busy" }))
      .mockResolvedValueOnce(GROUPS);
    const user = userEvent.setup();
    renderPanel();
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByText("Couldn't load repository groups")).toBeInTheDocument();
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await groupRow("platform")).toBeInTheDocument();
    expect(vi.mocked(listRepoGroups)).toHaveBeenCalledTimes(2);
  });
});

describe("on the Repositories page", () => {
  beforeEach(() => {
    invalidateShared();
    useStore.setState({ authed: true, identity: { org: "dev", namespace: "default", agent: "loom-ui" }, view: "code" });
    stubCodeFetch(() => REPOS);
  });
  afterEach(() => vi.unstubAllGlobals());

  // Fails if the section opens a join of its own rather than the page's dialog, which words
  // an open and a restricted branch apart.
  it("opens the page's join dialog for the member, with the verb its rule takes", async () => {
    const user = userEvent.setup();
    render(<CodeView />);
    await user.click(await screen.findByRole("button", { name: "Request access: acme/vault @ main" }));
    let dialog = within(await screen.findByRole("dialog", { name: "Join acme/vault @ main" }));
    expect(dialog.getByRole("button", { name: "Request access" })).toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Not now" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(screen.getByRole("button", { name: "Join: acme/ledger @ main" }));
    dialog = within(await screen.findByRole("dialog", { name: "Join acme/ledger @ main" }));
    expect(dialog.getByRole("button", { name: "Join" })).toBeInTheDocument();
  });

  // Fails if the groups keep the standing they were read with after a join: the member the
  // page now reads would stay listed as joined but not readable.
  it("reads the groups again once a join changes what the caller reads", async () => {
    let joined = false;
    stubCodeFetch(() =>
      joined
        ? REPOS.map((r) =>
            r.namespace === "code-ledger"
              ? { ...r, readable: true, my_status: "member" as const, my_role: "viewer" as const }
              : r,
          )
        : REPOS,
    );
    vi.mocked(listRepoGroups)
      .mockResolvedValueOnce(GROUPS)
      .mockResolvedValue(GROUPS.map((g) => (g.repo_group === "checkout" ? { ...g, unreadable: ["code-vault"] } : g)));
    const user = userEvent.setup();
    render(<CodeView />);
    await user.click(await screen.findByRole("button", { name: "Join: acme/ledger @ main" }));
    const dialog = within(await screen.findByRole("dialog", { name: "Join acme/ledger @ main" }));
    joined = true;
    await user.click(dialog.getByRole("button", { name: "Join" }));
    await waitFor(() => expect(vi.mocked(listRepoGroups)).toHaveBeenCalledTimes(2));
    const checkout = within(await groupRow("checkout"));
    await waitFor(() => expect(checkout.getByText("acme/ledger @ main").closest(".chip-filled")).not.toBeNull());
    expect(checkout.queryByText("joined, not readable")).toBeNull();
  });

  it("asks to maintain a chosen branch from the group dialog through the same join dialog", async () => {
    const user = userEvent.setup();
    render(<CodeView />);
    await user.click(await screen.findByRole("button", { name: "New group" }));
    const groupDialog = within(await screen.findByRole("dialog", { name: "New repository group" }));
    await user.click(groupDialog.getByRole("checkbox", { name: "acme/web @ main" }));
    await user.click(groupDialog.getByRole("button", { name: "Ask to maintain acme/web @ main" }));
    const join = within(await screen.findByRole("dialog", { name: "Join acme/web @ main" }));
    expect(join.getByRole("button", { name: "Request maintainer access" })).toBeInTheDocument();
  });

  it("is not drawn while the page lists no branch", async () => {
    stubCodeFetch(() => []);
    render(<CodeView />);
    expect(await screen.findByText("Index your first repository")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Repository groups" })).toBeNull();
    expect(vi.mocked(listRepoGroups)).not.toHaveBeenCalled();
  });
});
