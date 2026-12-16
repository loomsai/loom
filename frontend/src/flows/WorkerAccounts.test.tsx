// The Sources list's Worker accounts dialog: which profile offers what, what a connect and a
// disconnect send, the sentence for each answer, and where a worker source is added from.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import type { WorkerAccountChoice, WorkerAccountsPage } from "../api/knowledgeSources";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { ApiError } from "../lib/errors";
import { WorkerAccountsDialog } from "./WorkerAccounts";

const api = vi.hoisted(() => ({
  listWorkerAccounts: vi.fn(),
  disconnectWorkerAccount: vi.fn(),
  workerCapabilities: vi.fn(),
  previewWorkerSource: vi.fn(),
  registerWorkerSource: vi.fn(),
  startWorkerConnect: vi.fn(),
  goToConnectionConsent: vi.fn(),
}));
vi.mock("../api/knowledgeSources", () => ({
  listWorkerAccounts: api.listWorkerAccounts,
  disconnectWorkerAccount: api.disconnectWorkerAccount,
  workerCapabilities: api.workerCapabilities,
  previewWorkerSource: api.previewWorkerSource,
  registerWorkerSource: api.registerWorkerSource,
}));
vi.mock("../api/connections", () => ({ startWorkerConnect: api.startWorkerConnect }));
vi.mock("../lib/navigation", () => ({ goToConnectionConsent: api.goToConnectionConsent }));

const WORKER = "6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10";
const digest = (pair: string) => pair.repeat(32);

function profile(pair: string, over: Partial<WorkerAccountChoice> = {}): WorkerAccountChoice {
  return {
    worker_id: WORKER,
    profile_digest: digest(pair),
    approved_modes: ["live", "snapshot"],
    approved_team_access: false,
    authorization: "person",
    account_linked: false,
    connection_id: null,
    connection_generation: "0",
    ...over,
  };
}

const page = (profiles: WorkerAccountChoice[], next: WorkerAccountsPage["next_page"] = null): WorkerAccountsPage => ({
  status: "ok",
  profiles,
  next_page: next,
});

/** The row of the profile whose digest repeats `pair`. */
async function row(pair: string): Promise<HTMLElement> {
  const id = await screen.findByTitle(digest(pair));
  const item = id.closest("li");
  if (!item) throw new Error(`no row for ${pair}`);
  return item;
}

function open(props: { canAdd?: boolean; onAdded?: () => void } = {}) {
  const onClose = vi.fn();
  render(
    <>
      <WorkerAccountsDialog org="acme" namespace="docs" onClose={onClose} {...props} />
      <ConfirmViewport />
    </>,
  );
  return onClose;
}

describe("the Worker accounts dialog", () => {
  beforeEach(() => {
    api.listWorkerAccounts.mockResolvedValue(page([]));
  });
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  // Fails when an operator's profile, an older server's row or a connected account offers
  // a connect, which the start route would refuse or which would replace nothing.
  it("connect is offered only for a profile a person authorizes", async () => {
    api.listWorkerAccounts.mockResolvedValue(
      page([
        profile("a1"),
        profile("b2", { authorization: "operator" }),
        profile("c3", { account_linked: true }),
        profile("d4", { authorization: undefined }),
      ]),
    );
    open();
    expect(within(await row("a1")).getByRole("button", { name: "Connect my account" })).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Connect my account" })).toHaveLength(1);
    // A connected person-authorized profile offers Disconnect only.
    expect(within(await row("c3")).getByRole("button", { name: "Disconnect" })).toBeInTheDocument();
    expect(within(await row("c3")).getByText("Connected")).toBeInTheDocument();
    expect(within(await row("a1")).getByText("Not connected")).toBeInTheDocument();
    expect(await row("a1")).toHaveTextContent("Approved for live reads, snapshots; team reads not approved");
    expect(api.listWorkerAccounts).toHaveBeenCalledWith("acme", "docs", { limit: 20, after: null }, expect.anything());
  });

  it("connect calls start and leaves for the answered address", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("a1")]));
    api.startWorkerConnect.mockResolvedValue({ status: "ok", authorization_url: "https://idp.example/authorize?s=1" });
    open();
    await userEvent.click(within(await row("a1")).getByRole("button", { name: "Connect my account" }));
    await waitFor(() => expect(api.goToConnectionConsent).toHaveBeenCalledWith("https://idp.example/authorize?s=1"));
    expect(api.startWorkerConnect).toHaveBeenCalledWith({
      org: "acme",
      namespace: "docs",
      worker_id: WORKER,
      profile_digest: digest("a1"),
    });
  });

  // Fails when a refused start, or a server without the route, leaves the page or says nothing.
  it.each([
    ["answers unavailable", () => Promise.resolve({ status: "unavailable" })],
    ["answers ok without an address", () => Promise.resolve({ status: "ok" })],
    ["is not served", () => Promise.reject(new ApiError({ status: 404 }))],
  ])("a start that %s says connecting is not available here", async (_name, answer) => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("a1"), profile("b2")]));
    api.startWorkerConnect.mockImplementation(answer);
    open();
    await userEvent.click(within(await row("a1")).getByRole("button", { name: "Connect my account" }));
    expect(await within(await row("a1")).findByText("Connecting is not available here")).toBeInTheDocument();
    expect(await row("b2")).not.toHaveTextContent("Connecting is not available here");
    expect(api.goToConnectionConsent).not.toHaveBeenCalled();
  });

  it("an operator profile shows the enroll command and no connect", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("b2", { authorization: "operator" })]));
    open();
    const item = await row("b2");
    expect(item).toHaveTextContent("Your operator provisions this connection. Enroll it with:");
    expect(item).toHaveTextContent(
      `loom knowledge source worker-enroll --namespace docs --worker-id ${WORKER} --profile-digest ${digest("b2")} --connection-id <id> --connection-generation <n>`,
    );
    expect(within(item).getByRole("button", { name: "Copy the enroll command" })).toBeInTheDocument();
    expect(within(item).queryByRole("button", { name: "Connect my account" })).toBeNull();
    expect(within(item).queryByRole("button", { name: "Disconnect" })).toBeNull();
  });

  // Fails when the confirm leaves out what happens to the copies, or a cancel disconnects.
  it("the disconnect dialog says what is kept", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    open();
    await userEvent.click(within(await row("c3")).getByRole("button", { name: "Disconnect" }));
    const confirm = await screen.findByRole("dialog", { name: "Disconnect this account?" });
    expect(confirm).toHaveTextContent(
      "Loom stops reading with this account now. Sources that read through it stop; their stored copies are kept, are not served, and are removed when you retire the source.",
    );
    await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Disconnect this account?" })).toBeNull());
    expect(api.disconnectWorkerAccount).not.toHaveBeenCalled();
  });

  async function disconnect(pair: string) {
    await userEvent.click(within(await row(pair)).getByRole("button", { name: "Disconnect" }));
    const confirm = await screen.findByRole("dialog", { name: "Disconnect this account?" });
    await userEvent.click(within(confirm).getByRole("button", { name: "Disconnect" }));
  }

  // Fails when a word is said with another's sentence, or the list is not read again once
  // Loom's half and the worker's are both done.
  it.each([
    ["deleted", "The stored token was deleted.", 2],
    ["kept", "The credential stays with your operator: ask them to delete it.", 2],
    ["pending", "Loom has stopped reading. The worker has not confirmed the deletion yet: try again.", 1],
    ["none", "You have no account on this profile here.", 2],
  ])("each credential word has its sentence: %s", async (credential, sentence, reads) => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    api.disconnectWorkerAccount.mockResolvedValue({ status: "ok", credential });
    open();
    await disconnect("c3");
    const said = await screen.findByText(sentence);
    expect(said).toHaveAttribute("aria-live", "polite");
    expect(api.disconnectWorkerAccount).toHaveBeenCalledWith("acme", "docs", WORKER, digest("c3"));
    await waitFor(() => expect(api.listWorkerAccounts).toHaveBeenCalledTimes(reads));
  });

  it("a pending disconnect keeps the row and offers the call again", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    api.disconnectWorkerAccount
      .mockResolvedValueOnce({ status: "ok", credential: "pending" })
      .mockResolvedValueOnce({ status: "ok", credential: "deleted" });
    open();
    await disconnect("c3");
    const again = await within(await row("c3")).findByRole("button", { name: "Try again" });
    expect(within(await row("c3")).getByText("Connected")).toBeInTheDocument();
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(1);
    // The same call, with no second confirm.
    await userEvent.click(again);
    expect(await screen.findByText("The stored token was deleted.")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Disconnect this account?" })).toBeNull();
    expect(api.disconnectWorkerAccount).toHaveBeenCalledTimes(2);
    expect(api.disconnectWorkerAccount.mock.calls[1]).toEqual(api.disconnectWorkerAccount.mock.calls[0]);
    await waitFor(() => expect(api.listWorkerAccounts).toHaveBeenCalledTimes(2));
  });

  // Fails when a read of the page, which answers a revoked account as not connected, takes
  // away the only way to ask the worker again, or offers a connect over the waiting deletion.
  it("a pending row still offers the call again after the page is read again", async () => {
    api.listWorkerAccounts
      .mockResolvedValueOnce(page([profile("c3", { account_linked: true }), profile("e5", { account_linked: true })]))
      .mockResolvedValue(page([profile("c3"), profile("e5")]));
    api.disconnectWorkerAccount
      .mockResolvedValueOnce({ status: "ok", credential: "pending" })
      .mockResolvedValueOnce({ status: "ok", credential: "deleted" })
      .mockResolvedValueOnce({ status: "ok", credential: "deleted" });
    open();
    await disconnect("c3");
    await within(await row("c3")).findByRole("button", { name: "Try again" });
    await disconnect("e5");
    // The second row's answer reads the page again: Loom holds neither account now.
    expect(await within(await row("e5")).findByRole("button", { name: "Connect my account" })).toBeInTheDocument();
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(2);
    const waiting = await row("c3");
    expect(within(waiting).getByText("Not connected")).toBeInTheDocument();
    expect(within(waiting).queryByRole("button", { name: "Connect my account" })).toBeNull();
    await userEvent.click(within(waiting).getByRole("button", { name: "Try again" }));
    // Once the worker confirms, the row is an unconnected profile's again.
    expect(await within(await row("c3")).findByRole("button", { name: "Connect my account" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Disconnect this account?" })).toBeNull();
    expect(api.disconnectWorkerAccount).toHaveBeenLastCalledWith("acme", "docs", WORKER, digest("c3"));
    expect(within(await row("c3")).queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("an empty list says no profile is approved", async () => {
    open();
    expect(await screen.findByText("No worker profile is approved for this collection")).toBeInTheDocument();
  });

  // Fails when a refusal after the entry was shown reads as an empty list or an error page,
  // or when Loom's own refusal is blamed on the source.
  it.each([
    ["denied", "You cannot manage worker accounts in this collection."],
    ["unavailable", "The source worker is unavailable"],
  ])("a list that answers %s says so in the shared words", async (status, words) => {
    api.listWorkerAccounts.mockResolvedValue({ status, profiles: [] });
    open();
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.queryByText("No worker profile is approved for this collection")).toBeNull();
  });

  // Fails when a disconnect Loom refused before it changed anything says it is being tried
  // again, which nothing does, or blames the source for Loom's refusal.
  it("a disconnect that answers another status, or is not served, is worded from the shared words", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([profile("c3", { account_linked: true })]));
    api.disconnectWorkerAccount
      .mockResolvedValueOnce({ status: "overloaded" })
      .mockResolvedValueOnce({ status: "denied" })
      .mockRejectedValueOnce(new ApiError({ status: 404 }));
    open();
    await disconnect("c3");
    expect(await screen.findByText("Loom was busy and changed nothing: try again.")).toBeInTheDocument();
    await disconnect("c3");
    expect(await screen.findByText("You cannot manage worker accounts in this collection.")).toBeInTheDocument();
    await disconnect("c3");
    expect(await screen.findByText("The source worker is unavailable")).toBeInTheDocument();
    expect(within(await row("c3")).getByRole("button", { name: "Disconnect" })).toBeInTheDocument();
    expect(api.listWorkerAccounts).toHaveBeenCalledTimes(1);
  });

  // Fails when the next page is asked for without the cursor the page before it answered.
  it("the next page is read from the answered cursor", async () => {
    const twenty = Array.from({ length: 20 }, (_, i) => profile((i + 16).toString(16)));
    const cursor = { worker_id: WORKER, profile_digest: twenty[19].profile_digest };
    api.listWorkerAccounts.mockResolvedValueOnce(page(twenty, cursor)).mockResolvedValueOnce(page([profile("ff")]));
    open();
    await row("10");
    await userEvent.click(await screen.findByRole("button", { name: "Next page" }));
    await row("ff");
    expect(api.listWorkerAccounts).toHaveBeenLastCalledWith(
      "acme",
      "docs",
      { limit: 20, after: cursor },
      expect.anything(),
    );
  });

  // Fails when a connected account offers no way to what its server supports, when the
  // panel asks about another account than the row's, or when a row with no account, or
  // with an account the server names no connection for, offers it.
  it("the panel opens from the account and from the source", async () => {
    const connection = "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d";
    api.listWorkerAccounts.mockResolvedValue(
      page([
        profile("a1"),
        profile("c3", { account_linked: true, connection_id: connection, connection_generation: "2" }),
        profile("d4", { account_linked: true, connection_id: null }),
      ]),
    );
    api.workerCapabilities.mockResolvedValue({ status: "denied" });
    open();
    const item = await row("c3");
    expect(screen.getAllByRole("button", { name: "What this server supports" })).toHaveLength(1);
    await userEvent.click(within(item).getByRole("button", { name: "What this server supports" }));
    const panel = await screen.findByRole("dialog", { name: "What this server supports" });
    expect(await within(panel).findByText("Not available for this account")).toBeInTheDocument();
    expect(api.workerCapabilities).toHaveBeenCalledTimes(1);
    expect(api.workerCapabilities).toHaveBeenCalledWith(
      "acme",
      "docs",
      { workerId: WORKER, profileDigest: digest("c3"), connectionId: connection },
      expect.anything(),
    );
    // Closing the panel leaves the accounts dialog open.
    await userEvent.click(within(panel).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "What this server supports" })).toBeNull());
    expect(screen.getByRole("dialog", { name: "Worker accounts" })).toBeInTheDocument();
  });

  it("closing the dialog tells the list", async () => {
    const onClose = open();
    await screen.findByText("No worker profile is approved for this collection");
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });

  const CONNECTION = "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d";
  const connected = (pair: string, over: Partial<WorkerAccountChoice> = {}) =>
    profile(pair, { account_linked: true, connection_id: CONNECTION, connection_generation: "2", ...over });

  /** Open Add a source on `pair`'s row, name the source and list one resource. */
  async function startAdding(pair: string) {
    await userEvent.click(within(await row(pair)).getByRole("button", { name: "Add a source" }));
    const dialog = await screen.findByRole("dialog", { name: "Add a worker source" });
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Name" }), "wiki");
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Resource ids" }), "page/x");
    return dialog;
  }

  // Fails when a caller who cannot add sources here is offered a dialog the server refuses,
  // when a row with no account to read through offers it, when the dialog asks which
  // account, or when the list behind is not read again after the source is added.
  it("add a source is offered on a connected account to a caller who may add sources, and nowhere else", async () => {
    const rows = page([
      profile("a1"),
      connected("c3", { approved_modes: ["snapshot", "live"], approved_team_access: true }),
      // The server names no connection, or the collection approves no mode the dialog offers.
      connected("d4", { connection_id: null }),
      connected("e5", { approved_modes: [] }),
    ]);
    api.listWorkerAccounts.mockResolvedValue(rows);
    open();
    await row("c3");
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
    cleanup();

    const onAdded = vi.fn();
    api.previewWorkerSource.mockResolvedValue({
      status: "ok",
      reader_policy: "owner_only",
      stores_copy: false,
      disclosure: "Read when asked.",
      selected: 1,
      fingerprint: "f".repeat(64),
      evidence: "sealed-evidence",
      expires_at: Math.floor(Date.now() / 1000) + 600,
    });
    api.registerWorkerSource.mockResolvedValue({ status: "ok", name: "wiki" });
    open({ canAdd: true, onAdded });
    await row("c3");
    expect(screen.getAllByRole("button", { name: "Add a source" })).toHaveLength(1);
    const dialog = await startAdding("c3");
    // The row's own approvals: both of its modes, and team reads.
    expect(within(dialog).getAllByRole("radio")).toHaveLength(2);
    expect(within(dialog).getByRole("checkbox", { name: /Other members/ })).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    await userEvent.click(await within(dialog).findByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(api.previewWorkerSource.mock.calls[0][0]).toEqual({ org: "acme", namespace: "docs" });
    expect(api.previewWorkerSource.mock.calls[0][1]).toMatchObject({
      name: "wiki",
      worker_id: WORKER,
      profile_digest: digest("c3"),
      connection_id: CONNECTION,
      mode: "live",
    });
    // The accounts stay open under the closed dialog.
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add a worker source" })).toBeNull());
    expect(screen.getByRole("dialog", { name: "Worker accounts" })).toBeInTheDocument();
  });

  // Fails when a server a release behind shows an error for a dialog it cannot serve, or
  // keeps offering it.
  it("an unknown preview operation hides the entry", async () => {
    api.listWorkerAccounts.mockResolvedValue(page([connected("c3"), connected("f6")]));
    api.previewWorkerSource.mockRejectedValue(new ApiError({ status: 404 }));
    open({ canAdd: true });
    await row("c3");
    expect(screen.getAllByRole("button", { name: "Add a source" })).toHaveLength(2);
    const dialog = await startAdding("f6");
    await userEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add a worker source" })).toBeNull());
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    // The rest of each row stays.
    expect(within(await row("c3")).getByRole("button", { name: "Disconnect" })).toBeInTheDocument();
  });
});
