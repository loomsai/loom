/** The Stewardship tab's "Weekly reminder" line names the task inbox the namespace's weekly
 *  reminder is posted to. A save is one register call that carries the changed inbox beside
 *  the settings a re-registration would otherwise reset. A role that cannot change the
 *  namespace's settings sees the stored inbox and what changing it needs, and the line says
 *  when reminders are not posted. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import type { MyNamespaceEntry, NamespaceInfo, WhoAmI } from "../../api";
import type { Inbox } from "../../api/tasks";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { StewardshipPanel } from "./Stewardship";

// The register below the line: an empty namespace, read once.
vi.mock("../../api/stewardship", () => ({
  listStewardship: vi.fn(async () => ({
    items: [],
    truncated: false,
    counts: { total: 0 },
    fallback_steward: "",
    fallback_problem: null,
  })),
  getStewardship: vi.fn(),
  assignStewardship: vi.fn(),
  reportCorrection: vi.fn(),
  reviewStewardship: vi.fn(),
}));

const WAIT = { timeout: 5000 };
const NEEDS_ADMIN = "Needs admin on team. An admin of it can grant that.";
const NOT_POSTED = "Reminders are not posted: this inbox does not belong to the namespace.";
const NOT_KEPT = "The setting was not kept. Save again: a server one release behind drops it.";
const TASKS_ONLY = "The reminder shows on the Tasks page and the bell only.";
const WHO_SEES =
  "Everyone who reads this inbox sees how many reviews, proposals, reports and drafts wait, and which accounts should act.";

const base: NamespaceInfo = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "what the team knows",
  tags: ["billing", "support"],
  active: true,
  consolidation_enabled: true,
  conflict_threshold: 0.8,
  daily_cost_cap_usd: 5,
  visibility: "public",
  requires_approval: true,
  capture_generation_io: false,
  reminder_inbox: "",
  created_at: "",
  updated_at: "",
};

const inbox = (name: string, over: Partial<Inbox> = {}): Inbox => ({
  org: "acme",
  inbox: name,
  owner_agent: "triage",
  owner_namespace: "team",
  description: "",
  posters: [],
  accept_disclosure: ["internal"],
  default_lease_seconds: 1800,
  max_attempts: 3,
  max_defers: 5,
  triage_escalate_after_seconds: 14400,
  webhook_url: "https://hooks.example/team",
  created_by: "",
  created_at: "",
  updated_at: "",
  version: 1,
  ...over,
});

// The line runs on the real namespace and inbox clients over a fake `fetch`, so a test
// reads the body the server would receive. `stored` is what namespace.get answers (null
// fails the read) and `owned` what inbox.list answers (null fails it). `register` answers a
// namespace.register; the default stores the inbox it was sent, as the server's row would.
let stored: Partial<NamespaceInfo> | null;
let owned: Inbox[] | null;
type Register = (body: Record<string, unknown>) => Response | Promise<Response>;
const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const keeps: Register = (body) => {
  stored = { ...stored, reminder_inbox: body.reminder_inbox as string };
  return answer({ registered: true, namespace: "team", updated_at: "" });
};
let register: Register;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  if (path === "/v1/namespace.get")
    return stored ? answer({ found: true, ...stored }) : answer({ detail: "no answer" }, 503);
  if (path === "/v1/inbox.list") return owned ? answer({ inboxes: owned }) : answer({ detail: "no answer" }, 503);
  if (path !== "/v1/namespace.register") throw new Error(`unexpected call: ${path}`);
  return register(JSON.parse(init.body) as Record<string, unknown>);
});

const sent = (op: string) =>
  fetchMock.mock.calls
    .filter(([path]) => path === `/v1/${op}`)
    .map(([, init]) => JSON.parse(init.body) as Record<string, unknown>);
const registered = () => sent("namespace.register");

// The clients are real, so a read or a save is several promise turns: a task later, every
// one of them has run.
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};

async function open(
  info: Partial<NamespaceInfo> | null = {},
  inboxes: Inbox[] | null = [inbox("ops"), inbox("alerts")],
  role: MyNamespaceEntry["role"] = "admin",
) {
  stored = info && { ...base, ...info };
  owned = inboxes;
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [
        {
          namespace: "team",
          role,
          status: "active",
          visibility: "private",
          description: "",
          joined_at: null,
          is_new: false,
        },
      ],
      inspectedMemoryKey: null,
    });
  });
  const view = render(<StewardshipPanel />);
  await screen.findByText("No stewards yet", undefined, WAIT);
  await settle();
  return view;
}

const selector = () => screen.getByLabelText("Reminder inbox");
const save = () => screen.getByRole("button", { name: "Save" });
const turnOff = () => screen.queryByRole("button", { name: "Turn off" });

// Click UI's Select opens its options in a popover dialog, the last one open.
async function pick(option: string) {
  await userEvent.click(selector());
  const options = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
  await userEvent.click(await within(options).findByText(option, undefined, WAIT));
  await settle();
}

beforeEach(() => {
  vi.clearAllMocks();
  register = keeps;
  resetNamespaceRoleCache();
  window.history.replaceState(null, "", "/admin/review_queue?tab=stewardship");
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
});

describe("the Stewardship tab's weekly reminder", () => {
  // Fails when the save drops the owner or the tags, resets a setting, or sends a second request.
  it("saving sends one namespace.register with reminder_inbox and the stored fields", async () => {
    const { container } = await open();
    expect(screen.getByText("Weekly reminder: Off")).toBeInTheDocument();
    expect(screen.getByText(WHO_SEES)).toBeInTheDocument();
    // Nothing is picked yet, and nothing is stored to turn off.
    expect(save()).toBeDisabled();
    expect(turnOff()).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    await pick("ops");
    expect(save()).toBeEnabled();
    await userEvent.click(save());
    await settle();

    expect(registered()).toHaveLength(1);
    const body = registered()[0];
    expect(body).toMatchObject({
      org: "acme",
      namespace: "team",
      owner_email: "owner@example.com",
      description: "what the team knows",
      visibility: "public",
      tags: ["billing", "support"],
      active: true,
      daily_cost_cap_usd: 5,
      consolidation_enabled: true,
      conflict_threshold: 0.8,
      requires_approval: true,
      capture_generation_io: false,
      reminder_inbox: "ops",
    });
    // A setting the register keeps when it is omitted is not sent.
    for (const kept of ["curator_mode", "proposal_policy", "budget_alert_inbox", "daily_user_cost_cap_usd"])
      expect(body).not.toHaveProperty(kept);
    // The row is read before the send and again after it; the stored inbox is on screen.
    expect(sent("namespace.get")).toHaveLength(3);
    expect(screen.getByText("Weekly reminder: ops")).toBeInTheDocument();
    expect(save()).toBeDisabled();
    expect(turnOff()).not.toBeNull();
    expect(screen.queryByText(NOT_KEPT)).toBeNull();
  });

  // Fails when Turn off omits the field (which keeps the inbox) or sends the stored name.
  it("turn off sends an empty reminder_inbox", async () => {
    await open({ reminder_inbox: "ops" });
    expect(screen.getByText("Weekly reminder: ops")).toBeInTheDocument();
    await userEvent.click(turnOff() as HTMLElement);
    await settle();
    expect(registered()).toHaveLength(1);
    expect(registered()[0]).toMatchObject({ reminder_inbox: "", owner_email: "owner@example.com" });
    expect(screen.getByText("Weekly reminder: Off")).toBeInTheDocument();
    expect(turnOff()).toBeNull();
  });

  // Fails when the control is hidden from a role that cannot save, or sends its click.
  it("a viewer sees the stored inbox and the control unavailable with the admin role named", async () => {
    const { container } = await open({ reminder_inbox: "ops" }, undefined, "viewer");
    expect(screen.getByText("Weekly reminder: ops")).toBeInTheDocument();
    expect(screen.getByText(WHO_SEES)).toBeInTheDocument();
    expect(selector()).toBeDisabled();
    expect(selector()).toHaveAccessibleDescription(NEEDS_ADMIN);
    for (const button of [save(), turnOff() as HTMLElement]) {
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(NEEDS_ADMIN);
      await userEvent.click(button);
    }
    await settle();
    expect(registered()).toHaveLength(0);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a namespace without an inbox offers an empty selector, or no way to register one.
  it("a namespace with no inbox says so and links to the Tasks page", async () => {
    await open({}, []);
    expect(screen.getByText("This namespace owns no inbox.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Reminder inbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Register an inbox on the Tasks page" }));
    expect(useStore.getState().view).toBe("tasks");
  });

  // Fails when a stored inbox the namespace no longer owns reads as one that gets reminders.
  it("an inbox that is not the namespace's says reminders are not posted", async () => {
    await open({ reminder_inbox: "gone" }, [inbox("ops")]);
    expect(screen.getByText(NOT_POSTED)).toBeInTheDocument();
    expect(selector()).toHaveTextContent("gone (not this namespace's)");
    // Turn off is how the stale name is cleared.
    expect(turnOff()).not.toBeNull();
    expect(screen.queryByText(TASKS_ONLY)).toBeNull();
  });

  // Fails when a list that may be cut is read as proof that the inbox is not the namespace's.
  it("a list of 200 inboxes without the stored one says nothing", async () => {
    await open(
      { reminder_inbox: "later" },
      Array.from({ length: 200 }, (_, i) => inbox(`inbox-${i}`)),
    );
    expect(screen.getByText("Weekly reminder: later")).toBeInTheDocument();
    expect(screen.queryByText(NOT_POSTED)).toBeNull();
    expect(selector()).toHaveTextContent("later");
    expect(selector()).not.toHaveTextContent("not this namespace's");
  });

  // Fails when an inbox that notifies nobody outside Loom reads as one that does.
  it("an inbox without a webhook says where the reminder shows", async () => {
    await open({ reminder_inbox: "ops" }, [inbox("ops", { webhook_url: "" }), inbox("alerts")]);
    expect(screen.getByText(TASKS_ONLY)).toBeInTheDocument();
    cleanup();
    await open({ reminder_inbox: "alerts" }, [inbox("ops", { webhook_url: "" }), inbox("alerts")]);
    expect(screen.queryByText(TASKS_ONLY)).toBeNull();
  });

  // Fails when a save a server dropped reads as kept.
  it("a save whose re-read differs says the setting was not kept", async () => {
    await open();
    // A server one release behind accepts the register and stores no inbox.
    register = () => answer({ registered: true, namespace: "team", updated_at: "" });
    await pick("ops");
    await userEvent.click(save());
    await settle();
    expect(registered()).toHaveLength(1);
    expect(screen.getByText(NOT_KEPT)).toBeInTheDocument();
    expect(screen.getByText("Weekly reminder: Off")).toBeInTheDocument();
    // The pick stays, to save again.
    expect(selector()).toHaveTextContent("ops");
    expect(save()).toBeEnabled();
  });

  // Fails when a re-read that carries no field removes the line and the message with it.
  it("a save whose re-read carries no field keeps the line and says the setting was not kept", async () => {
    await open();
    // A replica one release behind stores no inbox and answers namespace.get without the field.
    register = () => {
      stored = { ...stored, reminder_inbox: undefined };
      return answer({ registered: true, namespace: "team", updated_at: "" });
    };
    await pick("ops");
    await userEvent.click(save());
    await settle();
    expect(registered()).toHaveLength(1);
    expect(screen.getByText(NOT_KEPT)).toBeInTheDocument();
    expect(screen.getByText("Weekly reminder: Off")).toBeInTheDocument();
    expect(selector()).toHaveTextContent("ops");
    expect(save()).toBeEnabled();
  });

  // Fails when a save that went through reads as refused because the read after it failed.
  it("a failed read after a save says the setting could not be read", async () => {
    await open();
    await pick("ops");
    let kept: Partial<NamespaceInfo> | null = null;
    register = (body) => {
      const done = keeps(body);
      kept = stored;
      stored = null;
      return done;
    };
    await userEvent.click(save());
    await settle();
    expect(registered()).toHaveLength(1);
    expect(screen.getByText("The reminder setting could not be read.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    stored = kept;
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await settle();
    expect(screen.getByText("Weekly reminder: ops")).toBeInTheDocument();
    expect(registered()).toHaveLength(1);
  });

  // Fails when the line offers a setting the server would ignore.
  it("a server that sends no reminder_inbox shows no line", async () => {
    await open({ reminder_inbox: undefined });
    expect(sent("namespace.get")).toHaveLength(1);
    expect(screen.queryByText(/Weekly reminder/)).toBeNull();
    expect(screen.queryByText(WHO_SEES)).toBeNull();
    // The register under it is drawn as before.
    expect(screen.getByText(/Fallback steward/)).toBeInTheDocument();
  });

  // Fails when a failed read of the setting hides the register, or cannot be retried.
  it("a failed read of the setting says so with Retry and leaves the register", async () => {
    await open(null);
    expect(screen.getByText("The reminder setting could not be read.")).toBeInTheDocument();
    expect(screen.getByText(/Fallback steward/)).toBeInTheDocument();
    stored = { ...base, reminder_inbox: "ops" };
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await settle();
    expect(screen.getByText("Weekly reminder: ops")).toBeInTheDocument();
  });

  // Fails when a failed inbox read hides the stored inbox or the way to turn it off.
  it("a failed read of the inboxes keeps the stored inbox and offers Retry", async () => {
    await open({ reminder_inbox: "ops" }, null);
    expect(screen.getByText("Weekly reminder: ops")).toBeInTheDocument();
    expect(screen.getByText("The namespace's inboxes could not be read.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Reminder inbox")).toBeNull();
    expect(turnOff()).not.toBeNull();
    owned = [inbox("ops")];
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await settle();
    expect(selector()).toHaveTextContent("ops");
  });

  // Fails when a refused save shows the picked inbox as stored, hides the server's words,
  // leaves Save dead, or lets a second press send a second register.
  it("a failed save keeps the stored inbox on screen", async () => {
    await open();
    await pick("ops");
    register = () => answer({ detail: "reminder_inbox: ops is not an inbox of team" }, 422);
    await userEvent.click(save());
    await settle();
    expect(registered()).toHaveLength(1);
    expect(screen.getByText("Weekly reminder: Off")).toBeInTheDocument();
    const refused = screen.getByRole("alert").textContent ?? "";
    expect(refused).not.toBe("");
    expect(save()).toBeEnabled();

    register = () => answer({ detail: "no answer" }, 503);
    await userEvent.click(save());
    await settle();
    expect(registered()).toHaveLength(2);
    expect(screen.getByText("Weekly reminder: Off")).toBeInTheDocument();
    const unanswered = screen.getByRole("alert").textContent ?? "";
    expect(unanswered).not.toBe("");
    expect(unanswered).not.toBe(refused);
    expect(save()).toBeEnabled();

    // Two presses while a save is out: the register is sent once.
    let release: (r: Response) => void = () => undefined;
    register = () => new Promise<Response>((resolve) => void (release = resolve));
    fireEvent.click(save());
    fireEvent.click(save());
    await waitFor(() => expect(registered()).toHaveLength(3));
    expect(save()).toHaveAttribute("aria-busy", "true");
    fireEvent.click(save());
    await settle();
    expect(registered()).toHaveLength(3);
    stored = { ...stored, reminder_inbox: "ops" };
    await act(async () => release(answer({ registered: true, namespace: "team", updated_at: "" })));
    await settle();
    expect(registered()).toHaveLength(3);
    expect(screen.getByText("Weekly reminder: ops")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
