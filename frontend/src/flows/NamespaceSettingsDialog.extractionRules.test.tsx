/** The settings dialog shows a memory namespace's extraction rules, read-only, to a caller
 *  who can manage the namespace: the org's, what was added for the namespace, and both as
 *  extraction follows them. A refused read shows no panel, a caller who cannot manage the
 *  namespace sends no read, and an answer without the org's rules leaves that block out. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import type { MyNamespaceEntry, NamespaceInfo } from "../api";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const ORG_RULES = "Never store payment card data.";
const ADDED = "Never store home addresses.";

const info: NamespaceInfo = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "what the team knows",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  requires_approval: false,
  created_at: "",
  updated_at: "",
};

// The dialog runs on the real clients over a fake `fetch`. `policy` is what
// extraction_policy.get answers: a status refuses or fails the read. The other controls'
// reads answer as a server without their operations, so each shows nothing.
let policy: Record<string, unknown> | number;
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });
  if (path === "/v1/namespace.get") return answer({ found: true, ...info });
  if (path === "/v1/extraction_policy.get") {
    if (typeof policy !== "number") return answer(policy);
    const code = policy === 403 ? "AUTH_INSUFFICIENT" : "BACKEND_UNAVAILABLE";
    return answer({ detail: { code, message: "no answer" } }, policy);
  }
  return answer({ detail: { code: "NOT_FOUND", message: "unknown operation" } }, 404);
});

// The clients are real, so a read is several promise turns: a task later, every one has run.
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const reads = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === "/v1/extraction_policy.get")
    .map(([, init]) => JSON.parse(init.body) as Record<string, unknown>);

const panel = () => screen.queryByRole("region", { name: "Extraction rules" });

async function open(role: MyNamespaceEntry["role"] = "admin") {
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [
      {
        namespace: info.namespace,
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });
  render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace={info.namespace} />);
  await settle();
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("NamespaceSettingsDialog extraction rules", () => {
  // Fails when a level's text is missing or under another label, when the read names
  // another scope or namespace, or when the panel offers a field or a save.
  it("shows each level's text and what is in force, with no editor", async () => {
    policy = { policy: ADDED, org_policy: ORG_RULES, effective: `${ORG_RULES}\n\n${ADDED}`, updated_by: "ops" };
    await open();
    expect(reads()).toEqual([expect.objectContaining({ org: "dev", scope: "namespace", namespace: "team" })]);
    const rules = panel() as HTMLElement;
    expect(rules).toHaveTextContent(
      "What extraction never stores here. The org's admin sets these on the Guardrails page.",
    );
    const terms = within(rules).getAllByRole("term");
    expect(terms.map((term) => term.textContent)).toEqual(["For the org", "Added for this namespace", "In force"]);
    const [forOrg, added, inForce] = within(rules).getAllByRole("definition");
    expect(forOrg).toHaveTextContent(ORG_RULES);
    expect(added).toHaveTextContent(ADDED);
    expect(inForce.textContent).toBe(`${ORG_RULES}\n\n${ADDED}`);
    expect(within(rules).queryByRole("textbox")).toBeNull();
    expect(within(rules).queryByRole("button")).toBeNull();
    expect(await axeViolations(rules)).toEqual([]);
  });

  // Fails when a namespace with no rules shows an empty block, or no block at all.
  it("says so when no rules are set at either level", async () => {
    policy = { policy: "", org_policy: "", effective: "", updated_by: "" };
    await open();
    const [forOrg, added, inForce] = within(panel() as HTMLElement).getAllByRole("definition");
    expect(forOrg).toHaveTextContent("None set.");
    expect(added).toHaveTextContent("None added.");
    expect(inForce).toHaveTextContent("No rules: extraction stores what it finds.");
  });

  // Fails when a caller the server refuses sees the heading, an error or a Retry.
  it("a refused read shows no panel", async () => {
    policy = 403;
    await open();
    expect(reads()).toHaveLength(1);
    expect(panel()).toBeNull();
    expect(screen.queryByText(/Extraction rules/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  // Fails when a viewer who opens the dialog sends a read the server would refuse.
  it("a caller who cannot manage the namespace makes no read", async () => {
    policy = { policy: ADDED, org_policy: ORG_RULES, effective: ADDED, updated_by: "ops" };
    await open("viewer");
    expect(screen.getByTestId("settings-locked")).toBeInTheDocument();
    expect(reads()).toEqual([]);
    expect(panel()).toBeNull();
  });

  // Fails when a server one release behind, which answers no `org_policy`, is shown as
  // an org with no rules.
  it("an older server's answer leaves the org's block out", async () => {
    policy = { policy: ADDED, effective: `${ORG_RULES}\n\n${ADDED}`, updated_by: "ops" };
    await open();
    const rules = panel() as HTMLElement;
    expect(within(rules).queryByText("For the org")).toBeNull();
    expect(within(rules).queryByText("None set.")).toBeNull();
    expect(within(rules).getAllByRole("term")).toHaveLength(2);
    expect(within(rules).getByText(ADDED)).toBeInTheDocument();
  });

  // Fails when a failed read is shown as no rules, or Retry does not read again.
  it("a failed read says so, and Retry reads again", async () => {
    policy = 503;
    await open();
    const rules = panel() as HTMLElement;
    expect(within(rules).getByRole("alert")).toHaveTextContent("Extraction rules could not be read.");
    expect(within(rules).queryByRole("definition")).toBeNull();
    policy = { policy: "", org_policy: ORG_RULES, effective: ORG_RULES, updated_by: "" };
    await userEvent.click(within(rules).getByRole("button", { name: "Retry" }));
    await settle();
    expect(reads()).toHaveLength(2);
    expect(within(panel() as HTMLElement).getByText("None added.")).toBeInTheDocument();
    expect(within(panel() as HTMLElement).queryByRole("alert")).toBeNull();
  });
});
