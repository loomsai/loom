import { Fragment } from "react";
import { Select } from "@clickhouse/click-ui/Select";
import type { Inbox, InboxCount } from "../../api/tasks";
import { Tip } from "../../components/ui";
import { type Group, groupOf } from "../../lib/tasks";

/**
 * The page's scope, the inbox: on a wide screen a rail of every inbox the namespace owns
 * with its open tasks by group from `task.counts` ("1 in triage · 3 to do · 2 running ·
 * 1 waiting"), "All inboxes" first; on a phone the same choice as one Click UI Select.
 * Registering an inbox is in the page's options menu.
 */
export const ALL_INBOXES = "*";

/** An inbox's open tasks by the list's groups (`groupOf`): an open question waits blocked
 *  on a person. A question for another person is counted apart (`others`), as the list a
 *  picked inbox opens with shows only the questions for you. */
export interface RailCounts extends Record<Exclude<Group, "closed">, number> {
  others: number;
}

const NONE: RailCounts = { triage: 0, todo: 0, in_progress: 0, waiting: 0, others: 0 };

/** Each count's words, in the list's order. */
const PARTS: [keyof RailCounts, string][] = [
  ["triage", "in triage"],
  ["todo", "to do"],
  ["in_progress", "running"],
  ["waiting", "waiting"],
];

export function railCounts(counts: readonly InboxCount[]): Map<string, RailCounts> {
  const by = new Map<string, RailCounts>();
  for (const c of counts) {
    const group = groupOf(c.status);
    if (group === "closed") continue;
    const e = by.get(c.inbox) ?? { ...NONE };
    e[c.for_me === false ? "others" : group] += c.n;
    by.set(c.inbox, e);
  }
  return by;
}

function totalsOf(counts: Map<string, RailCounts> | null): RailCounts | undefined {
  if (!counts) return undefined;
  const total = { ...NONE };
  for (const c of counts.values()) {
    for (const [k] of PARTS) total[k] += c[k];
    total.others += c.others;
  }
  return total;
}

/** What an inbox with no open task for you holds: open questions for others, or none. */
const nothingWords = (c: RailCounts) => (c.others > 0 ? "nothing for you" : "empty");

/** "3 to do · 2 running · 1 waiting", "empty", or "" before the counts land. */
export function countLine(c: RailCounts | undefined): string {
  if (!c) return "";
  const parts = PARTS.filter(([k]) => c[k] > 0).map(([k, words]) => `${c[k]} ${words}`);
  return parts.length ? parts.join(" · ") : nothingWords(c);
}

/** What the rail's folder leaves out: the inbox's description and the agent that owns it. */
function InboxTip({ inbox }: { inbox: Inbox }) {
  return (
    <>
      {inbox.description && <div>{inbox.description}</div>}
      {inbox.owner_agent && <div>Owner agent: {inbox.owner_agent}</div>}
    </>
  );
}

function CountText({ c }: { c: RailCounts | undefined }) {
  if (!c)
    return (
      <span className="cnt" aria-hidden="true">
        …
      </span>
    );
  const shown = PARTS.filter(([k]) => c[k] > 0);
  if (shown.length === 0) return <span className="cnt">{nothingWords(c)}</span>;
  return (
    <span className="cnt tabular">
      {shown.map(([k, words], i) => (
        <Fragment key={k}>
          {i > 0 && " · "}
          <b>{c[k]}</b> {words}
        </Fragment>
      ))}
    </span>
  );
}

interface Props {
  inboxes: Inbox[];
  counts: Map<string, RailCounts> | null;
  picked: string;
  onPick: (inbox: string) => void;
}

const countsOf = (counts: Map<string, RailCounts> | null, inbox: string) =>
  counts?.get(inbox) ?? (counts ? NONE : undefined);

export function InboxRail({ inboxes, counts, picked, onPick }: Props) {
  return (
    <div>
      <h2 id="tq-rail-inboxes" className="section-label mb-1.5 ml-2">
        Inboxes
      </h2>
      <nav aria-labelledby="tq-rail-inboxes">
        {inboxes.length > 1 && (
          <button
            type="button"
            className="tq-inbox"
            aria-current={picked === ALL_INBOXES}
            onClick={() => onPick(ALL_INBOXES)}
          >
            <span className="nm">All inboxes</span>
            <CountText c={totalsOf(counts)} />
          </button>
        )}
        {inboxes.map((i) => (
          <Tip key={i.inbox} content={<InboxTip inbox={i} />} side="right" disabled={!i.description && !i.owner_agent}>
            <button
              type="button"
              className="tq-inbox"
              aria-current={picked === i.inbox}
              onClick={() => onPick(i.inbox)}
            >
              <span className="nm">{i.inbox}</span>
              <CountText c={countsOf(counts, i.inbox)} />
            </button>
          </Tip>
        ))}
      </nav>
    </div>
  );
}

/** The rail on a phone: one Select, its options carrying the same counts. */
export function InboxSelect({ inboxes, counts, picked, onPick }: Props) {
  const label = (name: string, c: RailCounts | undefined) => {
    const line = countLine(c);
    return line ? `${name} · ${line}` : name;
  };
  return (
    // The options name inboxes with their counts, so the field needs no visible label.
    <Select value={picked} onSelect={onPick} triggerProps={{ "aria-label": "Inbox" }}>
      {inboxes.length > 1 && <Select.Item value={ALL_INBOXES}>{label("All inboxes", totalsOf(counts))}</Select.Item>}
      {inboxes.map((i) => (
        <Select.Item key={i.inbox} value={i.inbox}>
          {label(i.inbox, countsOf(counts, i.inbox))}
        </Select.Item>
      ))}
    </Select>
  );
}
