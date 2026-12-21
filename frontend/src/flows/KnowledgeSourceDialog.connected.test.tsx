import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { axeViolations, unlabeledControls } from "../test/axe";
import { listConnections } from "../api/connections";
import { addKnowledgeSource, parseKnowledgeSourceLinks } from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { sourceAddBody } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { AddSourceDialog } from "./KnowledgeSourceDialog";

vi.mock("../api/connections", async (load) => ({
  ...(await load<typeof import("../api/connections")>()),
  listConnections: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
}));

const LINK = "https://drive.google.com/file/d/selected-file/view";
const OTHER = "https://docs.google.com/document/d/selected-doc/edit";
const NS = { org: "acme", namespace: "col-team" };
/** The place the dialog adds to: a collection, which the copy never calls a namespace. */
const PLACE = { ...NS, label: "Team library", noun: "collection" as const };
const connections = (connected = true, available = true, stored = connected) => ({
  connections: [
    {
      kind: "gdrive" as const,
      connected,
      stored,
      connect_available: available,
      account_email: connected ? "reader@example.com" : null,
      scopes: [],
      connect_url: "",
    },
    {
      kind: "notion" as const,
      connected: true,
      connect_available: true,
      account_email: null,
      scopes: [],
      connect_url: "",
    },
    {
      kind: "linear" as const,
      connected: true,
      connect_available: true,
      account_email: null,
      scopes: [],
      connect_url: "",
    },
  ],
});
const result = (dry_run = true) => ({
  name: "selected",
  kind: "gdrive",
  namespace: NS.namespace,
  config: {},
  probe: { documents: 0, more: false, sample: [], checked: 2, sampled: false },
  dry_run,
  // A connected shared-folder source of single files, as the server states its rule.
  access_rule: {
    reader_policy: "source_permission_checked",
    reason: "",
    stores_copy: true,
    later_matches: false,
    limits: ["groups_not_expanded", "link_shares_not_read"],
  },
});
const parsedLinks = (links: string[]) => ({
  links: links.map((link) => {
    const kind = link.includes("notion.so") ? "notion" : link.includes("linear.app") ? "linear" : "gdrive";
    return {
      link,
      kind,
      item: { type: kind === "notion" ? "page" : kind === "linear" ? "project" : "file", id: "selected-item" },
      unreadable: "",
    };
  }),
});

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "reader", org: NS.org, roles: ["writer"] },
  });
  vi.mocked(listConnections).mockResolvedValue(connections());
  vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _form, dry) => result(dry));
  vi.mocked(parseKnowledgeSourceLinks).mockImplementation(async (_id, links) => parsedLinks(links));
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, identity: null, authed: false, sessionExpired: false });
});

function open(onAdded = vi.fn()) {
  render(<AddSourceDialog open onOpenChange={() => {}} {...PLACE} allowShared={false} onAdded={onAdded} />);
  return onAdded;
}
async function fill() {
  await screen.findByText("Using reader@example.com.");
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "selected" } });
  fireEvent.input(screen.getByLabelText(/^Content links/), { target: { value: `${LINK}\n${OTHER}` } });
  expect(screen.getByLabelText(/^Content links/)).toHaveValue(`${LINK}\n${OTHER}`);
  expect(screen.queryByRole("list", { name: "Before checking" })?.textContent ?? "").toBe("");
  await waitFor(() => expect(screen.getByRole("button", { name: "Check" })).toBeEnabled());
}
async function check() {
  await waitFor(() => expect(screen.getByRole("button", { name: "Check" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Check" }));
  await screen.findByText(/Access checked for 2 items/);
}

describe("connected account to document source", () => {
  it("checks the exact selection before Add and sends no credential or unselected config", async () => {
    const added = open();
    await fill();
    expect(screen.queryByLabelText(/Service account key/)).toBeNull();
    expect(screen.getByText("Team library")).toBeVisible();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    await check();
    expect(parseKnowledgeSourceLinks).toHaveBeenCalledWith(NS, [LINK, OTHER], { signal: expect.any(AbortSignal) });
    expect(within(screen.getByRole("region", { name: "Content link preview" })).getAllByRole("listitem")).toHaveLength(
      2,
    );
    expect(
      screen.getByText("This preview identifies content. It does not check access or import documents."),
    ).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Add source" }));
    // The provider's permissions decide who reads the copies: not shared with the whole place.
    await waitFor(() => expect(added).toHaveBeenCalledWith("selected", undefined, false, true));
    const bodies = vi
      .mocked(addKnowledgeSource)
      .mock.calls.map(([id, form, dry]) => sourceAddBody(id.org, id.namespace, form, dry));
    expect(bodies).toEqual(
      [true, false].map((dry_run) => ({
        ...NS,
        name: "selected",
        kind: "gdrive",
        links: [LINK, OTHER],
        include: ["docs", "slides", "pdf", "pptx"],
        credential_mode: "connected",
        dry_run,
      })),
    );
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("keeps the draft on a refused check and invalidates a passed check after content or account refresh", async () => {
    open();
    await fill();
    vi.mocked(addKnowledgeSource).mockRejectedValueOnce(
      new ApiError({
        status: 400,
        code: "SOURCE_UNREACHABLE",
        message: "Share the selected file with your connected account.",
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Share the selected file");
    expect(screen.getByLabelText(/^Content links/)).toHaveValue(`${LINK}\n${OTHER}`);
    await check();
    fireEvent.input(screen.getByLabelText(/^Content links/), { target: { value: LINK } });
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(screen.queryByRole("region", { name: "Content link preview" })).toBeNull();
    await check();
    await userEvent.click(screen.getByRole("button", { name: "Refresh account" }));
    await screen.findByText("Using reader@example.com.");
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(screen.getByLabelText(/^Content links/)).toHaveValue(LINK);
  });

  it("keeps selected links when link resolution fails, and retries preview before checking access", async () => {
    open();
    await fill();
    vi.mocked(parseKnowledgeSourceLinks).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "The link preview is unavailable." }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The link preview is unavailable.");
    expect(screen.getByLabelText(/^Content links/)).toHaveValue(`${LINK}\n${OTHER}`);
    expect(addKnowledgeSource).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    await check();
    expect(parseKnowledgeSourceLinks).toHaveBeenCalledTimes(2);
    expect(addKnowledgeSource).toHaveBeenCalledTimes(1);
  });

  it.each(["unreadable", "different-provider"])(
    "shows each link and blocks access Check for %s content",
    async (problem) => {
      open();
      await fill();
      const preview = parsedLinks([LINK, OTHER]);
      preview.links[1] =
        problem === "unreadable"
          ? { link: OTHER, kind: "", item: { type: "", id: "" }, unreadable: "This file type is not supported." }
          : { link: OTHER, kind: "notion", item: { type: "page", id: "selected-page" }, unreadable: "" };
      vi.mocked(parseKnowledgeSourceLinks).mockResolvedValueOnce(preview);
      fireEvent.click(screen.getByRole("button", { name: "Check" }));
      expect(await screen.findByRole("alert")).toHaveTextContent(
        problem === "unreadable" ? "This file type is not supported." : "This is Notion content.",
      );
      const rows = within(screen.getByRole("region", { name: "Content link preview" })).getAllByRole("listitem");
      expect(rows).toHaveLength(2);
      expect(rows[0]).toHaveTextContent(LINK);
      expect(rows[1]).toHaveTextContent(OTHER);
      expect(rows[1]).toHaveTextContent(
        problem === "unreadable" ? "This file type is not supported." : "This is Notion content.",
      );
      expect(screen.getByLabelText(/^Content links/)).toHaveValue(`${LINK}\n${OTHER}`);
      expect(addKnowledgeSource).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    },
  );

  it.each(["missing", "reordered"])("does not check access for a %s preview result", async (problem) => {
    open();
    await fill();
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValueOnce(
      parsedLinks(problem === "missing" ? [LINK] : [OTHER, LINK]),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The link preview did not match your selection");
    expect(addKnowledgeSource).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Content link preview" })).toBeNull();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  it("drops a late link preview after the signed-in principal changes", async () => {
    let resolve!: (value: ReturnType<typeof parsedLinks>) => void;
    vi.mocked(parseKnowledgeSourceLinks).mockImplementationOnce(
      () =>
        new Promise((yes) => {
          resolve = yes;
        }),
    );
    open();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(parseKnowledgeSourceLinks).toHaveBeenCalledTimes(1));
    act(() => useStore.setState({ whoami: { authenticated: true, subject: "other", org: NS.org, roles: ["writer"] } }));
    await act(async () => resolve(parsedLinks([LINK, OTHER])));
    expect(screen.queryByRole("region", { name: "Content link preview" })).toBeNull();
    expect(screen.getByLabelText(/^Content links/)).toHaveValue("");
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  it("does not reuse a late preview after the account changes during the check", async () => {
    let resolve!: (value: ReturnType<typeof parsedLinks>) => void;
    vi.mocked(parseKnowledgeSourceLinks).mockImplementationOnce(
      () =>
        new Promise((yes) => {
          resolve = yes;
        }),
    );
    open();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(parseKnowledgeSourceLinks).toHaveBeenCalledTimes(1));
    const other = connections();
    other.connections[0].account_email = "other@example.com";
    vi.mocked(listConnections).mockResolvedValue(other);
    fireEvent(window, new Event("focus"));
    await screen.findByText("Using other@example.com.");
    await act(async () => resolve(parsedLinks([LINK, OTHER])));
    expect(screen.queryByRole("region", { name: "Content link preview" })).toBeNull();
    expect(screen.getByText("The account or form changed since the check: check again.")).toBeVisible();
    expect(screen.getByLabelText(/^Content links/)).toHaveValue(`${LINK}\n${OTHER}`);
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  it("keeps a check across a window focus that finds the same account", async () => {
    open();
    await fill();
    await check();
    fireEvent(window, new Event("focus"));
    await waitFor(() => expect(listConnections).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(screen.getByText(/Access checked for 2 items/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
  });

  it("drops a check when a window focus cannot read the account", async () => {
    open();
    await fill();
    await check();
    vi.mocked(listConnections).mockRejectedValue(new Error("connection list unavailable"));
    fireEvent(window, new Event("focus"));
    expect(await screen.findByText("Your account could not be confirmed: refresh it, then check again.")).toBeVisible();
    expect(screen.getByRole("link", { name: /^Manage Google Drive connection/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  it("asks to come back to this tab only while the account is not connected", async () => {
    open();
    await screen.findByText("Using reader@example.com.");
    expect(screen.queryByText(/After connecting, return to this tab/)).not.toBeInTheDocument();
  });

  it("says the session ended, keeps the draft and offers no Add until sign-in", async () => {
    open();
    await fill();
    await check();
    act(() => useStore.setState({ sessionExpired: true }));
    expect(
      await screen.findByText("Your session ended: sign in again to choose your connected account."),
    ).toBeVisible();
    expect(screen.getByText("Your session ended: sign in again, then check again.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Refresh account" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(screen.getByLabelText(/^Name/)).toHaveValue("selected");
  });

  it("keeps the dialog open while an Add is pending, then reports the stored source", async () => {
    let resolve!: (value: ReturnType<typeof result>) => void;
    const onOpenChange = vi.fn();
    const onAdded = vi.fn();
    render(<AddSourceDialog open onOpenChange={onOpenChange} {...PLACE} allowShared={false} onAdded={onAdded} />);
    await fill();
    await check();
    vi.mocked(addKnowledgeSource).mockImplementationOnce(
      () =>
        new Promise((yes) => {
          resolve = yes;
        }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled());
    await userEvent.keyboard("{Escape}");
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    await act(async () => resolve(result(false)));
    expect(onAdded).toHaveBeenCalledWith("selected", undefined, false, true);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("drops a check when a window focus finds another account", async () => {
    open();
    await fill();
    await check();
    const other = connections();
    other.connections[0].account_email = "other@example.com";
    vi.mocked(listConnections).mockResolvedValue(other);
    fireEvent(window, new Event("focus"));
    await screen.findByText("Using other@example.com.");
    expect(screen.getByText("The account or form changed since the check: check again.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  it.each([
    ["Notion", "notion", "https://www.notion.so/Selected-1234567890abcdef1234567890abcdef"],
    ["Linear", "linear", "https://linear.app/team/project/selected-project"],
  ] as const)("uses the caller's %s account and only the selected links", async (label, kind, link) => {
    open();
    await screen.findByText("Using reader@example.com.");
    await userEvent.click(screen.getByRole("radio", { name: label }));
    await screen.findByText(`Using your ${label} account.`);
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "selected" } });
    fireEvent.input(screen.getByLabelText(/^Content links/), { target: { value: link } });
    await check();
    const [id, form, dry] = vi.mocked(addKnowledgeSource).mock.calls[0];
    expect(sourceAddBody(id.org, id.namespace, form, dry)).toEqual({
      ...NS,
      name: "selected",
      kind,
      links: [link],
      credential_mode: "connected",
      dry_run: true,
    });
  });

  it("clears a shared credential draft when administration is removed while the dialog is open", async () => {
    const props = { open: true, onOpenChange: vi.fn(), ...PLACE, onAdded: vi.fn() };
    const { rerender } = render(<AddSourceDialog {...props} allowShared />);
    await screen.findByText("Using reader@example.com.");
    await userEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: "private-shared-key" } });
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "old-admin-draft" } });
    rerender(<AddSourceDialog {...props} allowShared={false} />);
    expect(screen.queryByLabelText(/^Service account key/)).toBeNull();
    expect(screen.getByLabelText(/^Name/)).toHaveValue("");
    expect(screen.getByRole("radio", { name: "My connected account" })).toBeChecked();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  it("clears a typed shared credential when the account is switched", async () => {
    render(<AddSourceDialog open onOpenChange={() => {}} {...PLACE} allowShared onAdded={vi.fn()} />);
    await screen.findByText("Using reader@example.com.");
    await userEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: "private-shared-key" } });
    await userEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    await userEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    // The key belonged to the shared account mode: switching away dropped it.
    expect(screen.getByLabelText(/^Service account key/)).toHaveValue("");
  });

  it("says at the account choice that Check states who reads", async () => {
    const depends = "Who can read the copies depends on the provider and on this account. Check states it.";
    const shared =
      "Everyone who can see this collection can read the copies. The provider's permissions are not checked.";
    render(<AddSourceDialog open onOpenChange={() => {}} {...PLACE} allowShared onAdded={vi.fn()} />);
    await screen.findByText("Using reader@example.com.");
    expect(screen.getByText(depends)).toBeVisible();
    expect(screen.queryByText(shared)).toBeNull();
    // The dialog states no access sentence of its own, for either account.
    const gone = [/readers whose access Loom can verify/, /read this destination/, /permissions are not mirrored/];
    for (const old of gone) expect(screen.queryByText(old)).toBeNull();
    await userEvent.click(screen.getByRole("radio", { name: "Shared credential" }));
    expect(screen.getByText(shared)).toBeVisible();
    expect(screen.queryByText(depends)).toBeNull();
    for (const old of gone) expect(screen.queryByText(old)).toBeNull();

    // Check then states the rule, in the words of the place the source is added to.
    await userEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    await fill();
    await check();
    const review = screen.getByText(/Access checked for 2 items/).closest('[role="status"]');
    expect([...(review?.querySelectorAll("p") ?? [])].slice(1).map((line) => line.textContent)).toEqual([
      "Someone reads a copy only if they can see this collection and the provider's permissions, as Loom last listed them, also admit them.",
      "A file shared only with a group is shown to no one through that group.",
      "A file shared only by link is shown to no one through the link.",
      "Only the files selected are imported.",
    ]);
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
  });

  it("keeps keyboard focus on Refresh account during its own read", async () => {
    open();
    await screen.findByText("Using reader@example.com.");
    let resolve!: (value: ReturnType<typeof connections>) => void;
    vi.mocked(listConnections).mockImplementationOnce(
      () =>
        new Promise((yes) => {
          resolve = yes;
        }),
    );
    const refresh = screen.getByRole("button", { name: "Refresh account" });
    await userEvent.click(refresh);
    expect(refresh).toHaveFocus();
    expect(refresh).toHaveAttribute("aria-busy", "true");
    // A connected account under refresh says nothing about connecting.
    expect(screen.queryByText(/After connecting, return to this tab/)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Connect Google Drive/ })).not.toBeInTheDocument();
    await userEvent.click(refresh);
    expect(listConnections).toHaveBeenCalledTimes(2);
    await act(async () => resolve(connections()));
    expect(refresh).toHaveFocus();
    expect(refresh).not.toHaveAttribute("aria-busy");
  });

  it("says a stored connection the server cannot use needs reconnecting", async () => {
    vi.mocked(listConnections).mockResolvedValue(connections(false, true, true));
    open();
    expect(
      await screen.findByText(
        "Your Google Drive connection is stored but cannot be used now: reconnect it to continue.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("link", { name: /^Manage Google Drive connection/ })).toBeInTheDocument();
    expect(screen.queryByText(/After connecting, return to this tab/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
  });

  it("shows an actionable operator requirement without asking for OAuth app secrets", async () => {
    vi.mocked(listConnections).mockResolvedValue(connections(false, false));
    open();
    expect(await screen.findByText(/An operator must configure Google Drive/)).toBeVisible();
    expect(screen.queryByRole("link", { name: /Connect Google Drive/ })).toBeNull();
    expect(screen.queryByText(/After connecting, return to this tab/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    expect(document.querySelector('input[type="password"]')).toBeNull();
  });

  it("opens account management separately and keeps private content out of history and storage", async () => {
    vi.mocked(listConnections).mockResolvedValue(connections(false));
    open();
    const link = await screen.findByRole("link", { name: /Connect Google Drive/ });
    expect(screen.getByText("After connecting, return to this tab. Your source details stay here.")).toBeVisible();
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(link).toHaveAttribute("href", "/settings/connected-accounts?kind=gdrive");
    fireEvent.input(screen.getByLabelText(/^Content links/), { target: { value: LINK } });
    expect(`${location.href}${JSON.stringify(localStorage)}${JSON.stringify(sessionStorage)}`).not.toContain(LINK);
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  it("drops late account and check answers after the signed-in principal changes", async () => {
    let resolve!: (value: ReturnType<typeof result>) => void;
    vi.mocked(addKnowledgeSource).mockImplementation(
      () =>
        new Promise((yes) => {
          resolve = yes;
        }),
    );
    const added = open();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(1));
    act(() => useStore.setState({ whoami: { authenticated: true, subject: "other", org: NS.org, roles: ["writer"] } }));
    await act(async () => resolve(result()));
    expect(screen.queryByText(/Access checked for/)).toBeNull();
    expect(screen.getByLabelText(/^Content links/)).toHaveValue("");
    expect(added).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  it("does not list personal accounts for a service account", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "sa:robot", org: NS.org, roles: ["writer"], is_service_account: true },
    });
    open();
    expect(screen.getByText(/Sign in with a personal account/)).toBeVisible();
    await act(async () => {});
    expect(listConnections).not.toHaveBeenCalled();
  });
});
