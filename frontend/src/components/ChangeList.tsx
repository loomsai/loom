import { useMemo, useRef, useState, type ReactNode } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import {
  listMemoryAgents,
  memoryChanges,
  type Identity,
  type MemoryChange,
  type MemoryChangeKind,
  type MemoryChangesResponse,
} from "../api";
import { PageContainer } from "../layout/PageContainer";
import { humanizeError } from "../lib/errorWords";
import { displayAgent, SENTINEL_AGENTS } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { AGENT, EVERY_AGENT, noChangeLine, showingLine, UNTIL } from "../lib/pastTimeWords";
import { setViewParam, useStore } from "../lib/state";
import { dayBound } from "./DateRange";
import { MemoryTabs } from "./MemoryTabs";
import { ScopeBadge } from "./ScopeBadge";
import { Alert, Chip, ListRow, LoadingSkeleton, PageHeader } from "./ui";
import { BusyButton } from "./ui/BusyButton";
import { RowSkeleton } from "./Skeleton";

/** The address key that names the record time a change list opens after. */
export const CHANGED_SINCE = "changed_since";

/** Open the change list after `since`, or with null go back to the list. */
export function showChangedSince(since: string | null): void {
  setViewParam(CHANGED_SINCE, since);
  // The address moved without a navigation: each reader reads it again.
  useStore.setState((s) => ({ pastTimeSeq: s.pastTimeSeq + 1 }));
}

const KINDS: { kind: MemoryChangeKind; state: BadgeState }[] = [
  { kind: "added", state: "success" },
  { kind: "revised", state: "info" },
  { kind: "retired", state: "warning" },
  { kind: "deleted", state: "danger" },
  { kind: "restored", state: "success" },
];

/** A change list with no `coverage` is from a server that did not read the window: it is
 *  an error, never shown as what changed. */
const NOT_ANSWERED =
  "The server did not say what the list of changes covers: its answer carries no coverage. Nothing is shown; try again.";

/** What a first page sent to narrow its read: only the keys that were sent. */
interface Sent {
  until?: string;
  agent?: string;
  kinds?: MemoryChangeKind[];
}

type Read =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | { state: "answered"; changes: MemoryChange[]; last: MemoryChangesResponse; sent: Sent };

/** The value of the Agent select's first item: no agent narrows the read. */
const EVERY = "*";

/**
 * The keys that changed after a record time: a filter row that ends the period on a day
 * and keeps the list to one agent, the count of each kind for the whole window as chips
 * that keep the rows to the kinds pressed, then one row a key with its kind, when the
 * change took effect and who wrote it. No row shows a text; a key opens its memory with
 * the change's two versions ticked for a comparison. The coverage sentence says whether the
 * list is whole, and beside Load more a sentence says how many of the changed keys are
 * listed.
 */
export function ChangeList({ since, identity }: { since: string; identity: Identity }) {
  const inspect = useStore((s) => s.inspect);
  const [read, setRead] = useState<Read>({ state: "loading" });
  const [more, setMore] = useState<{ busy: boolean; error: string | null }>({ busy: false, error: null });
  // The kinds the rows are kept to; none keeps every kind. The counts are never narrowed.
  const [kinds, setKinds] = useState<MemoryChangeKind[]>([]);
  // The local day the period ends with, and the one agent whose keys are listed.
  const [day, setDay] = useState<string | null>(null);
  const [agent, setAgent] = useState<string | null>(null);
  // The counts of the first page of a window, kept while a pressed chip reads the rows again.
  const [counted, setCounted] = useState<{ of: string; counts: MemoryChangesResponse["counts"] } | null>(null);
  const windowRead = `${identity.org}/${identity.namespace}/${since}/${day ?? ""}/${agent ?? ""}`;
  // The agents with a live row in the namespace, and those of every row listed since the
  // list was mounted.
  const [writers, setWriters] = useState<string[]>([]);
  const [listed, setListed] = useState<string[]>([]);
  const sawAgents = (changes: MemoryChange[]) =>
    setListed((seen) => {
      const next = [...new Set([...seen, ...changes.map((c) => c.agent)])];
      return next.length === seen.length ? seen : next;
    });
  // The read the list shows: a page of an earlier window, namespace or choice of filters is dropped.
  const shown = useRef(0);
  useAbortableEffect(
    async (signal, live) => {
      shown.current += 1;
      setRead({ state: "loading" });
      setMore({ busy: false, error: null });
      // A day that has not ended bounds nothing, and the server refuses a bound in the
      // future. Both instants are ISO 8601 in UTC, which order as text.
      const until = day ? dayBound(day, true) : "";
      const sent: Sent = {
        ...(until && until < new Date().toISOString() ? { until } : {}),
        ...(agent ? { agent } : {}),
        ...(kinds.length ? { kinds } : {}),
      };
      try {
        const first = await memoryChanges(identity, since, { ...sent, signal });
        if (!live()) return;
        if (!first.coverage) {
          setRead({ state: "failed", message: NOT_ANSWERED });
          return;
        }
        setCounted({ of: windowRead, counts: first.counts });
        sawAgents(first.changes);
        setRead({ state: "answered", changes: first.changes, last: first, sent });
      } catch (e) {
        if (live()) setRead({ state: "failed", message: humanizeError(e, { read: true }) });
      }
    },
    [identity.org, identity.namespace, identity.user_id, identity.session_id, since, kinds.join(","), day, agent],
  );
  useAbortableEffect(
    (signal, live) => {
      setWriters([]);
      // The directory covers the whole namespace. A restricted caller uses the listed writers.
      if (identity.user_id !== "*") return;
      listMemoryAgents({ org: identity.org, namespace: identity.namespace }, { signal })
        .then((agents) => live() && setWriters(agents))
        .catch(() => {
          // The select needs no answer: it still offers Every agent and the agents of the rows listed.
        });
    },
    [identity.org, identity.namespace, identity.user_id],
  );
  // Neither source alone names every agent: a page is in key order with the agent first,
  // so it may hold one agent, and the namespace's writers leave out an agent whose rows
  // are all deleted, which a change list shows.
  const agents = useMemo(
    () =>
      [...new Set([...writers, ...listed, ...(agent ? [agent] : [])])]
        .filter((name) => name && !SENTINEL_AGENTS.has(name))
        .sort(),
    [writers, listed, agent],
  );
  // One wrapper in every state, the filter row its first child: a field whose change
  // started a read stays mounted, with its focus, whatever the read answers.
  const under = (body: ReactNode) => (
    <div>
      <div className="mb-3 flex flex-wrap items-end gap-3">
        <label className="flex items-center gap-1.5 text-sm">
          <span className="text-text-muted">{UNTIL}</span>
          <input type="date" value={day ?? ""} onChange={(e) => setDay(e.target.value || null)} />
        </label>
        <Select
          label={AGENT}
          value={agent ?? EVERY}
          onSelect={(value) => setAgent(value === EVERY ? null : value)}
          className="w-56"
        >
          <Select.Item value={EVERY}>{EVERY_AGENT}</Select.Item>
          {agents.map((name) => (
            <Select.Item key={name} value={name}>
              {displayAgent(name)}
            </Select.Item>
          ))}
        </Select>
      </div>
      {body}
    </div>
  );
  if (read.state === "failed") return under(<Alert role="alert" state="danger" size="small" text={read.message} />);
  const counts = counted?.of === windowRead ? counted.counts : null;
  const chips = counts && (
    <fieldset className="mb-2 flex flex-wrap items-center gap-2 text-sm">
      <legend className="sr-only">Kinds of change shown</legend>
      {KINDS.map(({ kind }) => (
        <Chip
          key={kind}
          label={`${kind} ${(counts[kind] ?? 0).toLocaleString()}`}
          selected={kinds.includes(kind)}
          onClick={() => setKinds((cur) => (cur.includes(kind) ? cur.filter((k) => k !== kind) : [...cur, kind]))}
        />
      ))}
    </fieldset>
  );
  if (read.state === "loading") {
    return under(
      <div data-testid="change-list-loading">
        {chips}
        <LoadingSkeleton label="Loading what changed">
          <RowSkeleton kind="memory" />
        </LoadingSkeleton>
      </div>,
    );
  }
  const { changes, last, sent } = read;
  const loadMore = async () => {
    const mine = shown.current;
    setMore({ busy: true, error: null });
    try {
      // The server binds the cursor to `since`, `until`, the agent and the kinds as sent,
      // and the cursor holds the first page's time: the next page sends what its first
      // page sent. Nothing is computed again, since a day may end between two presses.
      const next = await memoryChanges(identity, since, { ...sent, cursor: last.next_cursor ?? undefined });
      if (shown.current !== mine) return;
      if (!next.coverage) {
        setMore({ busy: false, error: NOT_ANSWERED });
        return;
      }
      sawAgents(next.changes);
      setRead({ state: "answered", changes: [...changes, ...next.changes], last: next, sent });
      setMore({ busy: false, error: null });
    } catch (e) {
      if (shown.current === mine) setMore({ busy: false, error: humanizeError(e, { read: true }) });
    }
  };
  // The keys of the asked kinds the read has not listed yet, as the last page counts them.
  const left = last.coverage.gaps.find((gap) => gap.kind === "memory" && gap.reason === "cut")?.count;
  return under(
    <div data-testid="change-list">
      {chips}
      <div className="mb-3 flex flex-wrap items-center gap-2 text-sm" data-testid="change-list-coverage">
        <Badge
          size="sm"
          state={last.coverage.complete ? "success" : "warning"}
          text={last.coverage.complete ? "complete" : "incomplete"}
        />
        <span className="text-text-muted">{last.coverage.summary}</span>
      </div>
      {changes.length === 0 && !last.next_cursor && (
        <p className="text-sm text-text-muted">
          {noChangeLine({ agent: sent.agent ?? null, kinds: Boolean(sent.kinds), bounded: Boolean(sent.until) })}
        </p>
      )}
      <div className="space-y-2">
        {changes.map((c) => (
          <ListRow key={`${c.agent}/${c.user_id}/${c.session_id}/${c.memory_key}`}>
            <div className="flex flex-wrap items-center gap-2">
              <Badge size="sm" state={KINDS.find((k) => k.kind === c.kind)?.state ?? "neutral"} text={c.kind} />
              <Button
                type="empty"
                htmlType="button"
                className="list-row-control"
                onClick={() =>
                  inspect(c.memory_key, {
                    agent: c.agent,
                    userId: c.user_id,
                    sessionId: c.session_id,
                    namespace: identity.namespace,
                    exact: true,
                    // A key with no version before the window has nothing to compare.
                    ...(c.version_before_text
                      ? { versions: [c.version_before_text, c.version_after_text] as [string, string] }
                      : {}),
                  })
                }
              >
                {c.memory_key}
              </Button>
              <span className="text-xs text-text-muted">
                {`${c.changed_at}${c.actor ? ` · ${c.actor}` : ""}${c.agent ? ` · ${displayAgent(c.agent)}` : ""}`}
              </span>
            </div>
          </ListRow>
        ))}
      </div>
      {more.error && <Alert role="alert" state="danger" size="small" className="mt-3" text={more.error} />}
      {last.next_cursor && (
        <div className="mt-4 flex flex-wrap items-center gap-3">
          <BusyButton type="secondary" htmlType="button" busy={more.busy} onClick={() => void loadMore()}>
            Load more
          </BusyButton>
          {/* Mounted with the first cut page, so the count of a later page is announced. */}
          <span role="status" className="text-sm text-text-muted">
            {left == null ? "" : showingLine(changes.length, changes.length + left)}
          </span>
        </div>
      )}
    </div>,
  );
}

/** The Memories page as a change list: what changed in the namespace after `since`. */
export function MemoriesChanged({
  since,
  identity,
  children,
}: {
  since: string;
  identity: Identity;
  children?: ReactNode;
}) {
  return (
    <PageContainer className="pb-24">
      <PageHeader title="Memories" description={`The keys that changed after ${since}, without their text.`}>
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      <MemoryTabs active="memories" />
      {children}
      <div className="mb-3">
        <Button type="secondary" htmlType="button" onClick={() => showChangedSince(null)}>
          Back to the list
        </Button>
      </div>
      {/* Another namespace or record time starts with no day, no agent and no kind. */}
      <ChangeList identity={identity} key={`${identity.org}/${identity.namespace}/${since}`} since={since} />
    </PageContainer>
  );
}
