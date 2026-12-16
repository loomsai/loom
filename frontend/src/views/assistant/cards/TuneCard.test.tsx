// The tune card's apply: a guide or category draft is ticked, "Apply selected" shows the
// ticked drafts once with what can be undone, and its confirm sends them by id in one
// namespace.tune_apply under one idempotency key. Each draft then shows what the answer
// said; an applied guide draft is undone with its previous text. Every call here goes
// through the dashboard's own request path to a stubbed fetch, so the header and the body
// are the ones a server receives.
import { cleanup, render, screen, waitFor, within } from "../../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, NamespaceTune, TuneApplyResult, TuneProposal, WhoAmI } from "../../../api";
import { ConfirmViewport } from "../../../components/ConfirmDialog";
import { ToastViewport } from "../../../components/Toast";
import { resetNamespaceRoleCache } from "../../../lib/namespaceRole";
import { useStore } from "../../../lib/state";
import { axeViolations } from "../../../test/axe";
import { InsightsHarness, resetInsights } from "../../../test/insights";
import { useChat, type Turn } from "../chatStore";

vi.mock("../../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../api")>()),
  listMine: vi.fn(async () => []),
  isAuthDisabled: () => false,
}));

const draft = (over: Partial<TuneProposal>): TuneProposal => ({
  id: "0000000000000000",
  target: "namespace.category",
  scope: "namespace dev/team",
  title: "A draft",
  rationale: "Why.",
  current: "",
  current_revision: null,
  proposed: "billing",
  evidence: { finding_codes: [], supporting_count: 1, supporting: [], counter_count: null },
  affected_agents: [],
  affected_agents_total: 0,
  effect: "future",
  historical: "",
  limits: "",
  apply: {
    op: "namespace.register_category",
    via: "op",
    args: {
      org: "dev",
      namespace: "team",
      name: "billing",
      description: "Memories tagged billing.",
      if_match_sha256: "absent",
    },
    args_complete: true,
    required_role: "writer",
    guard: "The name must still be unregistered.",
  },
  ...over,
});
const BILLING = draft({ id: "aaaaaaaaaaaaaaa1", title: "Register billing" });
const ALERTS = draft({
  id: "aaaaaaaaaaaaaaa2",
  title: "Register alerts",
  proposed: "alerts",
  apply: {
    ...BILLING.apply,
    args: { ...BILLING.apply.args, name: "alerts", description: "Memories tagged alerts." },
  },
});
const GUIDE = draft({
  id: "bbbbbbbbbbbbbbb1",
  target: "namespace.guide",
  title: "Name the prefixes",
  current: "old guide\nsecond line",
  current_revision: 2,
  proposed: "old guide\nnew line",
  apply: {
    op: "namespace.guide_set",
    via: "op",
    args: { org: "dev", namespace: "team", content: "old guide\nnew line", expected_revision: 2, note: "n" },
    args_complete: true,
    required_role: "writer",
    guard: "",
  },
});
const CHUNKING = draft({
  id: "ccccccccccccccc1",
  target: "settings.knowledge_chunking",
  title: "Chunk smaller",
  apply: {
    op: "LOOM_KNOWLEDGE_CHUNK_SIZE",
    via: "environment",
    args: { LOOM_KNOWLEDGE_CHUNK_SIZE: "800" },
    args_complete: true,
    required_role: "platform_admin",
    guard: "",
  },
});
const INSTRUCTIONS = draft({
  id: "ddddddddddddddd1",
  target: "extraction_instructions.request",
  title: "Keep ticket numbers",
  apply: {
    op: "memory.set_from_messages",
    via: "op",
    args: { instructions: "Keep ticket numbers." },
    args_complete: false,
    required_role: "writer",
    guard: "",
  },
});
const TUNE: NamespaceTune = {
  org: "dev",
  namespace: "team",
  computed_at: "2026-09-19T08:00:00Z",
  proposals: [BILLING, ALERTS, GUIDE, CHUNKING, INSTRUCTIONS],
  guide_revision: 2,
  categories_registered: 0,
  extraction_policy: null,
  extraction_policy_unavailable: "",
  skipped: [],
  model_used: false,
};

const result = (p: TuneProposal, over: Partial<TuneApplyResult>): TuneApplyResult => ({
  id: p.id,
  target: p.target,
  status: "applied",
  code: "",
  detail: "",
  revision: null,
  undo: null,
  ...over,
});
const GUIDE_APPLIED = result(GUIDE, {
  detail: "The guide is at revision 3.",
  revision: 3,
  undo: { op: "namespace.guide_set", restore_revision: 2, expected_revision: 3 },
});

type Call = { path: string; body: Record<string, unknown>; key: string | null };
let calls: Call[] = [];
/** What the stubbed server answers each op with; a function that throws is a lost connection. */
let serve: Record<string, (body: Record<string, unknown>) => unknown> = {};
const sentTo = (path: string) => calls.filter((c) => c.path === path);
const APPLY = "/v1/namespace.tune_apply";
const GUIDE_SET = "/v1/namespace.guide_set";

const row = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const writer: WhoAmI = { authenticated: true, subject: "ada", org: "dev", roles: ["USER"], namespaces: ["team"] };

beforeEach(() => {
  resetInsights();
  resetNamespaceRoleCache();
  calls = [];
  serve = { "/v1/namespace.tune": () => TUNE };
  useStore.setState({
    authed: true,
    whoami: writer,
    myNamespaces: [row("writer")],
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    view: "memories",
  });
  localStorage.setItem("loom_token_v1", "session-token");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      calls.push({ path: url, body, key: new Headers(init.headers).get("Idempotency-Key") });
      const answer = serve[url];
      if (!answer) throw new Error(`no answer set for ${url}`);
      return new Response(JSON.stringify(await answer(body)), { status: 200 });
    }),
  );
});
afterEach(() => {
  cleanup();
  resetInsights();
  vi.unstubAllGlobals();
  localStorage.clear();
});

/** The tune starter's card, read now. */
async function openTune() {
  render(
    <>
      <InsightsHarness />
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );
  await userEvent.click(await screen.findByRole("button", { name: "What could be improved here?" }));
  await screen.findByTestId("assistant-review");
  return screen.getByTestId("assistant-card");
}
const tickBox = (card: HTMLElement, p: TuneProposal) => within(card).getByRole("checkbox", { name: p.title });
const draftOf = (card: HTMLElement, p: TuneProposal) => within(card).getByRole("listitem", { name: p.title });
/** Ticks the drafts and opens the review dialog. */
async function review(card: HTMLElement, ...drafts: TuneProposal[]) {
  for (const p of drafts) await userEvent.click(tickBox(card, p));
  await userEvent.click(within(card).getByRole("button", { name: `Apply selected (${drafts.length})` }));
  return screen.findByRole("dialog");
}
const confirm = (dialog: HTMLElement) => userEvent.click(within(dialog).getByRole("button", { name: "Apply" }));

describe("the tune card's apply", () => {
  it("applies the ticked drafts in one call", async () => {
    serve[APPLY] = () => ({ results: [result(BILLING, {}), GUIDE_APPLIED] });
    const card = await openTune();
    // With nothing ticked the button stays focusable and says why it does nothing.
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    expect(apply).toHaveAccessibleDescription("No draft is ticked.");
    await userEvent.click(apply);
    expect(screen.queryByRole("dialog")).toBeNull();
    const dialog = await review(card, BILLING, GUIDE);
    expect(within(dialog).getByText("Apply 2 drafts to team?")).toBeInTheDocument();
    // Nothing is sent before the confirm.
    expect(sentTo(APPLY)).toEqual([]);
    await confirm(dialog);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const sent = sentTo(APPLY);
    expect(sent).toHaveLength(1);
    // The ticked drafts by id and revision: the unticked category is absent, and no draft
    // carries a value or an argument.
    expect(sent[0].body.proposals).toEqual([
      { target: "namespace.category", id: BILLING.id, current_revision: null },
      { target: "namespace.guide", id: GUIDE.id, current_revision: 2 },
    ]);
    expect(Object.keys(sent[0].body).sort()).toEqual(
      ["consumer", "max_category_proposals", "min_rows", "namespace", "org", "proposals"].sort(),
    );
    expect(sent[0].body).toMatchObject({ org: "dev", namespace: "team" });
    expect(sent[0].key).toMatch(/^[0-9a-f]{32}$/);
  });

  it("makes its key without randomUUID, which a page outside a secure context lacks", async () => {
    vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto), randomUUID: undefined });
    serve[APPLY] = () => ({ results: [result(BILLING, {})] });
    const card = await openTune();
    const dialog = await review(card, BILLING);
    expect(within(dialog).getByText("Apply 1 draft to team?")).toBeInTheDocument();
    await confirm(dialog);
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(1));
    expect(sentTo(APPLY)[0].key).toMatch(/^[0-9a-f]{32}$/);
    expect(await within(draftOf(card, BILLING)).findByText("Applied")).toBeInTheDocument();
  });

  it("sends the inputs the drafts were read with", async () => {
    serve[APPLY] = () => ({ results: [result(BILLING, {})] });
    const card = await openTune();
    await confirm(await review(card, BILLING));
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(1));
    const read = sentTo("/v1/namespace.tune")[0].body;
    const sent = sentTo(APPLY)[0].body;
    expect(read.min_rows).toBe(5);
    expect(read.max_category_proposals).toBe(5);
    expect({ min_rows: sent.min_rows, max_category_proposals: sent.max_category_proposals }).toEqual({
      min_rows: read.min_rows,
      max_category_proposals: read.max_category_proposals,
    });
  });

  it("says before the confirm which drafts have no undo", async () => {
    const card = await openTune();
    const dialog = await review(card, BILLING, GUIDE);
    const billing = dialog.querySelector(`[data-draft="${BILLING.id}"]`) as HTMLElement;
    expect(within(billing).getByText("Category")).toBeInTheDocument();
    expect(within(billing).getByText("billing")).toBeInTheDocument();
    expect(within(billing).getByText("(none)")).toBeInTheDocument();
    expect(within(billing).getByText("Memories tagged billing.")).toBeInTheDocument();
    expect(within(billing).getByText("No undo: corrected by registering it again")).toBeInTheDocument();
    const guide = dialog.querySelector(`[data-draft="${GUIDE.id}"]`) as HTMLElement;
    expect(within(guide).getByText("Namespace guide")).toBeInTheDocument();
    expect(within(guide).getByText("Undo: available")).toBeInTheDocument();
    // The guide as a diff of its current and proposed text.
    expect(guide).toHaveTextContent("−second line");
    expect(guide).toHaveTextContent("+new line");
    expect(await axeViolations(dialog)).toEqual([]);
    // Cancel sends nothing and keeps the ticks.
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sentTo(APPLY)).toEqual([]);
    expect(tickBox(card, BILLING)).toBeChecked();
  });

  it("shows each draft's status and detail", async () => {
    serve[APPLY] = () => ({
      results: [
        result(BILLING, { status: "noop", detail: "The category billing holds this description." }),
        result(ALERTS, { status: "failed", code: "INTERNAL", detail: "The category could not be registered." }),
        GUIDE_APPLIED,
      ],
    });
    const card = await openTune();
    await confirm(await review(card, BILLING, ALERTS, GUIDE));
    const billing = draftOf(card, BILLING);
    expect(await within(billing).findByText("Already in place")).toBeInTheDocument();
    expect(within(billing).getByText("The category billing holds this description.")).toBeInTheDocument();
    // The outcome stands in place of the tick box.
    expect(within(billing).queryByRole("checkbox")).toBeNull();
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Applied")).toBeInTheDocument();
    expect(within(guide).getByText("The guide is at revision 3.")).toBeInTheDocument();
    expect(within(guide).getByRole("button", { name: "Undo Name the prefixes" })).toBeInTheDocument();
    expect(within(guide).queryByRole("checkbox")).toBeNull();
    // A failed draft keeps its tick box, unticked, so it can be sent again.
    const alerts = draftOf(card, ALERTS);
    expect(within(alerts).getByText("Failed")).toBeInTheDocument();
    expect(within(alerts).getByText("The category could not be registered.")).toBeInTheDocument();
    expect(tickBox(card, ALERTS)).not.toBeChecked();
    // The dialog hands the focus back to its opener, which nothing ticked leaves focusable.
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    await waitFor(() => expect(apply).toHaveFocus());
    expect(await axeViolations(card)).toEqual([]);
  });

  it("says no draft is ticked once every draft has its outcome", async () => {
    serve[APPLY] = () => ({ results: [result(BILLING, {}), result(ALERTS, { status: "noop" }), GUIDE_APPLIED] });
    const card = await openTune();
    await confirm(await review(card, BILLING, ALERTS, GUIDE));
    expect(await within(draftOf(card, ALERTS)).findByText("Already in place")).toBeInTheDocument();
    // No tick box is left, so the button's reason names no tick to make.
    expect(within(card).queryByRole("checkbox")).toBeNull();
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    await waitFor(() => expect(apply).toHaveFocus());
    expect(apply).toHaveAccessibleDescription("No draft is ticked.");
  });

  it("offers refresh for a refused or no longer proposed draft", async () => {
    serve[APPLY] = () => ({
      results: [
        result(BILLING, { status: "not_proposed", detail: "No category draft has this id now." }),
        result(GUIDE, { status: "refused", code: "PRECONDITION_FAILED", detail: "The guide is at revision 4." }),
      ],
    });
    const card = await openTune();
    await confirm(await review(card, BILLING, GUIDE));
    const billing = draftOf(card, BILLING);
    expect(await within(billing).findByText("No longer proposed")).toBeInTheDocument();
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Refused: it changed since the drafts were read")).toBeInTheDocument();
    expect(within(guide).getByText("The guide is at revision 4.")).toBeInTheDocument();
    expect(within(guide).queryByRole("button", { name: /^Undo/ })).toBeNull();
    expect(sentTo("/v1/namespace.tune")).toHaveLength(1);
    await userEvent.click(within(billing).getByRole("button", { name: "Refresh drafts" }));
    // The card is read again, and the new read starts with its tick boxes and no outcome.
    await waitFor(() => expect(sentTo("/v1/namespace.tune")).toHaveLength(2));
    await waitFor(() => expect(within(card).queryByText("No longer proposed")).toBeNull());
    expect(tickBox(card, BILLING)).not.toBeChecked();
    expect(tickBox(card, GUIDE)).not.toBeChecked();
    // The pressed button left with the drafts it stood in: the card's heading holds the focus.
    expect(within(card).getByRole("heading", { level: 3 })).toHaveFocus();
  });

  it("undoes a guide draft with its previous text and the answer's revision", async () => {
    serve[APPLY] = () => ({ results: [GUIDE_APPLIED] });
    serve[GUIDE_SET] = () => ({ written: true, conflict: false, revision: 4, current: null });
    const card = await openTune();
    await confirm(await review(card, GUIDE));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Name the prefixes" }));
    expect(await screen.findByText("Restore the guide as it was before this draft?")).toBeInTheDocument();
    expect(sentTo(GUIDE_SET)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(await screen.findByText("Guide restored")).toBeInTheDocument();
    const sent = sentTo(GUIDE_SET);
    expect(sent).toHaveLength(1);
    // The draft's `current` text on top of the revision the draft wrote; no summary, so
    // the guide keeps the one it has.
    expect(sent[0].body).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      content: "old guide\nsecond line",
      expected_revision: 3,
      note: "Undo of an applied tune draft",
    });
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Undone")).toBeInTheDocument();
    expect(within(guide).queryByRole("button", { name: /^Undo/ })).toBeNull();
  });

  it("says the guide changed when the undo is refused", async () => {
    serve[APPLY] = () => ({ results: [GUIDE_APPLIED] });
    serve[GUIDE_SET] = () => ({
      written: false,
      conflict: true,
      revision: 5,
      current: { found: true, revision: 5, content: "x", summary: "", note: "", updated_by: "bo", updated_at: null },
    });
    const card = await openTune();
    await confirm(await review(card, GUIDE));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Name the prefixes" }));
    await userEvent.click(await screen.findByRole("button", { name: "Restore" }));
    expect(
      await screen.findByText("The guide changed since the draft was applied. Open the guide to merge."),
    ).toBeInTheDocument();
    // Nothing was restored: the draft still reads applied and can be undone.
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Applied")).toBeInTheDocument();
    expect(within(guide).queryByText("Undone")).toBeNull();
    expect(screen.queryByText("Guide restored")).toBeNull();
  });

  it("a draft the op cannot apply has no tick box", async () => {
    const card = await openTune();
    for (const p of [CHUNKING, INSTRUCTIONS]) {
      const item = draftOf(card, p);
      expect(within(item).queryByRole("checkbox")).toBeNull();
      expect(within(item).getByRole("button", { name: "Copy the change" })).toBeInTheDocument();
      expect(within(item).getByTestId("how-to-apply")).toBeInTheDocument();
    }
    expect(within(card).getAllByRole("checkbox")).toHaveLength(3);
    // A guide draft keeps its editor beside its tick box.
    expect(within(draftOf(card, GUIDE)).getByRole("button", { name: "Review in the guide editor" })).toBeEnabled();
  });

  it("a card with no draft the op can apply has no Apply selected", async () => {
    serve["/v1/namespace.tune"] = () => ({ ...TUNE, proposals: [CHUNKING, INSTRUCTIONS] });
    const card = await openTune();
    expect(within(card).queryByRole("checkbox")).toBeNull();
    expect(within(card).queryByRole("button", { name: /^Apply selected/ })).toBeNull();
  });

  it("a restored card cannot apply", async () => {
    // A stored conversation's card: read in another visit.
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "restored",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: {}, data: TUNE, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    expect(apply).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
    for (const p of [BILLING, ALERTS, GUIDE]) {
      expect(tickBox(card, p)).toBeDisabled();
      expect(tickBox(card, p)).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
    }
    await userEvent.click(apply);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sentTo(APPLY)).toEqual([]);
    // Read again, the drafts are this visit's and can be ticked.
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(tickBox(card, BILLING)).toBeEnabled());
  });

  it("a caller below writer cannot apply", async () => {
    useStore.setState({ myNamespaces: [row("viewer")] });
    resetNamespaceRoleCache();
    const card = await openTune();
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    expect(apply).toHaveAccessibleDescription(/^Needs writer on .+\. An admin of it can grant that\.$/);
    expect(tickBox(card, BILLING)).toBeDisabled();
    expect(tickBox(card, BILLING)).toHaveAccessibleDescription(/^Needs writer on /);
    await userEvent.click(apply);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sentTo(APPLY)).toEqual([]);
  });

  it("keeps the dialog and its key when the call fails, and a retry shows the first call's outcomes", async () => {
    // The first send loses its connection; the server answers the second.
    let sends = 0;
    serve[APPLY] = () => {
      sends += 1;
      if (sends === 1) throw new TypeError("Failed to fetch");
      return { results: [result(BILLING, { detail: "Registered billing." })] };
    };
    const card = await openTune();
    const dialog = await review(card, BILLING);
    await confirm(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Applying the drafts failed: \S/);
    // The dialog stays open with its draft, and the tick is kept under it.
    expect(screen.getByRole("dialog")).toBe(dialog);
    expect(within(dialog).getByText("Register billing")).toBeInTheDocument();
    expect(within(card).queryByText("Applied")).toBeNull();
    await confirm(dialog);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const sent = sentTo(APPLY);
    expect(sent).toHaveLength(2);
    expect(sent[0].key).toMatch(/^[0-9a-f]{32}$/);
    expect(sent[1].key).toBe(sent[0].key);
    expect(sent[1].body).toEqual(sent[0].body);
    const billing = draftOf(card, BILLING);
    expect(within(billing).getByText("Applied")).toBeInTheDocument();
    expect(within(billing).getByText("Registered billing.")).toBeInTheDocument();
  });

  it("a dialog opened again sends a new key", async () => {
    serve[APPLY] = () => ({ results: [result(ALERTS, { status: "failed", detail: "Not registered." })] });
    const card = await openTune();
    await confirm(await review(card, ALERTS));
    await within(draftOf(card, ALERTS)).findByText("Failed");
    await confirm(await review(card, ALERTS));
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(2));
    expect(sentTo(APPLY)[1].key).not.toBe(sentTo(APPLY)[0].key);
  });
});

describe("the tune card's ontology drafts", () => {
  const register = (status: string) => ({
    op: "namespace.register_ontology",
    via: "op" as const,
    args: { org: "dev", namespace: "team", kind: "relation_verb", name: "depends_on", description: "", status },
    args_complete: true,
    required_role: "admin",
    guard: "None.",
  });
  const VERB = draft({
    id: "eeeeeeeeeeeeeee1",
    target: "namespace.ontology",
    title: "Accept the relation verb depends_on",
    proposed: "depends_on",
    apply: register("accepted"),
    reject: register("tombstoned"),
  });
  const REGISTER = "/v1/namespace.register_ontology";

  beforeEach(() => {
    serve["/v1/namespace.tune"] = () => ({ ...TUNE, proposals: [VERB] });
    serve[REGISTER] = () => ({ registered: true });
    useStore.setState({ myNamespaces: [row("admin")] });
    resetNamespaceRoleCache();
  });

  it("accepts a draft with its own write, and has no tick box", async () => {
    const card = await openTune();
    const item = draftOf(card, VERB);
    expect(within(item).queryByRole("checkbox")).toBeNull();
    expect(within(item).getByTestId("how-to-apply")).toHaveTextContent(
      "How to apply: An admin on this namespace sends the request below.",
    );
    await userEvent.click(within(item).getByRole("button", { name: "Accept depends_on" }));
    expect(await within(item).findByText("Accepted")).toBeInTheDocument();
    // The removed button's focus goes to the outcome that replaced it.
    expect(within(item).getByTestId("tune-outcome")).toHaveFocus();
    expect(sentTo(REGISTER).map((c) => c.body)).toEqual([{ ...VERB.apply.args, consumer: "loom-ui" }]);
    expect(within(item).queryByRole("button", { name: "Reject depends_on" })).toBeNull();
    expect(await axeViolations(card)).toEqual([]);
  });

  it("rejects a draft with its tombstone write", async () => {
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Reject depends_on" }));
    expect(await within(item).findByText("Rejected")).toBeInTheDocument();
    expect(sentTo(REGISTER).map((c) => c.body)).toEqual([{ ...VERB.reject?.args, consumer: "loom-ui" }]);
  });

  it.each([
    ["Accept", "Accepting", "Accepted"],
    ["Reject", "Rejecting", "Rejected"],
  ])("keeps both buttons when the %s write fails", async (button, doing, done) => {
    serve[REGISTER] = () => {
      throw new Error("connection lost");
    };
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: `${button} depends_on` }));
    expect(await screen.findByText(new RegExp(`^${doing} the draft failed`))).toBeInTheDocument();
    expect(within(item).getByRole("button", { name: "Accept depends_on" })).toBeEnabled();
    expect(within(item).getByRole("button", { name: "Reject depends_on" })).toBeEnabled();
    expect(within(item).queryByText(done)).toBeNull();
  });

  it("a caller below admin can neither accept nor reject", async () => {
    useStore.setState({ myNamespaces: [row("writer")] });
    resetNamespaceRoleCache();
    const card = await openTune();
    const item = draftOf(card, VERB);
    for (const name of ["Accept depends_on", "Reject depends_on"]) {
      const button = within(item).getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(/^Needs admin on .+/);
      await userEvent.click(button);
    }
    expect(sentTo(REGISTER)).toEqual([]);
  });

  it("decides two drafts at once, each locking only its own buttons", async () => {
    const OWNS = draft({
      ...VERB,
      id: "eeeeeeeeeeeeeee2",
      title: "Accept the relation verb owns",
      proposed: "owns",
      apply: { ...register("accepted"), args: { ...register("accepted").args, name: "owns" } },
      reject: { ...register("tombstoned"), args: { ...register("tombstoned").args, name: "owns" } },
    });
    serve["/v1/namespace.tune"] = () => ({ ...TUNE, proposals: [VERB, OWNS] });
    const pending: Record<string, () => void> = {};
    serve[REGISTER] = (body) =>
      new Promise((done) => {
        pending[String(body.name)] = () => done({ registered: true });
      });
    const card = await openTune();
    const [verb, owns] = [draftOf(card, VERB), draftOf(card, OWNS)];
    await userEvent.click(within(verb).getByRole("button", { name: "Accept depends_on" }));
    await userEvent.click(within(owns).getByRole("button", { name: "Accept owns" }));
    await waitFor(() => expect(Object.keys(pending)).toHaveLength(2));
    pending.owns();
    expect(await within(owns).findByText("Accepted")).toBeInTheDocument();
    // The other draft's write is still in flight: its buttons stay locked.
    expect(within(verb).getByRole("button", { name: "Reject depends_on" })).toBeDisabled();
    pending.depends_on();
    expect(await within(verb).findByText("Accepted")).toBeInTheDocument();
  });

  it("a restored card can neither accept nor reject", async () => {
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "restored",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: {}, data: { ...TUNE, proposals: [VERB] }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const item = draftOf(await screen.findByTestId("assistant-card"), VERB);
    for (const name of ["Accept depends_on", "Reject depends_on"]) {
      const button = within(item).getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
      await userEvent.click(button);
    }
    expect(sentTo(REGISTER)).toEqual([]);
  });
});

// Entity type drafts take a model call, so the card reads without them until an admin
// presses "Draft entity types"; the card then reads again with them, keeps them on its
// own "Read again", and its apply still sends only the inputs apply computes with.
describe("the tune card's entity type drafts", () => {
  const TYPE = draft({
    id: "fffffffffffffff1",
    target: "namespace.ontology",
    title: "Accept the entity type service",
    proposed: "service",
    apply: {
      op: "namespace.register_ontology",
      via: "op",
      args: { org: "dev", namespace: "team", kind: "entity_type", name: "service", status: "accepted" },
      args_complete: true,
      required_role: "admin",
      guard: "None.",
    },
    reject: {
      op: "namespace.register_ontology",
      via: "op",
      args: { org: "dev", namespace: "team", kind: "entity_type", name: "service", status: "tombstoned" },
      args_complete: true,
      required_role: "admin",
      guard: "None.",
    },
  });
  const TUNE_READ = "/v1/namespace.tune";
  const button = (card: HTMLElement) => within(card).getByRole("button", { name: "Draft entity types" });

  beforeEach(() => {
    serve[TUNE_READ] = (body) => ({ ...TUNE, proposals: body.draft_entity_types ? [BILLING, TYPE] : [BILLING] });
    serve[APPLY] = () => ({ results: [result(BILLING, {})] });
    serve["/v1/namespace.register_ontology"] = () => ({ registered: true });
    useStore.setState({ myNamespaces: [row("admin")] });
    resetNamespaceRoleCache();
  });

  it("reads without them, then again with them for an admin, and keeps them on Read again", async () => {
    const card = await openTune();
    expect(sentTo(TUNE_READ).map((c) => c.body.draft_entity_types)).toEqual([undefined]);
    expect(button(card)).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(button(card));
    expect(await within(card).findByRole("listitem", { name: TYPE.title })).toBeInTheDocument();
    expect(sentTo(TUNE_READ).map((c) => c.body.draft_entity_types)).toEqual([undefined, true]);
    expect(button(card)).toHaveAttribute("aria-pressed", "true");
    expect(button(card)).toHaveFocus();
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(3));
    expect(sentTo(TUNE_READ)[2].body.draft_entity_types).toBe(true);
    expect(await axeViolations(card)).toEqual([]);
  });

  it("reads without them again once pressed off", async () => {
    const card = await openTune();
    await userEvent.click(button(card));
    await within(card).findByRole("listitem", { name: TYPE.title });
    await userEvent.click(button(card));
    await waitFor(() => expect(within(card).queryByRole("listitem", { name: TYPE.title })).toBeNull());
    expect(sentTo(TUNE_READ).map((c) => c.body.draft_entity_types)).toEqual([undefined, true, undefined]);
    expect(button(card)).toHaveAttribute("aria-pressed", "false");
  });

  it("accepts a drafted type with its own write, and apply sends only apply's inputs", async () => {
    const card = await openTune();
    await userEvent.click(button(card));
    const item = await within(card).findByRole("listitem", { name: TYPE.title });
    await userEvent.click(within(item).getByRole("button", { name: "Accept service" }));
    expect(await within(item).findByText("Accepted")).toBeInTheDocument();
    expect(sentTo("/v1/namespace.register_ontology").map((c) => c.body)).toEqual([
      { ...TYPE.apply.args, consumer: "loom-ui" },
    ]);
    await confirm(await review(card, BILLING));
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(1));
    expect(sentTo(APPLY)[0].body).not.toHaveProperty("draft_entity_types");
  });

  it("a card restored with them on reads nothing, applies nothing, and reads them again on Read again", async () => {
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "restored-types",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: {
        op: "namespace.tune",
        args: { draftEntityTypes: true },
        data: { ...TUNE, proposals: [TYPE] },
        readAt,
      },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(button(card)).toHaveAttribute("aria-pressed", "true");
    expect(sentTo(TUNE_READ)).toEqual([]);
    const accept = within(draftOf(card, TYPE)).getByRole("button", { name: "Accept service" });
    expect(accept).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(1));
    expect(sentTo(TUNE_READ)[0].body.draft_entity_types).toBe(true);
  });

  it("follows the card's own gate first: a token pinned to one user cannot turn them off", async () => {
    const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
    localStorage.setItem("loom_token_v1", `${b64({ alg: "HS256" })}.${b64({ sub: "ada", read_user_id: "ada" })}.sig`);
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "pinned-types",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: { draftEntityTypes: true }, data: { ...TUNE, proposals: [TYPE] }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const b = button(card);
    await waitFor(() => expect(b).toHaveAttribute("aria-disabled", "true"));
    expect(b).toHaveAccessibleDescription(/^Your token is limited to one user or session/);
    await userEvent.click(b);
    expect(sentTo(TUNE_READ)).toEqual([]);
    expect(b).toHaveAttribute("aria-pressed", "true");
  });

  it("a caller below admin can turn them off, which reads without them", async () => {
    useStore.setState({ myNamespaces: [row("writer")] });
    resetNamespaceRoleCache();
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "writer-types",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: { draftEntityTypes: true }, data: { ...TUNE, proposals: [TYPE] }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const b = button(card);
    expect(b).not.toHaveAttribute("aria-disabled");
    await userEvent.click(b);
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(1));
    expect(sentTo(TUNE_READ)[0].body).not.toHaveProperty("draft_entity_types");
    expect(b).toHaveAttribute("aria-pressed", "false");
  });

  it("a caller below admin cannot turn them on", async () => {
    useStore.setState({ myNamespaces: [row("writer")] });
    resetNamespaceRoleCache();
    const card = await openTune();
    const b = button(card);
    await waitFor(() => expect(b).toHaveAttribute("aria-disabled", "true"));
    expect(b).toHaveAccessibleDescription(/^Needs admin on .+/);
    await userEvent.click(b);
    expect(sentTo(TUNE_READ)).toHaveLength(1);
  });
});
