/** Who reads a namespace through the SQL views, on one line: `none`, or the count of SQL
 *  users and their views; opened, the server's statement and a row for each grant. An
 *  administrator reads it in the namespace's settings, with the users' names; any other
 *  member opens it from the namespace row's menu, with no names. Views that were not read,
 *  a restricted namespace and a failed read are said in words. A server that does not
 *  serve the operation shows no line in the settings, and the row menu's dialog says so. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, render, screen, within } from "../test/rtl";
import { SqlAccessDialog, SqlAccessLine } from "./SqlAccessLine";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { Browse } from "../views/Browse";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import type { BrowseEntry, MyNamespaceEntry, NamespaceInfo } from "../api";
import type { SqlAccess, SqlAccessGrant } from "../api/sqlAccess";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const NS = "alice-home";
const WAIT = { timeout: 5000 };

const info: NamespaceInfo = {
  namespace: NS,
  owner_email: "alice@example.com",
  description: "",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  requires_approval: false,
  created_at: "",
  updated_at: "",
};

const grant = (user: string | null, views: string[] | null, scope: SqlAccessGrant["scope"] = "namespace") => ({
  user,
  views,
  scope,
  updated_at: "2026-01-02T03:04:05Z",
});

const answerOf = (grants: SqlAccessGrant[], statement: string, more: Partial<SqlAccess> = {}): SqlAccess => ({
  grants,
  total: grants.length,
  truncated: false,
  views_unread: false,
  restricted: false,
  restricted_in_configuration_only: false,
  statement,
  ...more,
});

const NONE = answerOf([], "No SQL user is granted this namespace.");
const ONE = answerOf([grant("lead", ["runs"])], "1 SQL user is granted this namespace and reads it through runs.");
const THREE = answerOf(
  [grant("bi", ["memories", "runs"], "organization"), grant("lead", ["runs"]), grant("ops", ["runs"], "deployment")],
  "3 SQL users are granted this namespace and read it through memories, runs.",
);
/** `answer` as the server gives it to a caller who does not administer the namespace. */
const unnamed = (answer: SqlAccess): SqlAccess => ({
  ...answer,
  grants: answer.grants.map((g) => ({ ...g, user: null })),
});

// The line runs on the real client over a fake `fetch`. `served` is what the operation
// answers: "absent" answers as a server without it, "down" as one that gave no answer.
let served: SqlAccess | "absent" | "down";
const fetchMock = vi.fn(async (path: string) => {
  const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });
  if (path === "/v1/namespace.get") return answer({ found: true, ...info });
  if (path !== "/v1/insights.sql_access")
    // The other reads of the dialog and the page, refused: their panels show nothing.
    return answer({ detail: { code: "AUTH_INSUFFICIENT", message: "refused" } }, 403);
  if (served === "absent") return answer({ detail: { code: "NOT_FOUND", message: "unknown operation" } }, 404);
  if (served === "down")
    return answer({ detail: { code: "BACKEND_UNAVAILABLE", message: "ClickHouse did not answer" } }, 503);
  return answer(served);
});
const reads = () => fetchMock.mock.calls.filter(([path]) => path === "/v1/insights.sql_access").length;

const browse: BrowseEntry[] = [
  { namespace: NS, description: "", kind: "memory", owner_email: "", member_count: 2, created_at: "" },
];
const row = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: NS,
  role,
  status: "active",
  visibility: "public",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
});
const mine = vi.hoisted(() => ({ rows: [] as unknown[] }));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  browseNamespaces: vi.fn(async () => browse),
}));
vi.mock("../lib/sharedReads", () => ({
  sharedMine: () => Promise.resolve(mine.rows),
  invalidateShared: () => {},
}));

// A read is several promise turns: a task later, every one of them has run.
const settle = () => act(async () => new Promise<void>((resolve) => setTimeout(resolve, 0)));

function signIn(role: MyNamespaceEntry["role"]) {
  mine.rows = [row(role)];
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "me@example.com", org: "acme", roles: ["USER"] },
    identity: { org: "acme", namespace: NS, agent: "loom-ui" },
    myNamespaces: [row(role)],
    view: "browse",
  });
}

async function line(answers: typeof served, role: MyNamespaceEntry["role"] = "viewer") {
  served = answers;
  signIn(role);
  const view = render(<SqlAccessLine org="acme" namespace={NS} />);
  await settle();
  return view;
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("SQL read access", () => {
  it("shows the count and the views", async () => {
    const none = await line(NONE);
    expect(screen.getByText("SQL read access: none")).toBeInTheDocument();
    // Nothing to open for a namespace nobody is granted.
    expect(none.container.querySelector("details")).toBeNull();
    none.unmount();

    const one = await line(unnamed(ONE));
    expect(screen.getByText("SQL read access: 1 SQL user (runs)")).toBeInTheDocument();
    one.unmount();

    const three = await line(unnamed(THREE));
    const summary = screen.getByText("SQL read access: 3 SQL users (memories, runs)");
    const details = summary.closest("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    await userEvent.click(summary);
    expect(details.open).toBe(true);
    // Opened: the server's statement, a row for each grant, and how grants are made.
    expect(within(details).getByText(THREE.statement)).toBeInTheDocument();
    const rows = within(details).getAllByRole("row").slice(1);
    expect(rows.map((r) => within(r).getAllByRole("cell")[0]?.textContent)).toEqual(["memories, runs", "runs", "runs"]);
    expect(rows.map((r) => within(r).getAllByRole("cell")[1]?.textContent)).toEqual([
      "Every namespace of the organization",
      "This namespace, by name",
      "The whole deployment",
    ]);
    expect(within(rows[0] as HTMLElement).getByText(/Jan 2, 2026, 03:04 UTC/)).toBeInTheDocument();
    expect(details).toHaveTextContent("An operator grants and revokes SQL access with loom sql-access.");
    expect(await axeViolations(three.container)).toEqual([]);
  });

  it("shows names in the settings dialog of an administrator", async () => {
    served = ONE;
    signIn("admin");
    render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="acme" namespace={NS} />);
    await settle();
    const dialog = await screen.findByRole("dialog", { name: `Settings · ${NS}` }, WAIT);
    const summary = await within(dialog).findByText("SQL read access: 1 SQL user (runs)", undefined, WAIT);
    await userEvent.click(summary);
    const table = within(dialog).getByRole("table", { name: `SQL users granted ${NS}` });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["SQL user", "Views", "Covers", "Last changed"]);
    expect(within(table).getByRole("cell", { name: "lead" })).toBeInTheDocument();
    // Read-only: the line offers nothing to press.
    expect(within(summary.closest("details") as HTMLElement).queryByRole("button")).toBeNull();
  });

  it("opens read-only from a member's row menu with no names", async () => {
    served = unnamed(ONE);
    signIn("viewer");
    render(<Browse />);
    await userEvent.click(await screen.findByRole("button", { name: `Actions for ${NS}` }, WAIT));
    const menu = await screen.findByRole("menu", undefined, WAIT);
    expect(within(menu).queryByRole("menuitem", { name: "Settings" })).toBeNull();
    await userEvent.click(within(menu).getByRole("menuitem", { name: "SQL read access" }));
    const dialog = await screen.findByRole("dialog", { name: `SQL read access · ${NS}` }, WAIT);
    await settle();
    // Opened from the start, with the grant's views and no column of names.
    const summary = within(dialog).getByText("SQL read access: 1 SQL user (runs)");
    expect((summary.closest("details") as HTMLDetailsElement).open).toBe(true);
    const table = within(dialog).getByRole("table");
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["Views", "Covers", "Last changed"]);
    expect(dialog).not.toHaveTextContent("lead");
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(
      within(dialog)
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label")),
    ).toEqual(["Close"]);
  });

  it("offers an administrator's row no menu item: the line is in its settings", async () => {
    served = ONE;
    signIn("admin");
    render(<Browse />);
    // The namespace is listed where the caller manages it and where it is browsed.
    const triggers = await screen.findAllByRole("button", { name: `Actions for ${NS}` }, WAIT);
    await userEvent.click(triggers[0] as HTMLElement);
    const menu = await screen.findByRole("menu", undefined, WAIT);
    expect(within(menu).getByRole("menuitem", { name: "Settings" })).toBeInTheDocument();
    expect(within(menu).queryByRole("menuitem", { name: "SQL read access" })).toBeNull();
  });

  it("says when views were not read, when the namespace is restricted and when the read failed", async () => {
    const unreadStatement = "2 SQL users are granted this namespace; their views could not be read.";
    const unread = await line(
      answerOf([grant(null, null), grant(null, null, "organization")], unreadStatement, { views_unread: true }),
    );
    const summary = screen.getByText(`SQL read access: ${unreadStatement}`);
    await userEvent.click(summary);
    const details = summary.closest("details") as HTMLElement;
    // Never an empty list for views that were not read, and the statement is said once.
    expect(within(details).getAllByRole("cell", { name: "Not read" })).toHaveLength(2);
    expect(within(details).getAllByText(unreadStatement, { exact: false })).toHaveLength(1);
    unread.unmount();

    const restrictedStatement = "This namespace is restricted: the SQL views leave it out, so no SQL user reads it.";
    const restricted = await line(answerOf([], restrictedStatement, { restricted: true }));
    expect(screen.getByText(`SQL read access: ${restrictedStatement}`)).toBeInTheDocument();
    restricted.unmount();

    const configured =
      "1 SQL user is granted this namespace and reads it through runs. The server's repository configuration restricts this namespace, and the SQL views still serve it.";
    const inConfiguration = await line(
      answerOf([grant(null, ["runs"])], configured, { restricted_in_configuration_only: true }),
    );
    expect(screen.getByText(`SQL read access: ${configured}`)).toBeInTheDocument();
    inConfiguration.unmount();

    const idle = "1 SQL user is granted this namespace and holds no view, so it reads nothing.";
    const holdsNothing = await line(answerOf([grant(null, [])], idle));
    await userEvent.click(screen.getByText(`SQL read access: ${idle}`));
    expect(screen.getByRole("cell", { name: "None" })).toBeInTheDocument();
    holdsNothing.unmount();

    await line("down");
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("SQL read access could not be read.");
    expect(alert).toHaveTextContent("ClickHouse did not answer");
    expect(screen.queryByText(/SQL read access: none/)).toBeNull();
  });

  it("shows no line for a server that does not know the op", async () => {
    const view = await line("absent");
    expect(reads()).toBe(1);
    expect(view.container).toBeEmptyDOMElement();
    view.unmount();

    // In a dialog of its own the line is the whole body, so it says why there is none.
    render(<SqlAccessDialog org="acme" namespace={NS} onOpenChange={() => undefined} />);
    await settle();
    const dialog = await screen.findByRole("dialog", { name: `SQL read access · ${NS}` }, WAIT);
    expect(within(dialog).getByText("This server does not report SQL read access.")).toBeInTheDocument();
  });

  it("sends no read for a caller with no known role on the namespace", async () => {
    served = ONE;
    mine.rows = [];
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "me@example.com", org: "acme", roles: ["USER"] },
      identity: { org: "acme", namespace: NS, agent: "loom-ui" },
      myNamespaces: [],
    });
    const view = render(<SqlAccessLine org="acme" namespace={NS} />);
    await settle();
    expect(reads()).toBe(0);
    expect(view.container).toBeEmptyDOMElement();
  });
});
