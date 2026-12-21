/** A settings save that a server a release behind answers without a field it sent shows
 *  the dialog's warning in place of Settings saved, and the field's draft stays typed. The
 *  warning names every such field until a later save of that field is applied. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, fireEvent, render, screen } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import type { NamespaceInfo } from "../api";
import { toast } from "../components/Toast";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const APPROVAL = "Require approval for viewer (read-only) joins too";

const base: NamespaceInfo = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "what the team knows",
  tags: ["billing"],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  daily_cost_cap_usd: 5,
  visibility: "public",
  requires_approval: false,
  created_at: "",
  updated_at: "",
};

// The dialog runs on the real namespace clients over a fake `fetch`. `stored` is what
// namespace.get answers. A register call stores what it sent but the fields in `ignoring`,
// which its answer names in `ignored_args`, as a server a release behind does.
let stored: NamespaceInfo;
let ignoring: string[];
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path === "/v1/namespace.get") return answer({ found: true, ...stored });
  // Every other read of the dialog, from a server without the operation.
  if (path !== "/v1/namespace.register") return answer({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
  const { org: _org, ...body } = JSON.parse(init.body) as Record<string, unknown>;
  const ignored = ignoring.filter((field) => field in body);
  for (const field of ignored) delete body[field];
  stored = { ...stored, ...body };
  return answer({ registered: true, namespace: stored.namespace, updated_at: "", ignored_args: ignored });
});

// The clients are real, so a read or a save is several promise turns: a task later, every
// one of them has run.
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const registered = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === "/v1/namespace.register")
    .map(([, init]) => JSON.parse(init.body) as Record<string, unknown>);

/** The dialog's warning, or null while it shows none. */
const warning = () => screen.queryByText(/^Not applied by this server:/)?.closest('[role="status"]') ?? null;
const line = (fields: string) => `Not applied by this server: ${fields}. Try again after the upgrade.`;

async function open() {
  stored = { ...base };
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [
      {
        namespace: stored.namespace,
        role: "admin",
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });
  render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace={stored.namespace} />);
  await settle();
}

/** Types `text` into the field labelled `label` and blurs it, which commits it. */
async function commit(label: string, text: string) {
  const field = screen.getByLabelText(label);
  fireEvent.change(field, { target: { value: text } });
  fireEvent.blur(field);
  await settle();
}

async function typeDescription(text: string) {
  const field = screen.getByLabelText("Description");
  await userEvent.clear(field);
  await userEvent.type(field, text);
}

beforeEach(() => {
  vi.clearAllMocks();
  ignoring = [];
  resetNamespaceRoleCache();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("NamespaceSettingsDialog fields a server did not apply", () => {
  it("says a field the server ignored was not applied, in place of Settings saved", async () => {
    await open();
    await userEvent.click(screen.getByLabelText(APPROVAL));
    await settle();
    expect(toast).toHaveBeenCalledWith("Settings saved", "ok");
    vi.mocked(toast).mockClear();
    ignoring = ["requires_approval"];
    await userEvent.click(screen.getByLabelText(APPROVAL));
    await settle();
    expect(toast).not.toHaveBeenCalled();
    expect(warning()).toHaveTextContent(line(APPROVAL));
  });

  // Fails when a description the server answered without is toasted as saved, or its
  // draft is reset to the stored text.
  it("keeps a description the server did not apply typed, with the line and no Settings saved", async () => {
    await open();
    ignoring = ["description"];
    await typeDescription("what billing knows");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await settle();
    expect(registered().at(-1)).toMatchObject({ description: "what billing knows" });
    expect(toast).not.toHaveBeenCalled();
    expect(warning()).toHaveTextContent(line("Description"));
    expect(screen.getByLabelText("Description")).toHaveValue("what billing knows");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  // Fails when a later save of another field clears the warning while the description
  // stays typed and unsaved.
  it("keeps naming a field until a save of that field is applied", async () => {
    await open();
    ignoring = ["description"];
    await typeDescription("what billing knows");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await settle();
    await userEvent.click(screen.getByLabelText(APPROVAL));
    await settle();
    expect(toast).toHaveBeenCalledExactlyOnceWith("Settings saved", "ok");
    expect(warning()).toHaveTextContent(line("Description"));
    expect(screen.getByLabelText("Description")).toHaveValue("what billing knows");

    ignoring = [];
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await settle();
    expect(stored.description).toBe("what billing knows");
    expect(warning()).toBeNull();
  });

  // Fails when a child control clears its draft after a save the server answered without.
  it("keeps a per-user cap and a proposal count the server did not apply typed", async () => {
    await open();
    ignoring = ["daily_user_cost_cap_usd", "proposal_policy"];
    await commit("Daily cap per user (USD)", "40");
    await commit("Passed graded runs needed", "3");
    expect(registered().map((body) => [body.daily_user_cost_cap_usd, body.proposal_policy])).toEqual([
      [40, undefined],
      [undefined, { mode: "manual", min_passes: 3, max_fails: 0, reject_after_fails: 0 }],
    ]);
    expect(toast).not.toHaveBeenCalled();
    expect(warning()).toHaveTextContent(line("Daily cap per user (USD) and Proposals"));
    expect(screen.getByLabelText("Daily cap per user (USD)")).toHaveValue(40);
    expect(screen.getByLabelText("Passed graded runs needed")).toHaveValue(3);

    // Applied, the count's draft gives way to the stored count, and only the cap is named.
    ignoring = ["daily_user_cost_cap_usd"];
    await commit("Passed graded runs needed", "4");
    expect(stored.proposal_policy?.min_passes).toBe(4);
    expect(warning()).toHaveTextContent(line("Daily cap per user (USD)"));
  });
});
