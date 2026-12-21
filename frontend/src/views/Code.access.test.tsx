/**
 * The Access tab's request and reader rows: each time is the list's one time format, and a
 * page of waiting requests has no primary button per row (one primary per surface).
 */
import { cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { GrantEntry } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { AccessTab } from "./Code";

const grant = (subject: string, over: Partial<GrantEntry> = {}): GrantEntry => ({
  subject,
  role: "viewer",
  status: "active",
  granted_at: "2025-03-04 10:00:00",
  granted_by: "alice",
  ...over,
});

const listGrants = vi.fn();
const approveGrant = vi.fn();
const revokeGrant = vi.fn();
const removeCodeRepo = vi.fn();
const removeCodeRepoAll = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listGrants: (...a: unknown[]) => listGrants(...a),
    approveGrant: (...a: unknown[]) => approveGrant(...a),
    revokeGrant: (...a: unknown[]) => revokeGrant(...a),
    removeCodeRepo: (...a: unknown[]) => removeCodeRepo(...a),
    removeCodeRepoAll: (...a: unknown[]) => removeCodeRepoAll(...a),
    getNamespace: async () => ({ namespace: "code-app", join_policy: "approval" }),
    codeIndexStatus: async () => ({ org_readable: false }),
  };
});
const confirmAction = vi.fn(async (_opts: { message: string }) => true);
vi.mock("../components/ConfirmDialog", () => ({
  confirmAction: (opts: { message: string }) => confirmAction(opts),
}));

beforeEach(() => {
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"] } });
  listGrants.mockResolvedValue({
    rows: [
      grant("alice", { role: "admin" }),
      grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
      grant("carol", { status: "pending", pending_since: "2025-03-06 09:00:00" }),
    ],
  });
});
afterEach(() => {
  cleanup();
  removeCodeRepo.mockReset();
  removeCodeRepoAll.mockReset();
  confirmAction.mockClear();
});

describe("AccessTab rows", () => {
  it("draws a request's wait and a reader's grant time with ListTime", async () => {
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    const asked = waiting.querySelectorAll("time");
    expect([...asked].map((t) => t.getAttribute("dateTime"))).toEqual([
      "2025-03-05T09:00:00.000Z",
      "2025-03-06T09:00:00.000Z",
    ]);
    const readers = screen.getByRole("region", { name: "Readers" });
    const table = within(readers).getByRole("table", { name: "Readers" });
    const added = within(table).getByText(/by alice$/);
    expect(added.querySelector("time")).toHaveAttribute("dateTime", "2025-03-04T10:00:00.000Z");
  });

  // No waiting row has a primary Approve: a list of them would be a column of primaries.
  it("gives no waiting row a primary button", async () => {
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    const approves = within(waiting).getAllByRole("button", { name: /^Approve as/ });
    expect(approves).toHaveLength(2);
    for (const b of approves) expect(b.className).not.toMatch(/primary/);
    expect(within(waiting).getAllByRole("button", { name: "Decline" })[0].className).toMatch(/secondary/);
  });
});

describe("AccessTab's Retire for a maintainer", () => {
  it("retires an index the deployment config lists, saying an operator should remove its entry", async () => {
    removeCodeRepo.mockResolvedValue({
      repo: "acme/app",
      branch: "main",
      purged_tables: 3,
      erasure_id: "era-12345678",
      mirror_removed: false,
    });
    const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "config" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    const section = screen.getByRole("region", { name: "Retire" });
    expect(section).toHaveTextContent("The deployment config still lists this index");
    const retire = within(section).getByRole("button", { name: "Retire…" });
    expect(retire).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(retire);
    await vi.waitFor(() => expect(removeCodeRepo).toHaveBeenCalledWith("dev", "code-app"));
    expect(confirmAction.mock.calls[0][0].message).toContain("an operator should remove its entry there");
  });
});

describe("AccessTab's Retire where the page manages no repository", () => {
  it("is off for a configured index, and the repository's retirement is not offered", async () => {
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "config", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        selfService={false}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    const section = screen.getByRole("region", { name: "Retire" });
    expect(section).toHaveTextContent("An operator retires it by removing its entry");
    const retire = within(section).getByRole("button", { name: "Retire…" });
    expect(retire).toBeDisabled();
    fireEvent.click(retire);
    expect(screen.queryByRole("button", { name: "Retire every branch…" })).toBeNull();
    await new Promise((r) => setTimeout(r, 20));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(removeCodeRepo).not.toHaveBeenCalled();
  });
});

describe("AccessTab's Retire every branch", () => {
  it("retires the branches the caller maintains in one call, naming each in the confirmation", async () => {
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [{ namespace: "code-app-1-2" }, { namespace: "code-app" }],
      refused: [],
    });
    const onRetired = vi.fn();
    const row = (namespace: string, branch: string, my_role: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role }) as never;
    const repo = row("code-app", "main", "admin");
    const siblings = [repo, row("code-app-1-2", "1.2", "admin"), row("code-app-1-1", "1.1", "viewer")];
    render(
      <AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} siblings={siblings} onRetired={onRetired} />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() =>
      expect(removeCodeRepoAll).toHaveBeenCalledWith("dev", "code-app", "acme/app", ["code-app", "code-app-1-2"]),
    );
    const message = confirmAction.mock.calls[0][0].message;
    expect(message).toContain("code-app (main), code-app-1-2 (1.2).");
    expect(message).not.toContain("code-app-1-1");
    await vi.waitFor(() => expect(onRetired).toHaveBeenCalled());
  });

  it("stays on a branch the server refused to retire, and re-reads its siblings", async () => {
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [{ namespace: "code-app-1-2" }],
      refused: [{ namespace: "code-app", branch: "main", code: "REPO_NAMESPACE_SHARED", message: "" }],
    });
    const onRetired = vi.fn();
    const onChanged = vi.fn();
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "config", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        onRetired={onRetired}
        onChanged={onChanged}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onRetired).not.toHaveBeenCalled();
  });

  it("runs one retirement of a repository at a time, across leaving its page", async () => {
    let finish: (v: unknown) => void = () => {};
    removeCodeRepoAll.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    const page = () => (
      <AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} siblings={[repo, row("code-app-1-2", "1.2")]} />
    );
    const first = render(page());
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(removeCodeRepoAll).toHaveBeenCalledTimes(1));
    first.unmount();
    render(page());
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(removeCodeRepoAll).toHaveBeenCalledTimes(1);
    finish({ org: "dev", repo: "acme/app", removed: [], refused: [] });
  });

  it("leaves a branch retired and not erased, as one it erases", async () => {
    // The erasure did not start: the server answers every retired branch in `refused`.
    const notErased = (namespace: string, branch: string) => ({
      namespace,
      branch,
      code: "OVERLOADED",
      message: "retired, and not erased",
      retired: true,
    });
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [],
      refused: [notErased("code-app-1-2", "1.2"), notErased("code-app", "main")],
    });
    const onRetired = vi.fn();
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        onRetired={onRetired}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(onRetired).toHaveBeenCalled());
  });

  it("re-reads the siblings when only another branch was retired, erased or not", async () => {
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [],
      refused: [
        { namespace: "code-app-1-2", branch: "1.2", code: "INTERNAL_ERROR", message: "", retired: true },
        { namespace: "code-app", branch: "main", code: "GRANT_BUSY", message: "", retired: false },
      ],
    });
    const onRetired = vi.fn();
    const onChanged = vi.fn();
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        onRetired={onRetired}
        onChanged={onChanged}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onRetired).not.toHaveBeenCalled();
  });

  it("starts no branch's retirement while its repository's retirement runs", async () => {
    let finish: (v: unknown) => void = () => {};
    removeCodeRepoAll.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    const first = render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(removeCodeRepoAll).toHaveBeenCalledTimes(1));
    first.unmount();
    const other = row("code-app-1-2", "1.2");
    render(<AccessTab id={{ org: "dev", namespace: "code-app-1-2" }} repo={other} siblings={[repo, other]} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire…" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(removeCodeRepo).not.toHaveBeenCalled();
    finish({ org: "dev", repo: "acme/app", removed: [], refused: [] });
  });

  it("is not offered when the caller maintains this branch alone", async () => {
    const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "registry" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} siblings={[repo]} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.queryByRole("button", { name: "Retire every branch…" })).toBeNull();
  });
});

describe("AccessTab before whoami is read", () => {
  it("names no requirement while the caller is unknown, though the readers answered, and sends nothing", async () => {
    useStore.setState({ whoami: null });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.queryByText(/^Needs maintainer/)).toBeNull();
    const decline = within(waiting).getAllByRole("button", { name: "Decline" })[0];
    expect(decline).toHaveAccessibleDescription("Your role on this namespace is still loading.");
    for (const b of [
      decline,
      within(waiting).getByRole("button", { name: "Approve all" }),
      screen.getByRole("button", { name: "Remove alice" }),
    ])
      fireEvent.click(b);
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
    expect(revokeGrant).not.toHaveBeenCalled();
  });
});

describe("AccessTab for a reader who is no maintainer", () => {
  const line = "Needs maintainer on acme/app @ main. A maintainer of it can grant that.";
  const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "registry" } as never;

  it("shows every maintainer control unavailable, named by the repository, and sends nothing", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockResolvedValue({
      rows: [
        grant("alice", { role: "admin" }),
        grant("dave"),
        grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
        grant("carol", { status: "pending", pending_since: "2025-03-06 09:00:00" }),
      ],
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.getByTestId("access-locked")).toHaveTextContent(line);
    expect(screen.getByLabelText("Join rule")).toHaveAccessibleDescription(line);
    const unavailable = (b: HTMLElement) => {
      expect(b).toHaveAttribute("aria-disabled", "true");
      expect(b).toHaveAccessibleDescription(line);
    };
    unavailable(within(waiting).getByRole("button", { name: "Approve all" }));
    for (const b of within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ })) unavailable(b);
    unavailable(screen.getByRole("button", { name: "Remove alice" }));
    unavailable(within(screen.getByRole("form", { name: "Add a reader" })).getByRole("button", { name: "Add" }));
    unavailable(screen.getByRole("button", { name: "Description & more" }));
    unavailable(screen.getByRole("button", { name: "Retire…" }));
    expect(screen.queryByRole("button", { name: "Remove dave" })).toBeNull();
    const field = screen.getByLabelText("Login handle or email of the reader to add");
    expect(field).toBeDisabled();
    // The members dialog's help, shared.
    expect(field).toHaveAccessibleDescription(/^A login handle is the name a person signs in with/);
    for (const b of [
      screen.getByRole("button", { name: "Description & more" }),
      within(screen.getByRole("form", { name: "Add a reader" })).getByRole("button", { name: "Add" }),
      within(waiting).getByRole("button", { name: "Approve all" }),
      ...within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ }),
      screen.getByRole("button", { name: "Remove alice" }),
      screen.getByRole("button", { name: "Retire…" }),
    ])
      fireEvent.click(b);
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
    expect(revokeGrant).not.toHaveBeenCalled();
    expect(removeCodeRepo).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("AccessTab's reasons for an unread or a scoped caller", () => {
  const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "registry" } as never;

  it("says the access could not be checked when the readers cannot be read", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockRejectedValue(new Error("down"));
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const line = "Couldn't check your access to acme/app @ main.";
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(line);
    expect(screen.getByLabelText("Join rule")).toHaveAccessibleDescription(line);
    for (const name of ["Description & more", "Retire…"])
      expect(screen.getByRole("button", { name })).toHaveAccessibleDescription(line);
    fireEvent.click(screen.getByRole("button", { name: "Retire…" }));
    expect(removeCodeRepo).not.toHaveBeenCalled();
  });

  it("names the maintainer role when the readers read refuses the caller, who is then no reader", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(/^Needs maintainer on acme\/app @ main\./);
    fireEvent.click(screen.getByRole("button", { name: "Retire…" }));
    expect(removeCodeRepo).not.toHaveBeenCalled();
  });

  it("on a restricted repository, says a refused readers read could not check the access", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    const restricted = { ...(repo as object), classification: "restricted" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "Couldn't check your access to acme/app @ main.",
    );
  });

  it.each([
    [
      "a maintainer whose token claims below admin",
      { roles: ["VIEWER"], namespaces: ["code-app"] },
      "admin",
      "To change its access, your token must carry an admin claim.",
    ],
    [
      "an admin claim over `*` with no direct grant",
      { roles: ["ADMIN"], namespaces: ["*"] },
      null,
      "To change its access, your token must name code-app, and you need a direct maintainer grant on acme/app @ main.",
    ],
  ])(
    "on a restricted repository, keeps %s from every maintainer write, and sends nothing",
    async (_l, token, own, line) => {
      useStore.setState({
        whoami: { authenticated: true, subject: "dave", org: "dev", ...token },
        myNamespaces: own
          ? [
              {
                namespace: "code-app",
                role: own,
                status: "active",
                visibility: "private",
                description: "",
                joined_at: null,
                is_new: false,
              } as never,
            ]
          : [],
      });
      listGrants.mockResolvedValue({
        rows: [
          grant("dave", { role: "admin" }),
          grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
        ],
      });
      const restricted = { ...(repo as object), classification: "restricted" } as never;
      render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
      expect(await screen.findByTestId("access-locked")).toHaveTextContent(line);
      const approve = screen.getAllByRole("button", { name: /^Approve as/ })[0];
      const retire = screen.getByRole("button", { name: "Retire…" });
      for (const b of [approve, retire]) {
        expect(b).toHaveAttribute("aria-disabled", "true");
        fireEvent.click(b);
      }
      await new Promise((r) => setTimeout(r, 20));
      expect(approveGrant).not.toHaveBeenCalled();
      expect(removeCodeRepo).not.toHaveBeenCalled();
      useStore.setState({ myNamespaces: null });
    },
  );

  it("on a restricted repository, says what its gate lacks when the readers read is refused", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"], namespaces: ["*"] },
      myNamespaces: [],
    });
    listGrants.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    const restricted = { ...(repo as object), classification: "restricted" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "To change its access, your token must name code-app and carry an admin claim, and you need a direct maintainer grant on acme/app @ main.",
    );
    useStore.setState({ myNamespaces: null });
  });

  it("says the server decides for a scoped token with no grant row", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "dave", org: "dev", roles: [], namespaces: ["code-app"] },
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "The server decides this token's access to acme/app @ main; it does not show here.",
    );
  });

  it("keeps a maintainer's controls shut for a delegated token that acts as a reader there", async () => {
    // alice maintains the repository (the readers list); this token acts within a reader's grant.
    useStore.setState({
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"], delegated: true },
      myNamespaces: [{ namespace: "code-app", role: "admin", status: "active", token_role: "viewer" }] as never,
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "Needs maintainer on acme/app @ main. This token acts as reader there: its own role, and any grant it acts within there, limit it.",
    );
    useStore.setState({ myNamespaces: null });
  });

  it("shows a reader Reader instead on a pending maintainer request, unavailable, and sends nothing", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockResolvedValue({
      rows: [
        grant("alice", { role: "admin" }),
        grant("dave"),
        grant("erin", { status: "pending", role: "admin", pending_since: "2025-03-05 09:00:00" }),
      ],
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const instead = await screen.findByRole("button", { name: "Reader instead" });
    expect(instead).toHaveAttribute("aria-disabled", "true");
    expect(instead).toHaveAccessibleDescription(
      "Needs maintainer on acme/app @ main. A maintainer of it can grant that.",
    );
    fireEvent.click(instead);
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
  });
});
