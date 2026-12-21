import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { MemoryInspector } from "./MemoryInspector";

// A decision's drawer copies its key with its namespace, what a document's decisions: list
// names, and lists the documents resting on it from its links read.

const KEY = "decision:3f9a0c2e7b1d4a55";
const DECISION: MemoryDetail = {
  found: true,
  memory_id: "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee",
  value: "Retry delay for failed upload parts: 2 s, doubling",
  memory_type: "decision",
  confidence: 0.9,
  version: 3,
  pinned: false,
  created_at: "2026-12-01T09:00:00Z",
  updated_at: "2026-12-01T09:00:00Z",
  tags: [],
  status: "active",
  agent: "claude-code",
};

vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(async () => DECISION),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../api/memoryLifecycle", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/memoryLifecycle")>()),
  memoryBacklinks: vi.fn(),
}));
import { memoryBacklinks } from "../api/memoryLifecycle";

const member: MyNamespaceEntry = {
  namespace: "code-shop",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["code-shop"],
};
const identity = { org: "dev", namespace: "code-shop", agent: "loom-ui" };
const SPEC = { namespace: "team-arch", source_uri: "specs/upload.md", title: "Upload spec" };

const backlinks = (resting: Partial<Awaited<ReturnType<typeof memoryBacklinks>>> = {}) =>
  vi.mocked(memoryBacklinks).mockResolvedValue({ found: true, links_in: [], links_out: [], digests: [], ...resting });

function open(key = KEY) {
  render(<MemoryInspector identity={identity} memoryKey={key} onClose={() => {}} onChanged={() => {}} />);
  return screen.findByText(DECISION.value as string);
}

describe("MemoryInspector on a decision", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({ authed: true, whoami: person, myNamespaces: [member], identity, inspectedMemoryKey: KEY });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("Copy key copies namespace/key", async () => {
    backlinks();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Copy decision key with its namespace" }));
    expect(writeText).toHaveBeenCalledWith(`code-shop/${KEY}`);
  });

  it("offers no Copy key on a memory that is not a decision", async () => {
    backlinks();
    await open("rules/retries");
    expect(screen.queryByRole("button", { name: "Copy decision key with its namespace" })).toBeNull();
    // Only a decision's links are read on open.
    expect(memoryBacklinks).not.toHaveBeenCalled();
  });

  it("lists documents resting on this", async () => {
    backlinks({ resting_documents: [SPEC], resting_documents_total: 1 });
    await open();
    const section = (await screen.findByRole("heading", { name: "Documents resting on this (1)" })).closest(
      "section",
    ) as HTMLElement;
    const link = within(section).getByRole("link", { name: "Upload spec" });
    const href = new URL(link.getAttribute("href") ?? "", "http://x");
    // A page load, as a new tab is: /library, which every build serves.
    expect(href.pathname).toBe("/library");
    expect([href.searchParams.get("namespace"), href.searchParams.get("doc")]).toEqual([
      "team-arch",
      "specs/upload.md",
    ]);
    expect(section).not.toHaveTextContent(/more/);
  });

  it("the resting count at the cap reads 1,000+", async () => {
    const twenty = Array.from({ length: 20 }, (_, i) => ({ ...SPEC, source_uri: `specs/${i}.md`, title: `Spec ${i}` }));
    backlinks({ resting_documents: twenty, resting_documents_total: 1000 });
    await open();
    expect(await screen.findByRole("heading", { name: "Documents resting on this (1,000+)" })).toBeInTheDocument();
    expect(screen.getByText("and 980+ more")).toBeInTheDocument();
    cleanup();
    backlinks({ resting_documents: twenty, resting_documents_total: 25 });
    await open();
    expect(await screen.findByRole("heading", { name: "Documents resting on this (25)" })).toBeInTheDocument();
    expect(screen.getByText("and 5 more")).toBeInTheDocument();
  });

  it("shows no section for no resting document, or a server that serves none", async () => {
    backlinks({ resting_documents: [], resting_documents_total: 0 });
    await open();
    await vi.waitFor(() => expect(memoryBacklinks).toHaveBeenCalled());
    expect(screen.queryByRole("heading", { name: /Documents resting on this/ })).toBeNull();
    cleanup();
    backlinks();
    await open();
    expect(screen.queryByRole("heading", { name: /Documents resting on this/ })).toBeNull();
  });
});
