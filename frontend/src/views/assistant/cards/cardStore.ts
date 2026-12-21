// What a starter does to the conversation: it adds a turn holding its card (asking the
// assistant too, or not), and reads the card with the person's own token. A card's read
// belongs to its turn: a read that lands after the conversation was left, reset or deleted
// changes nothing. Nothing here writes to Loom.
import {
  auditNamespace,
  FINDINGS_HISTORY_WINDOWS,
  inspectKnowledge,
  inspectMemories,
  mentorBrief,
  namespaceFindingsHistory,
  namespaceInventory,
  namespaceWorklist,
  storedToken,
  tuneNamespace,
  type MentorBriefResult,
  type NamespaceAuditResult,
  type NamespaceInventory,
  type NamespaceTune,
  type NamespaceWorklist,
  type WhoAmI,
} from "../../../api";
import { announceAssistant } from "../../../lib/assistantDockRuntime";
import { chatOff, useDock } from "../../../lib/assistantDock";
import { callReason } from "../../../lib/callReason";
import { humanizeError } from "../../../lib/errorWords";
import { type NamespaceRoleRead, useNamespaceRoleRead } from "../../../lib/namespaceRole";
import { isOpAbsent } from "../../../lib/opAbsent";
import { useStore } from "../../../lib/state";
import { PART_MISSING } from "../../../lib/worklistWords";
import { ask, cardReads, newConversation, save, startIn, useChat } from "../chatStore";
import { randomId, type Turn } from "../conversations";
import { narrowedToken, tokenReadScope } from "../../../lib/readScope";
import type { LastCorrectionRead } from "./lastCorrection";
import { type OverTimeRead, overTime } from "./overTime";
import { starterOf, starterQuestion } from "./starterCatalog";
import type { CardArgs, CardOp, TurnCard } from "./types";

/** The audit's samples per finding. */
const SAMPLE_LIMIT = 5;

/** What the worklist card says in front of a server that does not serve its op. */
const WORKLIST_ABSENT = "The worklist is not available on this deployment yet.";

/** The cards read in this tab, by turn: a card restored from a stored conversation was not,
 *  so what it shows is from its own time, and Apply waits for a read again. */
const fresh = new Set<string>();

export const isFresh = (turnId: string) => fresh.has(turnId);

/** Per turn, what sends the writes its card holds (the tune card's rejects while their Undo
 *  is on screen), which a read of the card awaits first: the read then reflects them. */
const settlers = new Map<string, () => Promise<void>>();

/** Register `settle` for turn `turnId`; returns its unregister. */
export function holdSettler(turnId: string, settle: () => Promise<void>): () => void {
  settlers.set(turnId, settle);
  return () => {
    if (settlers.get(turnId) === settle) settlers.delete(turnId);
  };
}

/** The newest inventory card's data in the conversation shown, for the subject starter's
 *  suggestions and the scope it says the token reads. */
export function lastInventory(turns = useChat.getState().turns): NamespaceInventory | null {
  for (let i = turns.length - 1; i >= 0; i--) {
    const c = turns[i].card;
    if (c?.op === "namespace.inventory" && c.data) return c.data as NamespaceInventory;
  }
  return null;
}

/** Why a card's read cannot run for this person, or null. Each read is gated on its own op:
 *  all are viewer reads, so a refusal says why the role is missing (`callReason`: still
 *  loading, a request waiting, list_mine failed, a `*` claim the server decides, or no
 *  access). The server refuses memory.inspect, namespace.tune and namespace.worklist to a
 *  token pinned to one user or session, and a scoped read that needs its user or session in
 *  the request, which a card does not send. */
export function useCardGate(namespace: string): (op: CardOp) => string | null {
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(namespace);
  const turns = useChat((s) => s.turns);
  return cardGate(namespace, roleRead, whoami, turns);
}

/** useCardGate's answer from what it reads, for a card started outside the panel. */
function cardGate(
  namespace: string,
  roleRead: NamespaceRoleRead,
  whoami: WhoAmI | null,
  turns: Turn[],
): (op: CardOp) => string | null {
  const tokenScope = tokenReadScope(storedToken());
  const inventory = lastInventory(turns);
  const narrowed = tokenScope?.readScope != null || (inventory !== null && inventory.scope.read_scope !== "namespace");
  const incomplete =
    tokenScope?.readScope === "own_session" || (tokenScope?.readScope === "own_user" && !tokenScope.readUserId);
  return (op) => {
    if (op === "graph") return null;
    const scoped = op === "namespace.inventory" || op === "knowledge.inspect";
    const refused = callReason(op, roleRead, whoami, namespace);
    if (refused) return refused;
    if (incomplete && scoped)
      return "Your token needs each request to name its user or session, which a card does not send.";
    if (narrowed && (op === "memory.inspect" || op === "namespace.tune"))
      return "Your token is limited to one user or session; inspecting memories and drafting need a token for the whole namespace.";
    if (narrowed && op === "namespace.worklist")
      return "Your token is limited to one user or session; the worklist needs a token for the whole namespace.";
    return null;
  };
}

/** The Over time window a card's arguments name, in days: one of the windows the card
 *  offers, else none, which is the op's default. */
export const overTimeDaysOf = (args: CardArgs): number | undefined =>
  FINDINGS_HISTORY_WINDOWS.find((days) => days === args.overTimeDays);

/** The stored finding counts beside an audit, as the card keeps them, over `days` days or,
 *  with none chosen, the op's default window, which the request then does not name. The
 *  server refuses them to a token narrowed to one user or session, so such a token is not
 *  asked. A server that does not serve the op adds nothing; any other failure is said in
 *  the card and never fails it. */
function readOverTime(
  scope: { org: string; namespace: string },
  days: number | undefined,
  signal: AbortSignal,
): Promise<OverTimeRead> {
  if (narrowedToken(storedToken())) return Promise.resolve({ over_time_unread: "narrowed" });
  return namespaceFindingsHistory(scope, { days, signal })
    .then((history): OverTimeRead => ({ over_time: overTime(history) }))
    .catch((e: unknown): OverTimeRead => (isOpAbsent(e) ? {} : { over_time_unread: "failed" }));
}

/** The audit and the stored counts, read together under one signal. The audit decides the
 *  card: its failure is the card's, whatever the counts answered. The audit's window does
 *  not reach the counts, which are stored at each report's default inputs and read over
 *  their own window, `overTimeDays`. */
async function readAudit(
  scope: { org: string; namespace: string },
  windowSeconds: number | undefined,
  overTimeDays: number | undefined,
  signal: AbortSignal,
): Promise<NamespaceAuditResult & OverTimeRead> {
  const stored = readOverTime(scope, overTimeDays, signal);
  const audit = await auditNamespace(scope, { windowSeconds, sampleLimit: SAMPLE_LIMIT, signal });
  return { ...audit, ...(await stored) };
}

/** The worklist, and with it the newest correction the caller may read where the answer
 *  lists the `correction` kind for the caller: the server's list is the namespace's for an
 *  admin and the caller's own for anyone else. The card keeps the row, so a card restored
 *  from a stored conversation shows the correction it was read with and reads nothing. An
 *  answer that withholds the kind, or does not hold it, makes no second read. A failed
 *  second read is said on the card and never fails it. The correction client is loaded
 *  with the read: it is no part of the first paint. */
async function readWorklist(
  scope: { org: string; namespace: string },
  signal: AbortSignal,
): Promise<NamespaceWorklist & LastCorrectionRead> {
  const worklist = await namespaceWorklist(scope, { signal });
  if (!worklist.kinds.some((k) => k.kind === "correction")) return worklist;
  try {
    const { listCorrections } = await import("../../../api/corrections");
    const page = await listCorrections(scope, { ask: {}, limit: 1, signal });
    return { ...worklist, last_correction: page.items?.[0] ?? null };
  } catch {
    return { ...worklist, last_correction_unread: true };
  }
}

function read(card: TurnCard, scope: { org: string; namespace: string }, signal: AbortSignal): Promise<unknown> {
  const a = card.args;
  switch (card.op) {
    case "namespace.inventory":
      return namespaceInventory(scope, { signal });
    case "namespace.audit":
      return readAudit(scope, a.windowSeconds, overTimeDaysOf(a), signal);
    case "mentor.brief":
      return mentorBrief(scope, { agent: a.agent || undefined, windowSeconds: a.windowSeconds, signal });
    case "memory.inspect":
      return inspectMemories(scope, a.subject ?? "user", a.id ?? "", { signal });
    case "knowledge.inspect":
      return inspectKnowledge(scope, { signal });
    case "namespace.tune":
      return tuneNamespace(scope, { draftEntityTypes: a.draftEntityTypes, sources: a.sources, signal });
    case "namespace.worklist":
      return readWorklist(scope, signal);
    case "graph":
      return Promise.resolve(null);
  }
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** The one line the assistant's live region says when a card lands. */
export function cardLine(op: CardOp, data: unknown): string {
  try {
    return lineOf(op, data);
  } catch {
    return `${starterOf(op).title}: read.`;
  }
}

function lineOf(op: CardOp, data: unknown): string {
  const title = starterOf(op).title;
  switch (op) {
    case "namespace.audit": {
      const r = data as NamespaceAuditResult;
      return r.findings.length === 0
        ? "Audit: nothing to flag."
        : `Audit: ${r.criticals} critical, ${plural(r.warnings, "warning")}, ${r.infos} info.`;
    }
    case "mentor.brief":
      return `Mentor: ${plural((data as MentorBriefResult).hints.length, "hint")}.`;
    case "namespace.tune":
      return `Improvements: ${plural((data as NamespaceTune).proposals.length, "draft")}.`;
    case "namespace.worklist": {
      const worklist = data as NamespaceWorklist;
      // Everything that waits in the kinds read for the caller, listed or not; a row under
      // two kinds counts in both, as it shows. A kind that was not read adds no zero: the
      // line says that some kinds are missing, and why.
      const waiting = worklist.kinds.reduce((n, k) => n + k.total, 0);
      const causes = new Set((Array.isArray(worklist.not_listed) ? worklist.not_listed : []).map((k) => k.cause));
      const floor = worklist.kinds.some((k) => k.capped) ? "at least " : "";
      const said =
        waiting > 0
          ? `Worklist: ${floor}${waiting} waiting`
          : `Worklist: nothing waiting${causes.size > 0 ? " in the kinds you can list" : ""}`;
      const role = causes.has("role") ? "; some kinds are not shown to your role" : "";
      // A note says part of the answer is missing; an unread kind's line already does.
      const noted = Array.isArray(worklist.degraded) && worklist.degraded.length > 0;
      const unread = causes.has("unavailable") ? "; some kinds could not be read" : noted ? `; ${PART_MISSING}` : "";
      return `${said}${role}${unread}.`;
    }
    case "graph":
      return "Relationships: open the graph from the card.";
    default:
      return `${title}: read.`;
  }
}

function patchCard(turnId: string, change: (c: TurnCard) => TurnCard): boolean {
  let found = false;
  useChat.setState((st) => ({
    turns: st.turns.map((t) => {
      if (t.id !== turnId || !t.card) return t;
      found = true;
      return { ...t, card: change(t.card), at: Date.now() };
    }),
  }));
  return found;
}

/** Read the card of turn `turnId` (again), with `args` changed when given; `gate` says why
 *  it cannot run, which the card shows in its place. */
export function readCard(turnId: string, gate: string | null, args?: CardArgs): void {
  const st = useChat.getState();
  const turn = st.turns.find((t) => t.id === turnId);
  const org = useStore.getState().identity?.org ?? "";
  const namespace = st.namespace ?? "";
  if (!turn?.card || !org || !namespace) return;
  // The read in flight is stopped and is the turn's no more. A read of two requests can
  // still resolve, when its second request catches the stop; `settle` drops what it lands.
  cardReads.get(turnId)?.abort();
  cardReads.delete(turnId);
  const { again: _again, absent: _absent, ...was } = turn.card;
  const card = { ...was, ...(args ? { args: { ...was.args, ...args } } : {}) };
  if (gate) {
    patchCard(turnId, () => ({ ...card, error: gate, failed: false, busy: false }));
    // Kept with the turn: an answer still streaming saves it when it ends.
    if (!useChat.getState().answering) save();
    return;
  }
  const mine = new AbortController();
  cardReads.set(turnId, mine);
  patchCard(turnId, () => ({ ...card, busy: true, error: undefined, failed: false }));
  const conversation = st.id;
  // `landed`: the read's data is the card's now (a read of this visit, which may apply).
  const settle = (change: (c: TurnCard) => TurnCard, said: string, landed = false) => {
    if (cardReads.get(turnId) !== mine) return;
    cardReads.delete(turnId);
    // The conversation was left or reset: the read is not its own any more.
    if (useChat.getState().id !== conversation) return;
    if (landed) fresh.add(turnId);
    if (!patchCard(turnId, change)) return;
    announceAssistant(said);
    // An answer still streaming saves its turn when it ends; otherwise the card is saved now.
    if (!useChat.getState().answering) save();
  };
  // The card's held writes land first, so the read reflects them; a newer read that stopped
  // this one meanwhile reads instead. A held write that fails does not stop the read.
  const settling = settlers.get(turnId)?.();
  const reading = settling
    ? settling
        .catch(() => undefined)
        .then(() => {
          if (mine.signal.aborted) throw mine.signal.reason;
          return read(card, { org, namespace }, mine.signal);
        })
    : read(card, { org, namespace }, mine.signal);
  reading.then(
    (data) =>
      settle((c) => ({ ...c, data, readAt: Date.now(), busy: false, error: undefined }), cardLine(card.op, data), true),
    (e: unknown) => {
      if (mine.signal.aborted) return;
      // A build that does not serve the op yet: a stated result with no read to repeat.
      if (card.op === "namespace.worklist" && isOpAbsent(e)) {
        settle((c) => ({ ...c, busy: false, error: WORKLIST_ABSENT, failed: false, absent: true }), WORKLIST_ABSENT);
        return;
      }
      const text = `Couldn't read the ${starterOf(card.op).title.toLowerCase()}: ${humanizeError(e, { bare: true, read: true })}`;
      settle(
        (c) => ({ ...c, busy: false, error: text, failed: true }),
        `${starterOf(card.op).title}: couldn't read it.`,
      );
    },
  );
}

/** A starter was chosen: its turn joins the conversation (a new one in `namespace` when none
 *  is open) and its card is read. With `alsoAsk` the assistant is asked its question as the
 *  person's turn, else the turn is the card alone and no model is called. */
export function startStarter(
  op: CardOp,
  args: CardArgs,
  {
    alsoAsk,
    gate,
    namespace,
    unanswered,
  }: { alsoAsk: boolean; gate: string | null; namespace: string; unanswered?: string | null },
): void {
  const st = useChat.getState();
  // With the chat off a stored conversation is read-only: nothing is appended to it.
  if (st.answering || (chatOff() && st.id !== null)) return;
  const card: TurnCard = { op, args, ...(unanswered ? { unanswered } : {}) };
  const question = starterQuestion(op, args);
  // The turn as the card alone: no model is called. `why`: the assistant was asked and did
  // not answer (another tab answers in the conversation, or the route refused), said on the
  // card.
  const alone = (why: string | null) => {
    const now = useChat.getState();
    const turnId = randomId();
    const own = why ? { ...card, unanswered: why } : card;
    // With the chat off the cards are a list of reads, never a saved conversation; a read in
    // another namespace than the list's starts a new list, so each card reads where it says.
    const fresh = chatOff() && now.id === null && now.namespace !== null && now.namespace !== namespace;
    const before = fresh ? [] : now.turns;
    useChat.setState({
      id: now.id ?? (chatOff() ? null : randomId()),
      namespace: fresh ? namespace : (now.namespace ?? namespace),
      turns: [...before, { id: turnId, question, answer: "", state: "card", card: own, at: Date.now() }],
    });
    save();
    readCard(turnId, gate);
  };
  if (alsoAsk) {
    ask(question, namespace, { context: null, item: null }, { card, shown: (id) => readCard(id, gate), alone });
    return;
  }
  useChat.setState({ notice: null });
  alone(null);
  useDock.setState({ focusField: false });
}

/** Settings → Structure's Draft from code: the tune card of entity types drafted from the
 *  code alone (`sources: ["code"]`), read with no model call, in a conversation about
 *  `namespace`. One about another namespace gives way to a new one, as Ask about this does,
 *  and so does a stored one that opens read-only with the chat off; the old one stays in
 *  History. */
export function startCodeDrafts(namespace: string, roleRead: NamespaceRoleRead, whoami: WhoAmI | null): void {
  if (startIn(namespace) === null && chatOff() && useChat.getState().id !== null) newConversation();
  const gate = cardGate(namespace, roleRead, whoami, useChat.getState().turns)("namespace.tune");
  startStarter("namespace.tune", { sources: ["code"] }, { alsoAsk: false, gate, namespace });
}

/** Forget the reads made in this tab, for a test to start clean (a read that lands after
 *  its conversation was left or reset is dropped by readCard in any case). */
export function forgetCards(): void {
  for (const c of cardReads.values()) c.abort();
  cardReads.clear();
  fresh.clear();
}
