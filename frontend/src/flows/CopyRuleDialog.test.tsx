import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, listMine, type MyNamespaceEntry } from "../api";
import { setCopyRule, type CopyRule } from "../api/copyRules";
import { ToastViewport } from "../components/Toast";
import { useStore } from "../lib/state";
import { repositoryText } from "../test/opNames";
import { CopyRuleDialog, REFUSED_FIELD } from "./CopyRuleDialog";

// The copy rule dialog: what Add and Revise send, what Save needs first, which namespaces
// a new rule may read, and where a refusal is said.

vi.mock("../api/copyRules", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/copyRules")>()),
  setCopyRule: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(),
}));

const entry = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});

const RUNBOOKS: CopyRule = {
  rule_id: "runbooks",
  from_namespace: "ops",
  conditions: { key_prefix: "runbooks/", tags_all: ["reviewed"] },
  enabled: true,
  revision: 3,
  owner: "olga@example.com",
  created_at: "2026-03-04T10:00:00",
  updated_at: "2026-03-05T10:00:00",
  readable: true,
};

const onSaved = vi.fn();
const onClose = vi.fn();

function open(rule: CopyRule | null, rules: CopyRule[] = []) {
  return render(
    <>
      <CopyRuleDialog rule={rule} rules={rules} onClose={onClose} onSaved={onSaved} />
      <ToastViewport />
    </>,
  );
}

type User = ReturnType<typeof userEvent.setup>;

/** Pick `option` in the select labelled `label`. */
async function pick(user: User, label: string, option: string) {
  const select = await screen.findByLabelText(label);
  await waitFor(() => expect(select).not.toHaveAttribute("data-disabled"));
  await user.click(select);
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await user.click(await within(options).findByText(option));
}

/** The names the open From select offers. */
async function offered(user: User): Promise<string[]> {
  const select = await screen.findByLabelText("From");
  await waitFor(() => expect(select).not.toHaveAttribute("data-disabled"));
  await user.click(select);
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await within(options).findByText("ops");
  // Click UI's option is a plain element that carries its value.
  const names = [...options.querySelectorAll("[data-value]")].map((o) => o.getAttribute("data-value") ?? "");
  await user.keyboard("{Escape}");
  return names;
}

const save = (user: User, label = "Add copy rule") => user.click(screen.getByRole("button", { name: label }));

describe("CopyRuleDialog", () => {
  beforeEach(() => {
    useStore.setState({
      whoami: { authenticated: true, subject: "olga@example.com", org: "acme", roles: ["USER"] },
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    });
    vi.mocked(listMine).mockResolvedValue([
      entry("team", { role: "writer" }),
      entry("ops"),
      entry("platform", { role: "admin" }),
      entry("waiting", { status: "pending" }),
      entry("col-research", { kind: "collection", title: "Research" }),
      entry("col-mine", { kind: "personal" }),
    ]);
    vi.mocked(setCopyRule).mockImplementation(async (_id, body) => ({
      rule: { ...RUNBOOKS, ...body, revision: 1 },
      revised: true,
    }));
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if an agent or an update window alone can be saved: the rule would select
  // everything one agent wrote, or a whole namespace.
  it("save needs a selecting condition", async () => {
    const user = userEvent.setup();
    open(null);
    await user.type(screen.getByLabelText("Name"), "from-ops");
    await pick(user, "From", "ops");
    await user.type(screen.getByLabelText("From agent"), "planner");
    await user.type(screen.getByLabelText("Updated in the last (days)"), "30");
    const needs = "Choose at least one of type, key, tags, pinned or verified.";
    // The group's error shows from the first Save on, not while the form is being filled.
    expect(screen.queryByText(needs)).toBeNull();
    await save(user);
    expect(await screen.findByText(needs)).toBeInTheDocument();
    expect(vi.mocked(setCopyRule)).not.toHaveBeenCalled();

    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));
    expect(screen.queryByText(needs)).toBeNull();
    await save(user);
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setCopyRule).mock.calls[0][1].conditions).toEqual({
      pinned: true,
      updated_within_days: 30,
      agent: "planner",
    });
  });

  // Fails if a rule could read the namespace it writes into, a collection or a namespace
  // the caller only asked to join, or if Revise lets the source or the name change.
  it("the source excludes this namespace and collections, and is fixed on revise", async () => {
    const user = userEvent.setup();
    const view = open(null);
    expect(await offered(user)).toEqual(["ops", "platform"]);
    expect(vi.mocked(listMine)).toHaveBeenCalledWith("acme");
    view.unmount();
    vi.mocked(listMine).mockClear();

    open(RUNBOOKS, [RUNBOOKS]);
    const source = screen.getByLabelText("From");
    expect(source).toHaveValue("ops");
    expect(source).toHaveAttribute("readonly");
    expect(source).toHaveAccessibleDescription("A rule keeps its source. To read another namespace, add another rule.");
    expect(screen.getByLabelText("Name")).toHaveValue("runbooks");
    expect(screen.getByLabelText("Name")).toHaveAttribute("readonly");
    // A fixed source needs no list of namespaces.
    expect(vi.mocked(listMine)).not.toHaveBeenCalled();
  });

  // Fails if Add sends `enabled`, or closes without saying the rule is paused.
  it("a new rule is saved paused", async () => {
    const user = userEvent.setup();
    open(null);
    await user.type(screen.getByLabelText("Name"), "from-ops");
    await pick(user, "From", "ops");
    await pick(user, "Type", "decision");
    await user.type(screen.getByLabelText("Key starts with"), "team/");
    await user.type(screen.getByRole("textbox", { name: "Add a tag it must have" }), "reviewed{Enter}");
    await user.type(screen.getByRole("textbox", { name: "Add a tag it may have" }), "public{Enter}");
    await user.click(screen.getByRole("checkbox", { name: "Verified by another person only" }));
    await save(user);
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setCopyRule).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      {
        rule_id: "from-ops",
        from_namespace: "ops",
        conditions: {
          memory_type: "decision",
          key_prefix: "team/",
          tags_all: ["reviewed"],
          tags_any: ["public"],
          verified: true,
        },
        enabled: false,
      },
    ]);
    expect(await screen.findByText("Saved paused. Enable it when you are ready to run it.")).toBeInTheDocument();
    expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({ rule_id: "from-ops", enabled: false }));
  });

  // Fails if a name the server would refuse, or one a listed rule holds, reaches it.
  it("checks the name as it is typed", async () => {
    const user = userEvent.setup();
    open(null, [RUNBOOKS]);
    const name = screen.getByLabelText("Name");
    await user.type(name, "From Ops");
    expect(name).toHaveAttribute("aria-invalid", "true");
    expect(name).toHaveAccessibleDescription(/lower-case letters, digits, _ and -/);
    await user.clear(name);
    await user.type(name, "runbooks");
    expect(name).toHaveAccessibleDescription("This namespace already has a rule with this name.");
    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));
    await save(user);
    // Nothing is sent, and the source is asked for too.
    expect(await screen.findByText("Choose the namespace to read.")).toBeInTheDocument();
    expect(vi.mocked(setCopyRule)).not.toHaveBeenCalled();
  });

  // Fails if Revise pauses or enables the rule, or changed conditions are saved without
  // naming the revision they make.
  it("revise keeps the enabled state and names the next revision", async () => {
    vi.mocked(setCopyRule).mockImplementation(async (_id, body) => ({
      rule: { ...RUNBOOKS, ...body, revision: 4 },
      revised: true,
    }));
    const user = userEvent.setup();
    open(RUNBOOKS, [RUNBOOKS]);
    const next = "Saving raises the rule to revision 4.";
    // The stored conditions fill the fields, and nothing has changed yet.
    expect(screen.getByLabelText("Key starts with")).toHaveValue("runbooks/");
    expect(screen.getByRole("button", { name: "Remove reviewed" })).toBeInTheDocument();
    expect(screen.queryByText(next)).toBeNull();
    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));
    expect(screen.getByRole("status")).toHaveTextContent(next);
    await save(user, "Save changes");
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setCopyRule).mock.calls[0][1]).toEqual({
      rule_id: "runbooks",
      from_namespace: "ops",
      conditions: { key_prefix: "runbooks/", tags_all: ["reviewed"], pinned: true },
      enabled: true,
    });
    expect(await screen.findByText("runbooks saved at revision 4")).toBeInTheDocument();
    expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({ revision: 4, enabled: true }));
  });

  // Fails if Revise trims a stored key prefix or agent: with no edit to the field, a save
  // would store another prefix, one that other keys start with too.
  it("revise sends a stored key prefix and agent as they are stored", async () => {
    const spaced: CopyRule = { ...RUNBOOKS, conditions: { key_prefix: "release ", agent: " planner" } };
    const user = userEvent.setup();
    open(spaced, [spaced]);
    expect(screen.getByLabelText("Key starts with")).toHaveValue("release ");
    expect(screen.getByLabelText("From agent")).toHaveValue(" planner");
    // Nothing is edited, so the dialog names no next revision.
    expect(screen.queryByText(/Saving raises the rule/)).toBeNull();
    await save(user, "Save changes");
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setCopyRule).mock.calls[0][1].conditions).toEqual(spaced.conditions);
  });

  const DAILY = { every_hours: 24, revision: 3, consented_at: "2026-03-06T09:00:00", live: true };
  const SCHEDULED: CopyRule = { ...RUNBOOKS, schedule: DAILY };
  const ENDS = "Editing the conditions turns the schedule off";

  // Fails if the owner of a scheduled rule revises it without being told the schedule ends,
  // or a rule with no schedule, or a new one, is told so.
  it("revising a scheduled rule says the schedule turns off", () => {
    open(SCHEDULED, [SCHEDULED]);
    expect(screen.getByText(ENDS)).toBeInTheDocument();
    cleanup();
    // A paused rule keeps its schedule, and loses it the same way.
    const paused: CopyRule = { ...RUNBOOKS, enabled: false, schedule: { ...DAILY, live: false } };
    open(paused, [paused]);
    expect(screen.getByText(ENDS)).toBeInTheDocument();
    cleanup();
    for (const rule of [RUNBOOKS, { ...RUNBOOKS, schedule: null }, null]) {
      open(rule, []);
      expect(screen.queryByText(ENDS)).toBeNull();
      cleanup();
    }
  });

  // Fails if a save from the dialog names a schedule: the server keeps the stored one for a
  // save that leaves it out, and a consent is given in the preview alone.
  it("a save from the dialog sends no schedule", async () => {
    const user = userEvent.setup();
    open(SCHEDULED, [SCHEDULED]);
    await save(user, "Save changes");
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    // The keys the body holds, so a schedule sent as undefined is not missed.
    const keys = () => Object.keys(vi.mocked(setCopyRule).mock.calls[0][1]).sort();
    expect(keys()).toEqual(["conditions", "enabled", "from_namespace", "rule_id"]);
    expect(vi.mocked(setCopyRule).mock.calls[0][1]).toMatchObject({ rule_id: "runbooks", enabled: true });
    cleanup();
    vi.mocked(setCopyRule).mockClear();
    // Nor does a save that changes the conditions.
    open(SCHEDULED, [SCHEDULED]);
    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));
    await save(user, "Save changes");
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    expect(keys()).toEqual(["conditions", "enabled", "from_namespace", "rule_id"]);
  });

  // Fails if a failed read of the caller's namespaces is worded as having none, or the
  // dialog asks for a choice it does not offer.
  it("says a failed read of the namespaces under From", async () => {
    vi.mocked(listMine).mockRejectedValue(new TypeError("Failed to fetch"));
    const user = userEvent.setup();
    open(null);
    const source = screen.getByLabelText("From");
    await waitFor(() => expect(source).toHaveAccessibleDescription("Lost connection to Loom."));
    expect(source).toHaveAttribute("aria-invalid", "true");
    expect(source).toBeDisabled();
    expect(source).toHaveTextContent("Couldn't load namespaces");
    expect(screen.queryByText("No other namespace you can read")).toBeNull();
    // Save stores nothing, and still says the read failed.
    await user.type(screen.getByLabelText("Name"), "from-ops");
    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));
    await save(user);
    expect(screen.queryByText("Choose the namespace to read.")).toBeNull();
    expect(source).toHaveAccessibleDescription("Lost connection to Loom.");
    expect(vi.mocked(setCopyRule)).not.toHaveBeenCalled();
  });

  // Fails if a refusal about the source or the name is said away from its field, or one
  // about neither is put on a field.
  it("a refusal is worded on its field", async () => {
    const user = userEvent.setup();
    open(null);
    const name = screen.getByLabelText("Name");
    await user.type(name, "from-ops");
    await pick(user, "From", "ops");
    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));

    // The caller cannot read the source.
    vi.mocked(setCopyRule).mockRejectedValueOnce(
      new ApiError({
        status: 403,
        code: "AUTH_INSUFFICIENT",
        message: "'olga@example.com' cannot read 'acme/ops'; cannot copy from it",
      }),
    );
    await save(user);
    const source = screen.getByLabelText("From");
    await waitFor(() => expect(source).toHaveAttribute("aria-invalid", "true"));
    expect(source).toHaveAccessibleDescription(/cannot read 'acme\/ops'; cannot copy from it/);
    expect(name).not.toHaveAttribute("aria-invalid");
    expect(screen.queryByRole("alert")).toBeNull();

    // Another person's rule holds the name.
    vi.mocked(setCopyRule).mockRejectedValueOnce(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "another person owns this copy rule" }),
    );
    await save(user);
    await waitFor(() => expect(name).toHaveAttribute("aria-invalid", "true"));
    expect(name).toHaveAccessibleDescription(/another person owns this copy rule/);
    expect(source).not.toHaveAttribute("aria-invalid");

    // The namespace holds its 100 rules: about no field.
    vi.mocked(setCopyRule).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "a namespace holds at most 100 copy rules: delete one first",
      }),
    );
    await save(user);
    expect(await screen.findByRole("alert")).toHaveTextContent(/at most 100 copy rules: delete one first/);
    expect(name).not.toHaveAttribute("aria-invalid");
    // A server that does not serve copy rules: the one line, not an error's words.
    vi.mocked(setCopyRule).mockRejectedValueOnce(new ApiError({ status: 404, code: "NOT_FOUND", message: "no op" }));
    await save(user);
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Copy rules are not available on this deployment yet."),
    );
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Add copy rule" })).toBeInTheDocument();
  });

  // Fails if one number alone is sent as no condition (the rule would be saved wider than
  // its owner typed), or if a number past the server's bounds reaches it.
  it("served to needs both numbers", async () => {
    const user = userEvent.setup();
    open(null);
    await user.type(screen.getByLabelText("Name"), "from-ops");
    await pick(user, "From", "ops");
    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));
    const readers = screen.getByLabelText("Served to at least (readers)");
    const days = screen.getByLabelText("in the last (days)");
    await user.type(readers, "3");
    // The other number is still to be typed: nothing is said before the first Save.
    expect(readers).not.toHaveAttribute("aria-invalid");
    expect(days).not.toHaveAttribute("aria-invalid");
    await save(user);
    expect(readers).toHaveAccessibleDescription("Give both numbers, or leave both empty.");
    expect(days).toHaveAttribute("aria-invalid", "true");
    await user.type(days, "91");
    await save(user);
    expect(readers).toHaveAccessibleDescription("Enter 1 to 20 readers and 1 to 90 days.");
    expect(vi.mocked(setCopyRule)).not.toHaveBeenCalled();

    await user.clear(days);
    await user.type(days, "30");
    expect(readers).not.toHaveAttribute("aria-invalid");
    await save(user);
    await waitFor(() => expect(vi.mocked(setCopyRule)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setCopyRule).mock.calls[0][1].conditions).toEqual({
      pinned: true,
      served_to: { readers: 3, within_days: 30 },
    });
  });

  // Fails if the refusal of a served-to rule while read receipts are off is said under the
  // form, away from the two numbers it is about.
  it("a refusal for receipts off shows on the field", async () => {
    const user = userEvent.setup();
    open(null);
    await user.type(screen.getByLabelText("Name"), "from-ops");
    await pick(user, "From", "ops");
    await user.click(screen.getByRole("checkbox", { name: "Pinned only" }));
    const readers = screen.getByLabelText("Served to at least (readers)");
    await user.type(readers, "3");
    await user.type(screen.getByLabelText("in the last (days)"), "30");
    vi.mocked(setCopyRule).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "a served_to condition needs read receipts, which are turned off on this deployment",
      }),
    );
    await save(user);
    await waitFor(() => expect(readers).toHaveAttribute("aria-invalid", "true"));
    expect(readers).toHaveAccessibleDescription(/needs read receipts, which are turned off on this deployment/);
    expect(screen.getByLabelText("Name")).not.toHaveAttribute("aria-invalid");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onSaved).not.toHaveBeenCalled();
    // Changing the condition takes the refusal off the field.
    await user.clear(readers);
    expect(readers).not.toHaveAccessibleDescription(/needs read receipts/);
  });

  // Fails if the server rewords a refusal the dialog places on a field: it would then be
  // said under the form instead.
  it("places a refusal by the server's own words", async () => {
    const handlers = await repositoryText("server", "memory/app/copy_rules.py");
    if (handlers === null) return; // a frontend-only checkout has no server tree
    for (const words of Object.values(REFUSED_FIELD)) expect(handlers, words).toContain(words);
  });
});
