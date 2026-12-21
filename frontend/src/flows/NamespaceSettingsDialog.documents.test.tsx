/** The settings dialog's Documents section: a namespace's Agent drafts and protected
 *  prefixes, read from namespace.get and saved through one register call each, built on the
 *  row read just before, beside the settings a re-registration would otherwise reset. A
 *  server that serves no rules shows no section, and one that ignores the fields says so. */
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import type { DocumentRulesOut, MyNamespaceEntry, NamespaceInfo } from "../api";
import { ROLLOUT_LINE } from "../lib/errorWords";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const RULES: DocumentRulesOut = {
  namespace: "team",
  document_repo: "",
  document_auto_anchors: true,
  protected_prefixes: [],
  document_review: "off",
};

const base: NamespaceInfo = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "what the team knows",
  tags: ["billing"],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  daily_cost_cap_usd: 5,
  created_at: "",
  updated_at: "",
  document_rules: RULES,
};

let stored: NamespaceInfo;
// The fields the next register call names as ignored, as a server a release behind does.
let ignored: string[];
// The body the next register call is refused with, under 503.
let refusal: Record<string, unknown> | null;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  const body = JSON.parse(init.body) as { protected_prefixes?: string[] };
  if (path === "/v1/namespace.get") return answer({ found: true, ...stored });
  if (path === "/v1/insights.sql_access")
    return answer({ detail: { code: "NOT_FOUND", message: "unknown operation" } }, 404);
  if (path === "/v1/curator.status") return answer({ detail: "no answer" }, 503);
  if (path !== "/v1/namespace.register") throw new Error(`unexpected call: ${path}`);
  if (refusal) return answer({ detail: refusal }, 503);
  if (body.protected_prefixes && stored.document_rules && !ignored.length) {
    const prefixes = body.protected_prefixes.map((prefix) => ({ prefix, set_by: "human:me", set_at: null }));
    stored = { ...stored, document_rules: { ...stored.document_rules, protected_prefixes: prefixes } };
  }
  return answer({ registered: true, namespace: "team", updated_at: "", ignored_args: ignored });
});

const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));
const registered = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === "/v1/namespace.register")
    .map(([, init]) => JSON.parse(init.body) as Record<string, unknown>);

async function open(info: Partial<NamespaceInfo> = {}) {
  stored = { ...base, ...info };
  const grant: MyNamespaceEntry = {
    namespace: "team",
    role: "admin",
    status: "active",
    visibility: "private",
    description: "",
    joined_at: null,
    is_new: false,
  };
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", is_service_account: false },
    myNamespaces: [grant],
  });
  render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace="team" />);
  await settle();
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  ignored = [];
  refusal = null;
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

it("adds a protected prefix with the other settings intact and shows the stored list", async () => {
  await open();
  const section = screen.getByTestId("ns-documents");
  fireEvent.change(within(section).getByLabelText("Add a prefix"), { target: { value: "rfc/" } });
  await act(async () => fireEvent.click(within(section).getByRole("button", { name: "Add" })));
  await settle();
  expect(registered()).toHaveLength(1);
  expect(registered()[0]).toMatchObject({
    namespace: "team",
    owner_email: "owner@example.com",
    description: "what the team knows",
    protected_prefixes: ["rfc/"],
  });
  expect(registered()[0]).not.toHaveProperty("document_review");
  expect(within(screen.getByTestId("ns-documents")).getByText("rfc/")).toBeInTheDocument();
});

it("adds a prefix to the list as stored when it is sent, keeping one set since the dialog opened", async () => {
  await open();
  // Another admin protects adr/ and edits the description after the dialog read the row.
  const prefix = { prefix: "adr/", set_by: "human:lee", set_at: null };
  stored = {
    ...stored,
    description: "edited since",
    document_rules: { ...RULES, protected_prefixes: [prefix] },
  };
  const section = screen.getByTestId("ns-documents");
  fireEvent.change(within(section).getByLabelText("Add a prefix"), { target: { value: "rfc/" } });
  await act(async () => fireEvent.click(within(section).getByRole("button", { name: "Add" })));
  await settle();
  expect(registered()).toEqual([
    expect.objectContaining({ description: "edited since", protected_prefixes: ["adr/", "rfc/"] }),
  ]);
});

it("says so when the server ignores the rules", async () => {
  ignored = ["protected_prefixes"];
  await open();
  const section = screen.getByTestId("ns-documents");
  await act(async () => fireEvent.click(within(section).getByRole("button", { name: "Protect every document here" })));
  await settle();
  expect(within(screen.getByTestId("ns-documents")).getByRole("alert")).toHaveTextContent(
    "Not applied by this server: Protected prefixes. Try again after the upgrade.",
  );
});

// Fails if a refusal that waits for every server to run the release shows the server's words
// beside the control, where every other page shows the upgrade's line.
it("words a refused rule that waits for every server to run the release as the upgrade's line", async () => {
  refusal = {
    code: "OVERLOADED",
    message: "Not every replica runs this version yet. Finish the rollout, then retry.",
    reason: "rollout_incomplete",
    retry_after_s: 30,
    retryable: true,
    category: "capacity",
  };
  await open();
  const section = screen.getByTestId("ns-documents");
  await act(async () => fireEvent.click(within(section).getByRole("button", { name: "Protect every document here" })));
  await settle();
  const alert = within(screen.getByTestId("ns-documents")).getByRole("alert");
  expect(alert).toHaveTextContent(ROLLOUT_LINE);
  expect(alert).not.toHaveTextContent("Finish the rollout");
});

it("has no Documents section when namespace.get serves no rules", async () => {
  await open({ document_rules: undefined });
  expect(screen.queryByTestId("ns-documents")).toBeNull();
});
