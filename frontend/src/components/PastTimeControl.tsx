import { useEffect, useId, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Popover } from "@clickhouse/click-ui/Popover";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  getMemory,
  namespaceHistoryCoverage,
  type Coverage,
  type CoverageGap,
  type CoverageKind,
  type Identity,
  type MemoryDetail,
} from "../api";
import { errorLine } from "../lib/errorWords";
import { formatValue } from "../lib/format";
import { holdsLine, NOT_ANSWERED, redactionLine, SINCE, WITHHELD_WORDS } from "../lib/pastTimeWords";
import { setViewParam, useStore } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";
import { Alert } from "./ui";
import { PopoverTrigger } from "./ui/Menu";

/** The two times a read of the past is asked at; null where none is chosen. */
export interface PastTime {
  /** Record time: what a read at that instant would have returned. */
  knownAsOf: string | null;
  /** World time: what held on that date. */
  asOf: string | null;
}

const KNOWN_AS_OF = "known_as_of";
const AS_OF = "as_of";

/** The chosen times, kept in the address as `?known_as_of=` and `?as_of=`, so a reload, a
 *  copied link and Back show the same read. The setter rewrites the current entry, and
 *  every reader of the two times is drawn again: a time chosen under a memory's History
 *  is the time of the Memories list behind it. */
export function usePastTime(): [PastTime, (next: PastTime) => void] {
  const knownAsOf = useUrlParam(KNOWN_AS_OF);
  const asOf = useUrlParam(AS_OF);
  useStore((s) => s.pastTimeSeq);
  const set = (next: PastTime) => {
    setViewParam(KNOWN_AS_OF, next.knownAsOf);
    setViewParam(AS_OF, next.asOf);
    // The address moved without a navigation: each reader reads it again.
    useStore.setState((s) => ({ pastTimeSeq: s.pastTimeSeq + 1 }));
  };
  return [{ knownAsOf: knownAsOf || null, asOf: asOf || null }, set];
}

export function timeChosen(time: PastTime): boolean {
  return time.knownAsOf !== null || time.asOf !== null;
}

const GAP_WORDS: Record<string, string> = {
  before_retained_history: "The time asked is before the history this namespace keeps.",
  retention_window: "Keys past the retention window may have left.",
  pending: "Writes near the time asked may not have settled yet.",
  // True of a read by key (a key with more versions than one read counts) and of a
  // search (candidates ran out, the query could not be embedded, or documents live then
  // are stored under another embedding model); the sentence beside the mark says which.
  cut: "The read did not take everything that may answer, so more may exist.",
  date_not_stated: "The answer rests on a date the writer did not state.",
  below_precision: "A change is recorded in the very instant asked: it is counted, and may have come just after.",
  todays: "Today's state stands in for part of the content.",
};

// The words of a gap of the shared copies. A count, when a gap carries one, is the
// number of copies it leaves out.
const SHARED_GAP_WORDS: Record<string, string> = {
  before_retained_history: "Shared copies promoted before their history was kept are not shown.",
  pending: "Shared copies still arriving in the history are not shown.",
  cut: "The read did not take every shared copy that may answer, so more may exist.",
};

function gapLine(gap: CoverageGap): string {
  const shared = gap.kind === "shared" ? SHARED_GAP_WORDS[gap.reason] : undefined;
  const words = shared ?? GAP_WORDS[gap.reason] ?? gap.reason;
  return gap.count == null ? words : `${words} (${gap.count})`;
}

const LEVEL_WORDS: Record<string, string> = {
  exact: "as held then",
  identified: "which items, with today's content",
  today_only: "today's state",
  none: "not read at another time",
};

const TODAYS_WORDS: Record<string, string> = {
  ranking: "the ranking",
  vectors: "the vectors",
  access: "the access check",
  state: "the state",
  graph: "the graph",
  title: "the titles",
};

/** What in the answer is today's, in one sentence. */
function todaysLine(todays: string[]): string {
  return `Today's, not of the time asked: ${todays.map((name) => TODAYS_WORDS[name] ?? name).join(", ")}.`;
}

function kindLine(kind: CoverageKind): string {
  const level = LEVEL_WORDS[kind.level] ?? kind.level;
  return kind.retained_from ? `${kind.kind}: ${level}, kept from ${kind.retained_from}` : `${kind.kind}: ${level}`;
}

/** What a read of the namespace at `time` can answer for, asked before any content is
 *  read; null while no time is chosen, no namespace is named, or the server did not
 *  answer (a server without the op: the content answer's own block is then all there is). */
function useStatedCoverage(scope: { org: string; namespace: string } | null, time: PastTime): Coverage | null {
  const [stated, setStated] = useState<Coverage | null>(null);
  const org = scope?.org ?? "";
  const namespace = scope?.namespace ?? "";
  const { knownAsOf, asOf } = time;
  useEffect(() => {
    setStated(null);
    if (!org || !namespace || (knownAsOf === null && asOf === null)) return;
    const abort = new AbortController();
    namespaceHistoryCoverage(org, namespace, {
      known_as_of: knownAsOf ?? undefined,
      as_of: asOf ?? undefined,
      signal: abort.signal,
    })
      .then((answer) => {
        if (!abort.signal.aborted && answer.coverage) setStated(answer.coverage);
      })
      .catch(() => {
        // No pre-read sentence: the content answer carries its own block.
      });
    return () => abort.abort();
  }, [org, namespace, knownAsOf, asOf]);
  return stated;
}

/**
 * The two inputs of a read of the past, "As recorded at" and "About the date", and what
 * the answer shown covers: the coverage sentence, a "complete" or "incomplete" mark, and
 * the gaps and the kinds of content in a popover. With `scope`, the control asks what the
 * namespace can answer for at the chosen time before the page reads any content, and
 * shows that sentence and mark until the content answer's own block replaces them.
 * With `recordOnly` (a skill, a guide: content with a record time alone) the control
 * shows "As recorded at" by itself and leaves the date chosen elsewhere as it is.
 */
export function PastTimeControl({
  time,
  onChange,
  coverage,
  scope = null,
  recordOnly = false,
}: {
  time: PastTime;
  onChange: (next: PastTime) => void;
  /** The coverage block of the answer shown; null while none is. */
  coverage?: Coverage | null;
  /** The namespace the page reads, for the statement of what it can answer for. */
  scope?: { org: string; namespace: string } | null;
  /** Show the record time alone. */
  recordOnly?: boolean;
}) {
  const id = useId();
  const stated = useStatedCoverage(scope, time);
  const [knownAsOf, setKnownAsOf] = useState(time.knownAsOf ?? "");
  const [asOf, setAsOf] = useState(time.asOf ?? "");
  // The address moved under the form (Back, a link): show its times.
  useEffect(() => {
    setKnownAsOf(time.knownAsOf ?? "");
    setAsOf(time.asOf ?? "");
  }, [time.knownAsOf, time.asOf]);
  const shown = coverage ?? stated;
  const gaps = shown?.gaps ?? [];
  // Every kind is named by the statement alone: an answer of content names memory.
  const kinds = stated?.kinds ?? [];
  // A search says what in its answer is today's.
  const todays = coverage?.todays ?? [];
  // An uncounted gap is a time asked before the history of its kind starts; a counted
  // one counts the shared copies promoted before theirs began.
  const early = gaps
    .filter((gap) => gap.reason === "before_retained_history" && gap.count == null)
    .map((gap) => gap.kind);
  const beforeHistory = early.length > 0;
  const earliest =
    (stated?.kinds ?? shown?.kinds ?? []).find((kind) => early.includes(kind.kind))?.retained_from ?? null;
  return (
    <div className="space-y-2">
      <form
        className={`grid gap-2 items-end ${recordOnly ? "sm:grid-cols-[1fr_auto]" : "sm:grid-cols-[1fr_1fr_auto]"}`}
        onSubmit={(event) => {
          event.preventDefault();
          onChange({ knownAsOf: knownAsOf.trim() || null, asOf: recordOnly ? time.asOf : asOf.trim() || null });
        }}
      >
        <TextField
          id={`${id}-known`}
          label="As recorded at"
          placeholder="2030-01-31T09:00:00Z"
          value={knownAsOf}
          onChange={setKnownAsOf}
        />
        {!recordOnly && (
          <TextField
            id={`${id}-about`}
            label="About the date"
            placeholder="2030-01-31"
            value={asOf}
            onChange={setAsOf}
          />
        )}
        <div className="flex gap-2">
          <Button type="secondary" htmlType="submit">
            Show
          </Button>
          {(recordOnly ? time.knownAsOf !== null : timeChosen(time)) && (
            <Button
              type="empty"
              htmlType="button"
              onClick={() => onChange({ knownAsOf: null, asOf: recordOnly ? time.asOf : null })}
            >
              Today
            </Button>
          )}
        </div>
      </form>
      {shown && (
        <div className="flex flex-wrap items-center gap-2 text-sm" data-testid="past-time-coverage">
          <Badge
            size="sm"
            state={shown.complete ? "success" : "warning"}
            text={shown.complete ? "complete" : "incomplete"}
          />
          <span className="text-text-muted">{shown.summary}</span>
          {(gaps.length > 0 || kinds.length > 0 || todays.length > 0) && (
            <Popover>
              <PopoverTrigger>
                <Button type="empty" htmlType="button">
                  {gaps.length === 0 ? "What is covered" : gaps.length === 1 ? "1 gap" : `${gaps.length} gaps`}
                </Button>
              </PopoverTrigger>
              <Popover.Content align="start" aria-label="What the answer covers" className="max-w-[360px]">
                {gaps.length > 0 && (
                  <ul className="space-y-1 text-sm" aria-label="What the answer may leave out">
                    {gaps.map((gap) => (
                      <li key={`${gap.kind}:${gap.reason}`}>{gapLine(gap)}</li>
                    ))}
                  </ul>
                )}
                {kinds.length > 0 && (
                  <ul className="mt-2 space-y-1 text-sm text-text-muted" aria-label="Kinds of content">
                    {kinds.map((kind) => (
                      <li key={kind.kind}>{kindLine(kind)}</li>
                    ))}
                  </ul>
                )}
                {todays.length > 0 && <p className="mt-2 text-sm text-text-muted">{todaysLine(todays)}</p>}
              </Popover.Content>
            </Popover>
          )}
        </div>
      )}
      {shown && beforeHistory && earliest && (
        <div className="flex flex-wrap items-center gap-2 text-sm" data-testid="past-time-earliest">
          <span className="text-text-muted">{GAP_WORDS["before_retained_history"]}</span>
          <Button type="secondary" htmlType="button" onClick={() => onChange({ knownAsOf: earliest, asOf: time.asOf })}>
            {`Earliest recorded: ${earliest}`}
          </Button>
        </div>
      )}
    </div>
  );
}

/** What a read of one key at the chosen times answered. */
export type PastRead =
  | { state: "idle" }
  | { state: "loading" }
  | { state: "answered"; answer: MemoryDetail; coverage: Coverage }
  | { state: "failed"; message: string };

/** Reads `memoryKey` at `time` while `enabled` and a time is chosen. */
export function usePastRead(identity: Identity, memoryKey: string | null, time: PastTime, enabled: boolean): PastRead {
  const [read, setRead] = useState<PastRead>({ state: "idle" });
  // The parts, not the object: a parent rebuilds the identity on each render.
  const { org, namespace, agent, user_id, session_id } = identity;
  const { knownAsOf, asOf } = time;
  useEffect(() => {
    if (!enabled || !memoryKey || (knownAsOf === null && asOf === null)) {
      setRead({ state: "idle" });
      return;
    }
    const abort = new AbortController();
    setRead({ state: "loading" });
    // The whole identity, as the live read sends it: a row filed under a user or a
    // session is read under them.
    getMemory({ org, namespace, agent, user_id, session_id }, memoryKey, {
      known_as_of: knownAsOf ?? undefined,
      as_of: asOf ?? undefined,
      signal: abort.signal,
    })
      .then((answer) => {
        if (abort.signal.aborted) return;
        setRead(
          answer.coverage
            ? { state: "answered", answer, coverage: answer.coverage }
            : { state: "failed", message: NOT_ANSWERED },
        );
      })
      .catch((err: unknown) => {
        if (!abort.signal.aborted) setRead({ state: "failed", message: errorLine(err, { read: true }) });
      });
    return () => abort.abort();
  }, [enabled, memoryKey, org, namespace, agent, user_id, session_id, knownAsOf, asOf]);
  return read;
}

/** What a read at a time or of a version says when it serves no text, by its verdict. */
export const VERDICT_WORDS: Record<string, string> = {
  no_recorded_assertion: "Nothing was recorded under this key at that time.",
  not_retained: "This key is past its retention window, so what it held is not kept.",
  withdrawn: "What was recorded then was withdrawn.",
  ended: "What was recorded had ended by that date.",
  pending: "The time asked is too recent to be settled. Ask again shortly.",
  redacted: "This version was redacted. Its text is not kept.",
};

/** The value as recorded at the chosen times, with its `since` as a badge and the period
 *  it holds for; the verdict in words when nothing is served, and under a redacted
 *  version's verdict why it was redacted and the period it held for. */
export function PastTimeAnswer({ read }: { read: PastRead }) {
  if (read.state === "idle") return null;
  if (read.state === "loading") {
    return (
      <p role="status" className="text-sm text-text-muted">
        Reading what was recorded then
      </p>
    );
  }
  if (read.state === "failed") return <Alert role="alert" state="danger" size="small" text={read.message} />;
  const { answer } = read;
  const verdict = answer.verdict ?? "";
  const since = answer.since ? SINCE[answer.since] : undefined;
  if (answer.withheld) {
    return <p className="text-sm text-text-muted">{WITHHELD_WORDS}</p>;
  }
  // The server serves a period for a version it found, and a reason for a redacted one.
  const held = holdsLine(answer);
  const period = held && (
    <p className="text-xs text-text-muted" data-testid="past-time-period">
      {held}
    </p>
  );
  if (verdict !== "value" || !answer.found) {
    const redaction = redactionLine(answer.redaction_reason);
    return (
      <div className="space-y-1">
        <p className="text-sm text-text-muted" data-testid="past-time-verdict">
          {VERDICT_WORDS[verdict] ?? `Nothing is served for that time (${verdict}).`}
        </p>
        {redaction && (
          // A person's words: kept whole, broken anywhere.
          <p
            className="whitespace-pre-wrap text-xs text-text-muted [overflow-wrap:anywhere]"
            data-testid="past-time-redaction"
          >
            {redaction}
          </p>
        )}
        {period}
      </div>
    );
  }
  return (
    <div className="space-y-1" data-testid="past-time-value">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        {since && <Badge size="sm" state={since.state} text={since.text} />}
        {answer.recorded_at && <span>recorded {answer.recorded_at}</span>}
        {answer.actor && <span>by {answer.actor}</span>}
      </div>
      {period}
      <pre className="whitespace-pre-wrap break-words text-sm">{formatValue(answer.value)}</pre>
    </div>
  );
}
