import { Component, useEffect, useId, useLayoutEffect, useRef, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import type {
  InspectSubject,
  KnowledgeInspection,
  MemoryInspection,
  MentorBriefResult,
  NamespaceAuditResult,
  NamespaceInventory,
  NamespaceTune,
  NamespaceWorklist,
} from "../../../api";
import { FINDINGS_HISTORY_DEFAULT_DAYS, FINDINGS_HISTORY_WINDOWS } from "../../../api";
import { Loading, SectionHeading, Unavailable } from "../../../components/ui";
import { ListTime } from "../../../components/ui/ListTime";
import { openGraphAt } from "../../../lib/graphLink";
import { openMemoriesSearching } from "../../../lib/memoriesSearch";
import { useStore, type View } from "../../../lib/state";
import { chatOff } from "../../../lib/assistantDock";
import { useChat, type Turn } from "../chatStore";
import { PAGE_NAMES } from "../pageContext";
import { DocumentInspection } from "../DocumentInspection";
import { Inspection } from "../Inspection";
import { CardLinked } from "./linked";
import { CardSection } from "./section";
import { InventoryPopulations, InventoryScopeNote, InventorySections } from "../Inventory";
import { INSPECTED_AS } from "../subjects";
import { AuditBody } from "./AuditBody";
import { roleReason, ROLE_LOADING } from "../../../lib/callReason";
import { useNamespaceRoleRead } from "../../../lib/namespaceRole";
import { daysLabel, OVER_TIME, OVER_TIME_WINDOW } from "../../../lib/worklistWords";
import { isFresh, overTimeDaysOf, readCard, startStarter, useCardGate } from "./cardStore";
import { MentorBody } from "./MentorBody";
import type { OverTimeRead } from "./overTime";
import { askNow, asks, useStarterPrefs } from "./prefs";
import { AUDIT_WINDOWS, MENTOR_WINDOWS, DEFAULT_WINDOW, starterOf } from "./starterCatalog";
import { TuneBody } from "./TuneBody";
import type { CardArgs, CardOp, TurnCard } from "./types";
import { WorklistBody } from "./WorklistBody";

// A card's sections sit one level under its level-3 heading.
const SECTION_LEVEL = 4;

/** A card whose read came back in a shape its body cannot draw says so in its place; the
 *  conversation and the page around it stay. */
class CardBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <p className="text-sm text-text-muted">This read could not be shown. Read it again.</p>
    ) : (
      this.props.children
    );
  }
}

/** "Open in <page>": the page that owns what a card shows. */
function OpenIn({ page, onOpen }: { page: string; onOpen: () => void }) {
  return (
    <Link component="button" type="button" size="sm" onClick={onOpen}>
      {`Open in ${page}`}
    </Link>
  );
}

const go = (view: View, query?: Record<string, string>) => useStore.getState().navigate(view, query ? { query } : {});

/** The footer link of a card, by its op and arguments. */
function footer(card: TurnCard): ReactNode {
  switch (card.op) {
    case "namespace.inventory":
    case "namespace.audit":
      return <OpenIn page="Memories" onOpen={() => go("memories")} />;
    case "memory.inspect":
      return card.args.subject === "agent" && card.args.id ? (
        <OpenIn
          page="Memories"
          onOpen={() => openMemoriesSearching(`agent:${card.args.id}`, () => go("memories", {}))}
        />
      ) : (
        <OpenIn page="Memories" onOpen={() => go("memories")} />
      );
    case "knowledge.inspect":
      return <OpenIn page="Documents" onOpen={() => go("knowledge")} />;
    case "namespace.tune":
      return <OpenIn page="Settings" onOpen={() => go("setup", { tab: "structure" })} />;
    default:
      return null;
  }
}

/** The controls a card re-reads with: the audit's window and its Over time window, and the
 *  mentor's agent and window, selects with no model call; and the tune card's toggles, the
 *  entity type drafts that take a model call and the drafts from code. They sit outside the
 *  body, which every read replaces, so a select keeps the focus through its own read.
 *  `blocked` is the card's own gate, which its Read again shows. */
function Controls({
  card,
  reread,
  blocked,
}: {
  card: TurnCard;
  reread: (args: CardArgs) => void;
  blocked: string | null;
}) {
  if (card.op === "namespace.tune") return <TuneControls card={card} reread={reread} blocked={blocked} />;
  if (card.op === "namespace.audit") {
    const read = card.data as OverTimeRead | undefined;
    // The Over time window is offered where the section shows a read that ran: not before
    // the first answer, to a narrowed token, where the server does not serve the stored
    // counts, or on a card stored without them.
    const counted = read?.over_time !== undefined || read?.over_time_unread === "failed";
    return (
      <div className="flex flex-wrap items-end gap-3">
        <div className="w-40">
          <Select
            label="Window"
            triggerProps={{ "aria-label": "Audit window" }}
            value={String(card.args.windowSeconds ?? DEFAULT_WINDOW)}
            onSelect={(v) => reread({ windowSeconds: Number(v) })}
            disabled={card.busy}
            options={AUDIT_WINDOWS.map((w) => ({ value: String(w.seconds), label: w.label }))}
          />
        </div>
        {counted && (
          <div className="w-40">
            <Select
              label={OVER_TIME}
              triggerProps={{ "aria-label": OVER_TIME_WINDOW }}
              value={String(overTimeDaysOf(card.args) ?? FINDINGS_HISTORY_DEFAULT_DAYS)}
              onSelect={(v) => reread({ overTimeDays: Number(v) })}
              disabled={card.busy}
              options={FINDINGS_HISTORY_WINDOWS.map((days) => ({ value: String(days), label: daysLabel(days) }))}
            />
          </div>
        )}
      </div>
    );
  }
  if (card.op === "mentor.brief") {
    const r = card.data as MentorBriefResult | undefined;
    return (
      <div className="flex flex-wrap items-end gap-3">
        {r && r.agents.length > 0 && (
          <div className="w-full sm:w-56">
            <Select
              label="Agent"
              value={card.args.agent || r.agent}
              onSelect={(v) => reread({ agent: v })}
              disabled={card.busy}
              options={[r.agent, ...r.agents.filter((a) => a !== r.agent)].map((a) => ({ value: a, label: a }))}
            />
          </div>
        )}
        <div className="w-40">
          <Select
            label="Window"
            triggerProps={{ "aria-label": "Mentor window" }}
            value={String(card.args.windowSeconds ?? DEFAULT_WINDOW)}
            onSelect={(v) => reread({ windowSeconds: Number(v) })}
            disabled={card.busy}
            options={MENTOR_WINDOWS.map((w) => ({ value: String(w.seconds), label: w.label }))}
          />
        </div>
      </div>
    );
  }
  return null;
}

/** The tune card's toggles, each re-reading the card. "Draft entity types" is off by
 *  default: the drafts take a model call over the entities the namespace's facts are most
 *  about, and the server drafts them only for an admin of the namespace. "Draft from code"
 *  adds entity types drafted from the domain types in the namespace's indexed repositories
 *  (`sources`), with no model call; a card started from code alone (Structure's Draft from
 *  code) says so and offers the memories' drafts too. Turning either on is an admin's;
 *  turning it off is anyone's. Either way it reads, so the card's own gate comes first.
 *  Never disabled while it reads: a read again replaces the one in flight. */
function TuneControls({
  card,
  reread,
  blocked,
}: {
  card: TurnCard;
  reread: (args: CardArgs) => void;
  blocked: string | null;
}) {
  const namespace = useChat((s) => s.namespace) ?? "";
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(namespace);
  const types = card.args.draftEntityTypes === true;
  const sources = card.args.sources ?? [];
  const code = sources.includes("code");
  const codeOnly = code && !sources.includes("memories");
  const reason = (on: boolean) => blocked ?? (on ? null : roleReason("admin", roleRead, whoami, namespace));
  return (
    <div className="flex flex-wrap items-center gap-3">
      {!codeOnly && (
        <Unavailable
          reason={reason(types)}
          tip="One model call drafts the types of the entities the facts are most about."
        >
          <Button
            type="secondary"
            htmlType="button"
            className="tune-toggle"
            aria-pressed={types}
            onClick={() => reread({ draftEntityTypes: !types })}
          >
            Draft entity types
          </Button>
        </Unavailable>
      )}
      <Unavailable
        reason={reason(code)}
        tip="Drafts entity types from the domain types in this namespace's indexed repositories; no model call."
      >
        <Button
          type="secondary"
          htmlType="button"
          className="tune-toggle"
          aria-pressed={code}
          onClick={() => reread({ sources: code ? undefined : ["memories", "code"] })}
        >
          Draft from code
        </Button>
      </Unavailable>
      {codeOnly && (
        <>
          <span className="text-xs text-text-muted">Drafts from code only.</span>
          <Unavailable reason={blocked}>
            <Button type="secondary" htmlType="button" onClick={() => reread({ sources: ["memories", "code"] })}>
              Also draft from memories
            </Button>
          </Unavailable>
        </>
      )}
    </div>
  );
}

/** The frame's "Read again". A read that finds the op not served removes it: leaving with
 *  the focus on it, it hands the focus to the card's heading (`heading` is the heading's id). */
function ReadAgain({ reason, heading, onRead }: { reason: string | null; heading: string; onRead: () => void }) {
  const button = useRef<HTMLButtonElement>(null);
  // Cleaned up before the button leaves the page, while it still holds the focus.
  useLayoutEffect(
    () => () => {
      if (button.current === document.activeElement) document.getElementById(heading)?.focus();
    },
    [heading],
  );
  return (
    <Unavailable reason={reason}>
      {/* Never disabled while it reads: a read again replaces the one in flight, and the
          focus stays on the button. */}
      <Button ref={button} type="secondary" htmlType="button" onClick={onRead}>
        Read again
      </Button>
    </Unavailable>
  );
}

function Body({
  turn,
  card,
  gate,
  head,
  onReadAgain,
}: {
  turn: Turn;
  card: TurnCard;
  gate: (op: CardOp) => string | null;
  /** The card's own "Read again" after the heading takes the focus; the tune card's "Refresh drafts" runs it. */
  onReadAgain: () => void;
  /** The card heading's id, which its sections' ids start with. */
  head: string;
}) {
  const namespace = useChat((s) => s.namespace) ?? "";
  const answering = useChat((s) => s.answering);
  // With the chat off a stored conversation opens read-only (cardStore's startStarter).
  const readOnly = useChat((s) => chatOff() && s.id !== null);
  const asking = useStarterPrefs(asks);
  // A starter run from a card is off as the starter itself is: while an answer comes in,
  // and when its read is refused and nothing would be asked (asking, the card shows the
  // refusal).
  const blockedFor = (op: CardOp) =>
    answering
      ? "An answer is still coming in."
      : readOnly
        ? "A conversation stored before opens read-only."
        : asking
          ? null
          : gate(op);
  // The starter for `op`, asked as the checkbox says; with the box on and nothing to ask
  // now, its card says why, as a starter's does.
  const start = (op: CardOp, args: CardArgs) => {
    const now = askNow();
    startStarter(op, args, { alsoAsk: now.asks, gate: gate(op), namespace, unanswered: now.unanswered });
  };
  switch (card.op) {
    case "namespace.inventory": {
      const inv = card.data as NamespaceInventory;
      // A pick is the subject starter for that id.
      const pick = (subject: InspectSubject, id: string) => start("memory.inspect", { subject, id });
      const blocked = blockedFor("memory.inspect");
      // Only users and agents are picked; authors and members are listed, not inspected.
      const pickable = inv.populations.some((p) => INSPECTED_AS[p.population] && p.top.length > 0);
      return (
        <div className="space-y-3">
          <InventoryScopeNote inventory={inv} />
          <section aria-labelledby={`${head}-holds`}>
            <SectionHeading id={`${head}-holds`} level={SECTION_LEVEL} label="What this namespace holds" />
            <InventorySections inventory={inv} />
          </section>
          <section aria-labelledby={`${head}-people`}>
            <SectionHeading
              id={`${head}-people`}
              level={SECTION_LEVEL}
              label="Who appears here"
              hint={pickable && !blocked ? "Pick a user or agent to see what it remembers." : undefined}
            />
            <InventoryPopulations inventory={inv} onPick={pick} pickBlocked={blocked} />
          </section>
        </div>
      );
    }
    case "namespace.audit":
      return (
        <AuditBody
          result={card.data as NamespaceAuditResult & OverTimeRead}
          worklist={{ open: () => start("namespace.worklist", {}), blocked: blockedFor("namespace.worklist") }}
        />
      );
    case "mentor.brief":
      return <MentorBody result={card.data as MentorBriefResult} namespace={namespace} />;
    case "memory.inspect":
      return <Inspection result={card.data as MemoryInspection} />;
    case "knowledge.inspect":
      return <DocumentInspection result={card.data as KnowledgeInspection} />;
    case "namespace.tune":
      return (
        <TuneBody
          tune={card.data as NamespaceTune}
          turnId={turn.id}
          fresh={isFresh(turn.id)}
          readAt={card.readAt}
          onReadAgain={onReadAgain}
        />
      );
    case "namespace.worklist":
      return (
        <WorklistBody
          result={card.data as NamespaceWorklist}
          namespace={namespace}
          blocked={gate("namespace.worklist")}
        />
      );
    case "graph":
      return null;
  }
}

/**
 * One card in the conversation: Loom's own read for a starter, with the person's token. It
 * says what it is ("Loom's own read · <time>", or "Read <time>" once restored from History),
 * reads again on request, and links to the page that owns it. Its heading (level 3) sits one
 * level under the panel's title. Landing, it never moves the focus; its heading takes the
 * focus from a "Read again" that leaves while focused and from the tune card's "Refresh
 * drafts".
 */
export function Card({ turn }: { turn: Turn }) {
  const card = turn.card as TurnCard;
  const namespace = useChat((s) => s.namespace) ?? "";
  const header = useStore((s) => s.identity?.namespace ?? "");
  // A page or the drawer shows the header's namespace: a card read in another opens nothing.
  const linked = namespace === header;
  const gate = useCardGate(namespace);
  const head = useId();
  const starter = starterOf(card.op);
  const fresh = isFresh(turn.id);
  const blockedNow = gate(card.op);
  const reread = (args?: CardArgs) => readCard(turn.id, blockedNow, args);
  // A turn asked again reads its card again once the role has loaded; a gate that still refuses is said on the card.
  useEffect(() => {
    if (card.again && blockedNow !== ROLE_LOADING) readCard(turn.id, blockedNow);
  }, [card.again, blockedNow, turn.id]);
  const thing = starter.title.toLowerCase();
  // A subject's card is named with its subject too (the line Inspection draws), so two of
  // them in one conversation read apart.
  const named = card.op === "memory.inspect" && card.data !== undefined ? `${head} ${head}-subject` : head;
  return (
    <section
      aria-labelledby={named}
      aria-busy={card.busy || undefined}
      className="pane-card space-y-3 text-sm"
      data-testid="assistant-card"
      data-card={card.op}
    >
      <SectionHeading id={head} level={3} label={starter.title} focusable />
      <Controls card={card} reread={reread} blocked={blockedNow} />
      {card.unanswered && (
        <p className="text-xs text-text-muted">{`Ask AI can't answer: ${card.unanswered}. This is Loom's own read.`}</p>
      )}
      {!linked && (
        <p className="text-xs text-text-muted">{`Read in ${namespace}: switch to it to open what this card names.`}</p>
      )}
      {card.op === "graph" ? (
        <div className="space-y-2">
          <p className="text-text-muted">The graph shows how the facts in your memories connect.</p>
          <Button
            disabled={!linked}
            type="secondary"
            htmlType="button"
            onClick={() => openGraphAt(card.args.entity ?? "", { from: PAGE_NAMES[useStore.getState().view] })}
          >
            {card.args.entity ? `Open the graph at ${card.args.entity}` : "Open the graph"}
          </Button>
        </div>
      ) : card.busy && card.data === undefined ? (
        <Loading layout="inline" label={`Loading the ${thing}…`} />
      ) : card.error ? (
        <p
          className={card.failed ? "text-sm text-danger" : "text-sm text-text-muted"}
          role={card.failed ? "alert" : undefined}
          data-testid="assistant-card-refused"
        >
          {card.error}
        </p>
      ) : card.data !== undefined ? (
        <CardBoundary key={card.readAt}>
          <CardLinked.Provider value={linked}>
            <CardSection.Provider value={{ prefix: head, level: SECTION_LEVEL }}>
              <Body
                turn={turn}
                card={card}
                gate={gate}
                head={head}
                // The read replaces the body, and with it the button pressed: the heading,
                // which stays, takes the focus first.
                onReadAgain={() => {
                  document.getElementById(head)?.focus();
                  reread();
                }}
              />
            </CardSection.Provider>
          </CardLinked.Provider>
        </CardBoundary>
      ) : card.readAt ? (
        <p className="text-sm text-text-muted">This read was too large to keep in this browser: read it again.</p>
      ) : null}
      {card.op !== "graph" && (
        <div className="flex flex-wrap items-center gap-3 text-xs text-text-muted">
          {card.readAt && (
            <span data-testid="assistant-card-provenance">
              {fresh ? "Loom's own read · " : "Read "}
              <ListTime time={new Date(card.readAt).toISOString()} />
            </span>
          )}
          {/* No second read in this visit; the stored copy drops the flag, so opening the
              conversation again offers it. */}
          {!card.absent && <ReadAgain reason={gate(card.op)} heading={head} onRead={() => reread()} />}
          {linked && footer(card)}
        </div>
      )}
    </section>
  );
}
