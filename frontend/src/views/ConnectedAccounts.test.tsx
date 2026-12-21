import { StrictMode } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import { axeViolations } from "../test/axe";
import * as api from "../api/connections";
import * as aliasApi from "../api/aliases";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { canCallOwnConnections } from "../lib/ownConnections";
import { goToAliasProof } from "../lib/aliasProof";
import { ApiError } from "../lib/errors";
import { goToConnectionConsent } from "../lib/navigation";
import { navigationHref, pathnameView, useStore } from "../lib/state";
import { renderAsRoles } from "../test/renderAsRoles";
import { ConnectedAccounts } from "./ConnectedAccounts";

vi.mock("../api/connections", async (original) => ({
  ...(await original<typeof import("../api/connections")>()),
  listConnections: vi.fn(),
  startConnection: vi.fn(),
  disconnectConnection: vi.fn(),
}));
const { authOff } = vi.hoisted(() => ({ authOff: { value: false } }));
vi.mock("../api", async (original) => ({
  ...(await original<typeof import("../api")>()),
  isAuthDisabled: () => authOff.value,
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));
vi.mock("../api/aliases", async (original) => ({
  ...(await original<typeof import("../api/aliases")>()),
  listMyAliases: vi.fn(),
  aliasConfirmTicket: vi.fn(),
}));
vi.mock("../lib/navigation", () => ({ goToConnectionConsent: vi.fn() }));
vi.mock("../lib/aliasProof", () => ({ goToAliasProof: vi.fn() }));

function entries(email = "reader@example.com"): api.ConnectionEntry[] {
  return api.CONNECTION_KINDS.map((kind) => ({
    kind,
    connected: kind === "gdrive",
    // As the server answers: a usable connection is a stored one.
    stored: kind === "gdrive",
    account_email: kind === "gdrive" ? email : null,
    scopes: ["private-scope-proof"],
    connect_url: `/settings/connected-accounts?kind=${kind}`,
  }));
}

function pending<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

function account(subject = "reader", org = "acme") {
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { org, namespace: "", agent: "loom-ui" },
    whoami: { authenticated: true, subject, org, roles: ["viewer"] },
    view: "connected-accounts",
    deniedNamespace: null,
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  history.replaceState(null, "", "/settings/connected-accounts?kind=notion");
  account();
  vi.mocked(api.listConnections).mockResolvedValue({ connections: entries() });
  vi.mocked(api.startConnection).mockResolvedValue({
    authorization_url: "https://consent.example/authorize?state=consent-proof",
  });
  vi.mocked(api.disconnectConnection).mockResolvedValue({ disconnected: true });
  vi.mocked(confirmAction).mockResolvedValue(true);
  vi.mocked(aliasApi.listMyAliases).mockResolvedValue({ aliases: [] });
});
afterEach(() => {
  cleanup();
  authOff.value = false;
  useStore.setState({ whoami: null, identity: null, authed: false });
});

describe("Connected accounts", () => {
  it("resolves the public deep link, drops unrelated keys, and focuses the requested provider", async () => {
    expect(pathnameView()).toBe("connected-accounts");
    history.replaceState(null, "", "/settings/connected-accounts?kind=notion&state=drop&code=drop");
    expect(navigationHref("connected-accounts")).toBe("/settings/connected-accounts?kind=notion");
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    await waitFor(() => expect(screen.getByRole("heading", { name: "Notion" })).toHaveFocus());
    expect(api.startConnection).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Back to settings" }));
    expect(useStore.getState().view).toBe("setup");
  });

  it("keeps the provider through boot while dropping unrelated query keys", async () => {
    useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } });
    history.replaceState(
      null,
      "",
      "/settings/connected-accounts?kind=notion&from=source&state=drop&code=drop&return_url=https%3A%2F%2Felsewhere.example",
    );
    act(() => useStore.getState().bootView("connected-accounts"));
    expect(window.location.pathname + window.location.search).toBe(
      "/settings/connected-accounts?namespace=team&kind=notion",
    );
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    await waitFor(() => expect(screen.getByRole("heading", { name: "Notion" })).toHaveFocus());
    expect(api.startConnection).not.toHaveBeenCalled();
  });

  it("shows three statuses and only supplied emails, without scopes or credential controls", async () => {
    const { container } = render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    expect(screen.getAllByText("Connected", { exact: true })).toHaveLength(1);
    expect(screen.getAllByText("Not connected", { exact: true })).toHaveLength(2);
    expect(screen.queryByText("private-scope-proof")).toBeNull();
    expect(container.querySelector("input")).toBeNull();
    expect(api.listConnections).toHaveBeenCalledWith("acme", { signal: expect.any(AbortSignal) });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("keeps an unconfigured provider's reason keyboard reachable without starting consent", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: entries().map((entry) => (entry.kind === "notion" ? { ...entry, connect_available: false } : entry)),
    });
    const { container } = render(<ConnectedAccounts />);
    const connect = await screen.findByRole("button", { name: "Connect Notion" });
    expect(connect).toHaveAttribute("aria-disabled", "true");
    expect(connect).not.toBeDisabled();
    expect(connect).toHaveAccessibleDescription(
      "An operator must configure Notion connections before you can connect your account.",
    );
    connect.focus();
    expect(connect).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await userEvent.click(connect);
    expect(api.startConnection).not.toHaveBeenCalled();
    expect(goToConnectionConsent).not.toHaveBeenCalled();
    expect(container.querySelector("input")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("allows disconnect while reconnect needs operator configuration", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: entries().map((entry) => (entry.kind === "gdrive" ? { ...entry, connect_available: false } : entry)),
    });
    render(<ConnectedAccounts />);
    const reconnect = await screen.findByRole("button", { name: "Reconnect Google Drive" });
    expect(reconnect).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
    expect(api.startConnection).not.toHaveBeenCalled();
  });

  it("opens on a provider without starting consent or storing a draft", async () => {
    history.replaceState(null, "", "/settings/connected-accounts?kind=notion");
    const localBefore = JSON.stringify(localStorage);
    const sessionBefore = JSON.stringify(sessionStorage);
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Connect Notion" });
    expect(api.startConnection).not.toHaveBeenCalled();
    expect(goToConnectionConsent).not.toHaveBeenCalled();
    expect(JSON.stringify(localStorage)).toBe(localBefore);
    expect(JSON.stringify(sessionStorage)).toBe(sessionBefore);
  });

  it("reads a personal viewer's connections without a namespace and refuses other known identities", () => {
    const whoami = useStore.getState().whoami;
    expect(canCallOwnConnections(whoami)).toBe(true);
    for (const identity of [
      null,
      { authenticated: false },
      { ...whoami, authenticated: true, is_service_account: true },
      { ...whoami, authenticated: true, org: "*" },
    ]) {
      expect(canCallOwnConnections(identity)).toBe(false);
    }
  });

  it("starts consent only after a click and keeps the URL out of dashboard history and storage", async () => {
    render(
      <StrictMode>
        <ConnectedAccounts />
      </StrictMode>,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Connect Notion" }));
    await waitFor(() =>
      expect(goToConnectionConsent).toHaveBeenCalledWith("https://consent.example/authorize?state=consent-proof"),
    );
    const opts = vi.mocked(api.startConnection).mock.calls[0][1];
    expect(opts?.signal?.aborted).toBe(false);
    expect(location.search).toBe("?kind=notion");
    expect(JSON.stringify(localStorage)).not.toContain("consent-proof");
    expect(JSON.stringify(sessionStorage)).not.toContain("consent-proof");
    expect(screen.queryByText(/consent-proof/)).toBeNull();
  });

  it("confirms that reconnect retires the sources using the connection, then starts consent", async () => {
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Reconnect Google Drive" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message:
          "Reconnecting replaces this connection, stops the document sources that use it and retires their imported copies. Add them again afterwards.",
        confirmLabel: "Reconnect",
      }),
    );
    expect(api.startConnection).toHaveBeenCalledWith("gdrive", { signal: expect.any(AbortSignal) });
  });

  it("confirms before replacing a stored connection the server cannot use", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: [
        {
          kind: "gdrive",
          connected: false,
          stored: true,
          account_email: null,
          scopes: [],
          connect_url: "/settings/connected-accounts?kind=gdrive",
        },
      ],
    });
    render(<ConnectedAccounts />);
    expect(await screen.findByText("Not usable")).toBeInTheDocument();
    expect(
      screen.getByText("This connection is stored but cannot be used now. Reconnect to replace it, or disconnect it."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Reconnect Google Drive" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ confirmLabel: "Reconnect" }));
    // It can be removed as well as replaced.
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
  });

  it("offers only Disconnect for a stored connection whose provider is not configured", async () => {
    vi.mocked(api.listConnections).mockResolvedValue({
      connections: [
        {
          kind: "gdrive",
          connected: false,
          stored: true,
          connect_available: false,
          account_email: null,
          scopes: [],
          connect_url: "/settings/connected-accounts?kind=gdrive",
        },
      ],
    });
    render(<ConnectedAccounts />);
    expect(
      await screen.findByText("This connection is stored but cannot be used now. You can disconnect it."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reconnect Google Drive" })).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
  });

  it("starts no consent when the reconnect is not confirmed", async () => {
    vi.mocked(confirmAction).mockResolvedValue(false);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Reconnect Google Drive" }));
    expect(api.startConnection).not.toHaveBeenCalled();
  });

  it("confirms that disconnect stops owned sources, then refreshes status", async () => {
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: "This stops your document sources that use this connection and retires their imported copies.",
        confirmLabel: "Disconnect",
        danger: true,
      }),
    );
    expect(api.disconnectConnection).toHaveBeenCalledWith("acme", "gdrive", { signal: expect.any(AbortSignal) });
    await waitFor(() => expect(api.listConnections).toHaveBeenCalledTimes(2));
    expect(toast).toHaveBeenCalledWith("Google Drive disconnected", "ok");
  });

  it("shows a disconnected account as not connected while the list is read again", async () => {
    render(<ConnectedAccounts />);
    await screen.findByRole("button", { name: "Disconnect Google Drive" });
    vi.mocked(api.listConnections).mockReturnValueOnce(new Promise(() => {}));
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    // Google Drive joins the two providers that were never connected.
    await waitFor(() => expect(screen.getAllByText("Not connected", { exact: true })).toHaveLength(3));
    expect(screen.queryByText("Not usable")).not.toBeInTheDocument();
  });

  it("does not disconnect when confirmation is cancelled", async () => {
    vi.mocked(confirmAction).mockResolvedValue(false);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    expect(api.disconnectConnection).not.toHaveBeenCalled();
  });

  it("reports consent and disconnect failures through the shared error presentation", async () => {
    const failure = new Error("connection unavailable");
    vi.mocked(api.startConnection).mockRejectedValueOnce(failure);
    vi.mocked(api.disconnectConnection).mockRejectedValueOnce(failure);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Connect Notion" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't connect account", failure));
    await userEvent.click(screen.getByRole("button", { name: "Disconnect Google Drive" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Disconnect failed", failure));
    expect(screen.getByText("reader@example.com")).toBeInTheDocument();
    expect(goToConnectionConsent).not.toHaveBeenCalled();
  });

  it("keeps pending and failed reads distinct from disconnected accounts and supports Retry", async () => {
    const load = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(load.promise);
    render(<ConnectedAccounts />);
    expect(screen.queryByText("Not connected")).toBeNull();
    await act(async () => load.reject(new Error("read failed")));
    expect(await screen.findByText("Couldn't load connected accounts")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("reader@example.com")).toBeInTheDocument();
  });

  it("keeps keyboard focus on Refresh and ignores another press while its read is pending", async () => {
    const user = userEvent.setup();
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    const load = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(load.promise);
    const refresh = screen.getByRole("button", { name: "Refresh" });
    screen.getByRole("button", { name: "Back to settings" }).focus();
    await user.tab();
    expect(refresh).toHaveFocus();
    await user.keyboard("{Enter}");
    await waitFor(() => expect(refresh).toHaveAttribute("aria-busy", "true"));
    expect(refresh).not.toBeDisabled();
    expect(refresh).toHaveFocus();
    expect(screen.getByText("reader@example.com")).toBeInTheDocument();
    await user.keyboard("{Enter}");
    expect(api.listConnections).toHaveBeenCalledTimes(2);
    await act(async () => load.resolve({ connections: entries("refreshed@example.com") }));
    expect(await screen.findByText("refreshed@example.com")).toBeInTheDocument();
    expect(refresh).not.toHaveAttribute("aria-busy");
    expect(refresh).not.toBeDisabled();
    expect(refresh).toHaveFocus();
  });

  it.each(["person", "organization"])("clears displayed and late data on a change of %s", async (change) => {
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    const old = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(old.promise);
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    const oldSignal = vi.mocked(api.listConnections).mock.calls.at(-1)?.[1]?.signal;
    const next = pending<{ connections: api.ConnectionEntry[] }>();
    vi.mocked(api.listConnections).mockReturnValueOnce(next.promise);
    act(() => account(change === "person" ? "next-reader" : "reader", change === "organization" ? "next-org" : "acme"));
    expect(screen.queryByText("reader@example.com")).toBeNull();
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => old.resolve({ connections: entries("old-private@example.com") }));
    expect(screen.queryByText("old-private@example.com")).toBeNull();
    await act(async () => next.resolve({ connections: entries("next@example.com") }));
    expect(await screen.findByText("next@example.com")).toBeInTheDocument();
  });

  it("drops late consent navigation and aborts the action after an owner change", async () => {
    const consent = pending<{ authorization_url: string }>();
    vi.mocked(api.startConnection).mockReturnValueOnce(consent.promise);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Connect Linear" }));
    const signal = vi.mocked(api.startConnection).mock.calls[0][1]?.signal;
    act(() => account("next-reader"));
    expect(signal?.aborted).toBe(true);
    await act(async () => consent.resolve({ authorization_url: "https://consent.example/private" }));
    expect(goToConnectionConsent).not.toHaveBeenCalled();
  });

  it("does not send an old owner's disconnect after confirmation", async () => {
    const confirm = pending<boolean>();
    vi.mocked(confirmAction).mockReturnValueOnce(confirm.promise);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    act(() => account("next-reader"));
    await act(async () => confirm.resolve(true));
    expect(api.disconnectConnection).not.toHaveBeenCalled();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("does not show a previous owner's late action failure", async () => {
    const stop = pending<{ disconnected: boolean }>();
    vi.mocked(api.disconnectConnection).mockReturnValueOnce(stop.promise);
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Disconnect Google Drive" }));
    act(() => account("next-reader"));
    await act(async () => stop.reject(new Error("old owner's failure")));
    expect(toastError).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // The server refuses a connection without a signed-in person: with auth off the page
  // says sign-in is off and how to turn it on, and asks nothing.
  it("makes no connection request with auth off, and says connected accounts need sign-in", () => {
    authOff.value = true;
    useStore.setState({
      whoami: { authenticated: true, subject: "you", org: "acme", roles: ["PLATFORM_ADMIN"], namespaces: ["local"] },
    });
    expect(canCallOwnConnections(useStore.getState().whoami)).toBe(false);
    render(<ConnectedAccounts />);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Sign-in is off on this server. Connected accounts need it (LOOM_AUTH_REQUIRED=true).",
    );
    expect(api.listConnections).not.toHaveBeenCalled();
    // Boot forgets a stored token with auth off, so none counts here either.
    localStorage.setItem("loom_token_v1", "leftover.token.sig");
    try {
      expect(canCallOwnConnections(useStore.getState().whoami)).toBe(false);
    } finally {
      localStorage.removeItem("loom_token_v1");
    }
  });

  it("makes no connection request for a service account", () => {
    const whoami = useStore.getState().whoami;
    useStore.setState({ whoami: { ...whoami, authenticated: true, is_service_account: true } });
    render(<ConnectedAccounts />);
    expect(screen.getByRole("status")).toHaveTextContent("Sign in with a personal account");
    expect(api.listConnections).not.toHaveBeenCalled();
  });

  it("shows no previous account data or actions after session expiry", async () => {
    render(<ConnectedAccounts />);
    await screen.findByText("reader@example.com");
    act(() => useStore.setState({ sessionExpired: true }));
    expect(screen.queryByText("reader@example.com")).toBeNull();
    expect(screen.queryByRole("button", { name: "Disconnect Google Drive" })).toBeNull();
  });
});

describe("Your email aliases", () => {
  const pendingAlias: aliasApi.PersonAlias = {
    alias_id: "a1",
    address: "reader@acme.example.com",
    state: "pending",
    origin: "admin",
    proved_at: null,
  };

  // Every signed-in person opens the page: a viewer with no admin claim confirms their own.
  it("shows a viewer their pending alias, and Confirm posts its ticket to the proof page", async () => {
    vi.mocked(aliasApi.listMyAliases).mockResolvedValue({ aliases: [pendingAlias] });
    vi.mocked(aliasApi.aliasConfirmTicket).mockResolvedValue({ ticket: "sealed-ticket", expires_in_s: 120 });
    useStore.setState({ identity: { org: "dev", namespace: "", agent: "loom-ui" } });
    await renderAsRoles(
      () => <ConnectedAccounts />,
      ["viewer"],
      async (_role, view) => {
        const section = await view.findByRole("region", { name: "Your email aliases" });
        expect(section).toHaveTextContent("reader@acme.example.com");
        expect(section).toHaveTextContent("entered by an admin");
        expect(section).toHaveTextContent("Sign in with this address as its own account");
        await userEvent.click(view.getByRole("button", { name: "Confirm reader@acme.example.com" }));
        await waitFor(() => expect(goToAliasProof).toHaveBeenCalledWith("sealed-ticket"));
        expect(aliasApi.aliasConfirmTicket).toHaveBeenCalledWith("dev", "a1");
      },
    );
  });

  it("offers no Confirm on a confirmed alias, and says where a directory alias came from", async () => {
    vi.mocked(aliasApi.listMyAliases).mockResolvedValue({
      aliases: [{ ...pendingAlias, state: "verified", origin: "directory", proved_at: "2026-01-01T00:00:00" }],
    });
    render(<ConnectedAccounts />);
    const section = await screen.findByRole("region", { name: "Your email aliases" });
    await waitFor(() => expect(section).toHaveTextContent("Confirmed"));
    expect(section).toHaveTextContent("from your directory");
    expect(screen.queryByRole("button", { name: /^Confirm / })).toBeNull();
  });

  it("shows no aliases and no error when a replica a release behind serves no alias list", async () => {
    vi.mocked(aliasApi.listMyAliases).mockRejectedValue(new ApiError({ status: 404 }));
    render(<ConnectedAccounts />);
    const section = await screen.findByRole("region", { name: "Your email aliases" });
    await waitFor(() => expect(section).toHaveTextContent("You have no email aliases."));
    expect(screen.queryByText(/Couldn't load email aliases/)).toBeNull();
  });

  it("keeps the alias waiting and says so when the ticket cannot be had", async () => {
    vi.mocked(aliasApi.listMyAliases).mockResolvedValue({ aliases: [pendingAlias] });
    vi.mocked(aliasApi.aliasConfirmTicket).mockRejectedValue(new Error("rollout_incomplete"));
    render(<ConnectedAccounts />);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm reader@acme.example.com" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't start the confirmation", expect.any(Error)));
    expect(goToAliasProof).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Confirm reader@acme.example.com" })).toBeEnabled();
  });
});
