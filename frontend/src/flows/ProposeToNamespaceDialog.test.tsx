import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, NamespaceInfo, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ProposeToNamespaceDialog } from "./ProposeToNamespaceDialog";

// A memory is proposed to another memory namespace the person writes, where it waits for an
// administrator of that namespace and is not recalled until accepted.

vi.mock("../components/Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getNamespace: vi.fn(async () => ({ classification: "standard" })),
    proposeMemoryTo: vi.fn(async () => ({ version: 1, status: "proposed" })),
  };
});
import { getNamespace, proposeMemoryTo } from "../api";
import { toast, toastWithId } from "../components/Toast";

const entry = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});
const MINE = [
  entry("team"),
  entry("ops"),
  entry("design", { role: "admin" }),
  entry("docs", { role: "viewer" }),
  entry("waiting", { status: "pending" }),
  entry("col-r", { kind: "collection", title: "Research" }),
  entry("code-x", { kind: "code" }),
  entry("issues", { kind: "tracker" }),
];
const person: WhoAmI = { authenticated: true, subject: "o@example.com", org: "dev", roles: ["USER"], namespaces: [] };
const source = { org: "dev", namespace: "team", agent: "loom-ui" };
const ROW: MemoryDetail = {
  found: true,
  value: "deploys freeze on Fridays",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  tags: ["infra"],
};

function open(onClose = vi.fn()) {
  render(<ProposeToNamespaceDialog onClose={onClose} source={source} memoryKey="deploy/freeze" row={ROW} />);
  return onClose;
}

async function pick(namespace: string) {
  await userEvent.click(screen.getByLabelText(/Destination namespace/));
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(within(options).getByText(new RegExp(`^${namespace} ·`)));
}

beforeEach(() => {
  vi.clearAllMocks();
  useStore.setState({ authed: true, whoami: person, myNamespaces: MINE, identity: source, view: "memories" });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("ProposeToNamespaceDialog", () => {
  // Fails when a namespace the person cannot write, a request to join, a repository, a
  // collection, a tracker or the memory's own namespace is offered.
  it("offers the other memory namespaces the person writes, with the role there", async () => {
    open();
    await userEvent.click(screen.getByLabelText(/Destination namespace/));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await within(options).findByText("ops · writer");
    expect([...options.querySelectorAll("[cui-select-item]")].map((o) => o.textContent)).toEqual([
      "ops · writer",
      "design · admin",
    ]);
  });

  it("says when the person writes no other memory namespace", async () => {
    useStore.setState({ myNamespaces: [entry("team"), entry("docs", { role: "viewer" })] });
    open();
    expect(await screen.findByText("No other namespace you can write to")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Propose memory" })).toBeDisabled();
  });

  // Fails when the dialog says nothing of the review, or sends before a namespace is picked.
  it("says who accepts the proposal and that agents there do not recall it before", async () => {
    open();
    const dialog = screen.getByRole("dialog", { name: "Propose to namespace" });
    expect(dialog).toHaveTextContent(
      "An administrator of that namespace accepts or rejects it in its Review queue; until it is accepted, no agent there recalls it.",
    );
    expect(screen.getByRole("button", { name: "Propose memory" })).toBeDisabled();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("proposes the memory and says it waits, with a way to that namespace's proposals", async () => {
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(proposeMemoryTo).toHaveBeenCalledWith("dev", "team", "ops", "deploy/freeze", ROW));
    expect(onClose).toHaveBeenCalled();
    const [said, kind, opts] = vi.mocked(toast).mock.calls[0];
    expect([said, kind, opts?.action?.label]).toEqual([
      "Proposed to ops: it waits for an administrator of ops to accept it, and is not recalled until then.",
      "ok",
      "Open proposals",
    ]);
    opts?.action?.run();
    expect(useStore.getState().identity?.namespace).toBe("ops");
    expect(useStore.getState().view).toBe("admin:review_queue");
    const address = new URLSearchParams(location.search);
    expect([address.get("namespace"), address.get("tab"), address.get("key")]).toEqual([
      "ops",
      "proposals",
      "deploy/freeze",
    ]);
  });

  // Fails when a proposal states the name of a restricted namespace, or of one whose
  // classification could not be read, to the readers of the destination.
  it.each<[string, () => Promise<NamespaceInfo | null>]>([
    ["restricted", async () => ({ classification: "restricted" }) as NamespaceInfo],
    ["unregistered", async () => null],
    ["unread", async () => Promise.reject(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE" }))],
  ])("names no source namespace that is %s", async (_case, answer) => {
    vi.mocked(getNamespace).mockImplementationOnce(answer);
    open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(proposeMemoryTo).toHaveBeenCalledWith("dev", null, "ops", "deploy/freeze", ROW));
  });

  // A namespace that already holds the fact absorbs the write: no proposal waits.
  it.each(["duplicate", ""])("says when the namespace already holds the memory (status %j)", async (status) => {
    vi.mocked(proposeMemoryTo).mockResolvedValueOnce({ version: 1, status });
    open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("ops already holds this memory: nothing waits for review.", "info"),
    );
  });

  it("says a proposal committed while only the lists lag, with the same way to it", async () => {
    vi.mocked(proposeMemoryTo).mockRejectedValueOnce(new ApiError({ status: 503, code: "PUBLICATION_PENDING" }));
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [said, kind, , opts] = vi.mocked(toastWithId).mock.calls[0];
    expect([said, kind, opts?.action?.label]).toEqual([
      "Proposed to ops: it waits for an administrator of ops to accept it, and is not recalled until then.",
      "info",
      "Open proposals",
    ]);
  });

  // Fails when a refusal shows the server's field names, or closes the dialog.
  it.each([
    [
      new ApiError({ status: 409, code: "KEY_HOLDS_FACT", message: "already holds an accepted fact" }),
      "ops already holds an accepted memory under deploy/freeze, and a proposal cannot replace it. Edit that memory in ops instead.",
    ],
    [
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "if_match_sha256 does not match" }),
      "ops already holds a memory under deploy/freeze that is not live: a proposal, a rejected one or a retired one. Open deploy/freeze in ops to see which.",
    ],
    [
      new ApiError({
        status: 409,
        code: "PINNED_CONFLICT",
        message: "memory.set: 'deploy/freeze' is pinned; Change it with memory.update (keeps the pin)",
        detail: { code: "PINNED_CONFLICT", pinned_blocker_id: "m1", memory_key: "deploy/freeze" },
      }),
      "ops holds a pinned memory this proposal would replace, and a proposal never replaces a pinned memory. Edit that memory in ops instead, or unpin it there first.",
    ],
    [
      new ApiError({
        status: 423,
        code: "LOCKED",
        message: "memory.set refused: memory 'deploy/freeze' is locked read_only (audit) by ana@acme.com",
        detail: { code: "LOCKED", lock_mode: "read_only", locked_by: "ana@acme.com" },
      }),
      "deploy/freeze is locked in ops by ana@acme.com, and a proposal cannot change it. An administrator of ops can unlock it; then propose again.",
    ],
    [
      new ApiError({
        status: 423,
        code: "LOCKED",
        message: "memory.set refused: memory 'deploy/freeze' is locked read_only (no reason recorded)",
        detail: { code: "LOCKED", lock_mode: "read_only", locked_by: "" },
      }),
      "deploy/freeze is locked in ops, and a proposal cannot change it. An administrator of ops can unlock it; then propose again.",
    ],
  ])("words a refusal of the key in the dialog (%s)", async (refusal, line) => {
    vi.mocked(proposeMemoryTo).mockRejectedValueOnce(refusal);
    const onClose = open();
    await pick("ops");
    await userEvent.click(screen.getByRole("button", { name: "Propose memory" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(line);
    expect(onClose).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });
});
