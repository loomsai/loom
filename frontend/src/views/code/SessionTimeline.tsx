/**
 * SessionTimelinePage — one coding-agent session's code lookups in order, at the Repositories
 * address `?session=<id>[&compare=<id>][&hours=<n>]`: each code call the session made and each
 * local read or search its code hook checked, across the repositories the caller reads, a page
 * at a time. The Agent use tab's session list and a run's replay open it, with a way back. The
 * person's calls that named no session are a lane of their own, never merged into the steps,
 * counted or compared. Compare marks what only one of two sessions touched. The server decides
 * which steps the caller sees and whose query text it reads; the page draws what it answers.
 */
import { useCallback, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { CodeRepoSummary } from "../../api";
import {
  codeAgentSessions,
  codeSessionTimeline,
  TIMELINE_DEFAULT_HOURS,
  TIMELINE_MAX_HOURS,
  type AgentSessionRow,
  type CodeSessionTimeline,
  type CompareBlock,
  type TimelineStep,
} from "../../api/agentUse";
import { CopyButton } from "../../components/CopyButton";
import { EmptyState } from "../../components/EmptyState";
import { NameBadge } from "../../components/AgentBadge";
import { ScopeBadge } from "../../components/ScopeBadge";
import { RowSkeleton } from "../../components/Skeleton";
import { Alert, Chip, fieldError, ListRow, LoadingSkeleton, PageHeader, SectionHeading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { focusInMain, ListState } from "../../components/ui/ListState";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { PageContainer } from "../../layout/PageContainer";
import { elapsedText } from "../../lib/agentUse";
import { clientLabel, EMPTY_WORDS } from "../../lib/agentUseWords";
import { errorLine } from "../../lib/errorWords";
import { fmtInt, hoursSince, listTime } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { readBackLabel } from "../../lib/place";
import { isSessionId } from "../../lib/sessionId";
import { setViewParam, urlParam, useStore } from "../../lib/state";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { useRowNav } from "../../lib/useRowNav";
import { TimelineStepRow } from "./TimelineStepRow";

const PAGE = "Repositories";
/** The names each side of a compare lists before "Show all". */
const NAMES_SHOWN = 10;
/** The window the compare dialog lists sessions of, in days. */
const COMPARE_DAYS = 28;

/** A session id cut to fit a label. */
const short = (id: string) => id.slice(0, 12);

/** The compared session the address names: a session id other than this one, else none. */
function comparedWith(id: string | null, session: string): string | null {
  return isSessionId(id) && id !== session ? id : null;
}

/** The hours the address names, within what the timeline reads. */
function windowHours(hours: string | null): number {
  const h = Math.trunc(Number(hours));
  return h > 0 ? Math.min(h, TIMELINE_MAX_HOURS) : TIMELINE_DEFAULT_HOURS;
}

/** A window of hours in words: "36 hours", "2 days"; past 48 hours whole days, rounded down so
 *  that nothing recorded "in the last 39 days" stays true of a window of 937 hours. */
function windowWords(hours: number): string {
  if (hours <= 48 && hours % 24 !== 0) return `${fmtInt(hours)} hour${hours === 1 ? "" : "s"}`;
  const days = Math.floor(hours / 24);
  return `${fmtInt(days)} day${days === 1 ? "" : "s"}`;
}

/** The answer on screen, with the read it answers and the steps of every page loaded. */
interface Shown {
  key: string;
  data: CodeSessionTimeline;
  steps: TimelineStep[];
  next: string;
}

/** The rows open in one list, by their place in it. */
function useOpenRows(): {
  open: ReadonlySet<number>;
  toggle: (i: number) => void;
  show: (i: number) => void;
  clear: () => void;
} {
  const [open, setOpen] = useState<ReadonlySet<number>>(new Set());
  const toggle = useCallback((i: number) => {
    setOpen((prev) => {
      const next = new Set(prev);
      if (!next.delete(i)) next.add(i);
      return next;
    });
  }, []);
  const show = useCallback((i: number) => setOpen((prev) => (prev.has(i) ? prev : new Set(prev).add(i))), []);
  const clear = useCallback(() => setOpen(new Set()), []);
  return { open, toggle, show, clear };
}

export function SessionTimelinePage({
  org,
  session,
  repos,
}: {
  org: string;
  session: string;
  /** The Repositories page's rows, which name each step's branch; null until read. */
  repos: readonly CodeRepoSummary[] | null;
}) {
  const navigate = useStore((s) => s.navigate);
  // The compared session and the window are the address's; changing them rewrites the entry.
  const [compare, setCompareState] = useState(() => comparedWith(urlParam("compare"), session));
  const [hours, setHoursState] = useState(() => windowHours(urlParam("hours")));
  const [reads, setReads] = useState(0);
  const [shown, setShown] = useState<Shown | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<unknown>(null);
  const [picking, setPicking] = useState(false);
  const [laneOpen, setLaneOpen] = useState(false);
  const { open: opened, toggle: toggleStep, show: openStep, clear: closeSteps } = useOpenRows();
  const { open: laneOpened, toggle: toggleLaneStep, clear: closeLaneSteps } = useOpenRows();
  const key = `${session}\n${compare ?? ""}\n${hours}`;
  const keyRef = useRef(key);
  keyRef.current = key;
  const stepsList = useRef<HTMLDivElement | null>(null);
  const stepsNav = useRowNav();
  const laneNav = useRowNav();

  const setCompare = (id: string | null) => {
    setCompareState(id);
    setViewParam("compare", id);
  };
  const setHours = (h: number) => {
    setHoursState(h);
    setViewParam("hours", String(h));
  };

  // A change of the compared session or the window reads page 1 again; the answer on screen
  // stays, busy, until it lands, and one for a read the page has left is dropped.
  useAbortableEffect(
    (signal, live) => {
      setLoading(true);
      setError(null);
      setMoreError(null);
      setLoadingMore(false);
      return codeSessionTimeline(
        { org, session_id: session, compare_with: compare ?? "", since_hours: hours },
        { signal },
      ).then(
        (data) => {
          if (!live()) return;
          setShown({ key, data, steps: data.steps, next: data.next_cursor });
          closeSteps();
          closeLaneSteps();
          setLoading(false);
        },
        (e: unknown) => {
          if (!live()) return;
          setError(e);
          setLoading(false);
        },
      );
    },
    [org, key, reads],
  );

  const steps = shown?.steps ?? [];
  // Whether the answer on screen is of the read the address names. While another read is under
  // way, or after it failed, it is of a read the page has left: its cursor is bound to that
  // read's compare and window, so it offers no Load more, and it marks no compare.
  const current = shown?.key === key;
  const more = current && !!shown?.next;
  const markShown = useLastPageFocus({
    loading: loadingMore,
    more,
    rows: () =>
      [...(stepsList.current?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [
        el.dataset.step ?? "",
        el,
      ]),
    fallback: () => null,
  });

  // Load more extends the steps of the read on screen only; the lane and the compare block
  // came with page 1.
  const loadMore = async () => {
    if (!current || !shown?.next) return;
    const at = shown.key;
    markShown(steps.map((_, i) => String(i)));
    setLoadingMore(true);
    setMoreError(null);
    try {
      const page = await codeSessionTimeline({
        org,
        session_id: session,
        compare_with: compare ?? "",
        since_hours: hours,
        cursor: shown.next,
      });
      if (keyRef.current !== at) return;
      setShown((s) => (s && s.key === at ? { ...s, steps: [...s.steps, ...page.steps], next: page.next_cursor } : s));
    } catch (e) {
      if (keyRef.current === at) setMoreError(e);
    } finally {
      if (keyRef.current === at) setLoadingMore(false);
    }
  };

  // The step each event id and trace id names, for a follow-up's link to its answer.
  const answerAt = useMemo(() => {
    const at = new Map<string, number>();
    steps.forEach((s, i) => {
      for (const id of [s.event_id, s.trace_run_id]) if (id && !at.has(id)) at.set(id, i);
    });
    return at;
  }, [steps]);
  const answerAtRef = useRef(answerAt);
  answerAtRef.current = answerAt;
  const follow = useCallback(
    (follows: string) => {
      const i = answerAtRef.current.get(follows);
      if (i === undefined) return;
      openStep(i);
      stepsList.current?.querySelector<HTMLElement>(`[data-step="${i}"]`)?.focus();
    },
    [openStep],
  );
  const branches = useMemo(() => new Map((repos ?? []).map((r) => [r.namespace, r.branch])), [repos]);
  // A lane call can be on a repository no step is on, and its row then names it as the steps' do.
  const manyRepos = useMemo(
    () => new Set([...steps, ...(shown?.data.unattributed ?? [])].map((s) => s.namespace)).size > 1,
    [steps, shown],
  );

  const back = readBackLabel();
  const backLink = (
    <div className="mb-2">
      <Link
        component="button"
        type="button"
        size="sm"
        onClick={() => (back ? history.back() : navigate("code", { query: {} }))}
      >
        <Icon name="arrow-left" size="sm" aria-hidden="true" />
        Back to {back ?? PAGE}
      </Link>
    </div>
  );
  const data = shown?.data ?? null;
  const header = (
    <PageHeader
      title="Session timeline"
      description="Each code lookup and each local read or search the code hook checked in this session, in order, across the repositories you can read."
      actions={
        data && (
          <>
            {compare && (
              <>
                <Chip
                  label={`Compared with ${short(compare)}`}
                  selected
                  onRemove={() => setCompare(null)}
                  removeLabel="Stop comparing"
                />
                <Link
                  component="button"
                  type="button"
                  size="sm"
                  onClick={() =>
                    navigate("code", {
                      query: { session: compare, hours: String(hours) },
                      back: `session ${short(session)}`,
                    })
                  }
                >
                  {`Open ${short(compare)}`}
                </Link>
              </>
            )}
            <Button type="secondary" htmlType="button" onClick={() => setPicking(true)}>
              Compare with…
            </Button>
          </>
        )
      }
    >
      <span className="font-mono text-xs">{session.slice(0, 16)}</span>
      <CopyButton text={session} label="Copy session id" className="shrink-0" />
      {data?.client && <Badge text={clientLabel(data.client)} state="neutral" size="sm" />}
      <ScopeBadge kind="org" value={org} />
    </PageHeader>
  );

  if (!shown && isOpAbsent(error))
    return (
      <PageContainer>
        {backLink}
        {header}
        <p className="text-sm text-text-muted">This server does not show session timelines yet.</p>
      </PageContainer>
    );

  const reread = () => setReads((n) => n + 1);
  const lane = data?.unattributed ?? [];
  const comparing = current && !!data?.compare;
  const who = data?.own ? "Your account" : data?.actor || "This person";
  // Each step's time, and each lane call's, counts from the session's first step.
  const start = data?.first_ts ?? "";
  return (
    <PageContainer>
      {backLink}
      {header}
      {/* The page has no Refresh, and picking the failed read's compare or window again
          changes nothing: Try again reads it again. */}
      {shown && error !== null && (
        <div className="mb-2 flex flex-wrap items-center gap-x-2 text-xs text-text-muted">
          <p role="status">
            {`Showing the last read; couldn't refresh the session: ${errorLine(error, { read: true })}`}
          </p>
          <Button
            type="empty"
            htmlType="button"
            onClick={() => {
              // Try again leaves with this line: focus goes to the page's heading, as ListState's Retry does.
              focusInMain(null);
              reread();
            }}
          >
            Try again
          </Button>
        </div>
      )}
      {data ? (
        <div className="space-y-5" aria-busy={loading || undefined}>
          {steps.length === 0 ? (
            <EmptyTimeline reason={data.empty_reason} hours={hours} onLookBack={() => setHours(TIMELINE_MAX_HOURS)} />
          ) : (
            <>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-muted">
                <span className="tabular">
                  {[
                    `${fmtInt(data.total_steps)} step${data.total_steps === 1 ? "" : "s"}`,
                    data.first_ts && data.last_ts && `${listTime(data.first_ts)} to ${listTime(data.last_ts)}`,
                    data.own && "your session",
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
                {!data.own && data.actor && (
                  <>
                    <NameBadge name={data.actor} />
                    <span>You see this session as a maintainer of the repositories it touched.</span>
                  </>
                )}
              </div>
              {current && compare && <Compared compare={compare} block={data.compare} hours={hours} />}
              {data.truncated && (
                <Alert
                  state="info"
                  text={
                    <>
                      <strong className="font-medium">More than 5,000 steps.</strong> The timeline shows the first 5,000
                      of this session.
                    </>
                  }
                />
              )}
              <section>
                <SectionHeading level={2} label="Steps" />
                <div
                  id="session-steps"
                  ref={(el) => {
                    stepsList.current = el;
                    stepsNav(el);
                  }}
                  className="space-y-2"
                >
                  {steps.map((s, i) => (
                    <TimelineStepRow
                      // Pages only append, so a step keeps its place.
                      key={i}
                      step={s}
                      index={i}
                      start={start}
                      branch={branches.get(s.namespace) ?? null}
                      manyRepos={manyRepos}
                      open={opened.has(i)}
                      onToggle={toggleStep}
                      followAt={stepFollowAt(s, answerAt, steps, start)}
                      onFollow={follow}
                      comparing={comparing}
                    />
                  ))}
                </div>
                {/* Outside the rows' one tab stop: the button is a stop of its own. */}
                {more && (
                  <div className="mt-3 flex flex-wrap items-center gap-3">
                    <BusyButton type="secondary" htmlType="button" busy={loadingMore} onClick={() => void loadMore()}>
                      Load more
                    </BusyButton>
                    <span className="text-xs text-text-muted tabular">
                      {`${fmtInt(steps.length)} of ${fmtInt(data.total_steps)} steps`}
                    </span>
                  </div>
                )}
                {moreError !== null && (
                  <p role="status" className="mt-2 text-xs text-text-muted">
                    {`Couldn't load more steps: ${errorLine(moreError, { read: true })}`}
                  </p>
                )}
              </section>
              {lane.length > 0 && (
                <section>
                  <SectionHeading
                    level={2}
                    label="Session unknown"
                    count={lane.length}
                    hint={`${who} made these code tool calls in this session's time window; they carried no session id, from a client whose connection does not say which session it belongs to. They may belong to this session or to another one running at the same time.`}
                    fold={{ open: laneOpen, onToggle: () => setLaneOpen(!laneOpen), controls: "session-unknown" }}
                  />
                  <div id="session-unknown" ref={laneNav} hidden={!laneOpen} className="space-y-2">
                    {laneOpen &&
                      lane.map((s, i) => (
                        <TimelineStepRow
                          key={i}
                          step={s}
                          index={i}
                          start={start}
                          branch={branches.get(s.namespace) ?? null}
                          manyRepos={manyRepos}
                          open={laneOpened.has(i)}
                          onToggle={toggleLaneStep}
                          followAt={null}
                          onFollow={follow}
                          comparing={false}
                        />
                      ))}
                  </div>
                </section>
              )}
            </>
          )}
        </div>
      ) : error !== null ? (
        <ListState kind="error" things="the session" error={error} onRetry={reread} />
      ) : (
        <LoadingSkeleton label="Loading the session">
          <div className="space-y-2">
            {[0, 1, 2, 3].map((i) => (
              <RowSkeleton key={i} />
            ))}
          </div>
        </LoadingSkeleton>
      )}
      {picking && (
        <CompareDialog
          org={org}
          session={session}
          namespace={steps[0]?.namespace ?? ""}
          repos={repos}
          onClose={() => setPicking(false)}
          onPick={(id, firstTs) => {
            setPicking(false);
            setCompare(id);
            if (firstTs) {
              const h = Math.min(TIMELINE_MAX_HOURS, hoursSince(firstTs));
              if (h > hours) setHours(h);
            }
          }}
        />
      )}
    </PageContainer>
  );
}

/** For a step that follows an answer, when that answer was, if it is loaded; else null. */
function stepFollowAt(
  step: TimelineStep,
  answerAt: ReadonlyMap<string, number>,
  steps: readonly TimelineStep[],
  start: string,
): string | null {
  const i = step.follows ? answerAt.get(step.follows) : undefined;
  return i === undefined ? null : elapsedText(start, steps[i].ts);
}

function EmptyTimeline({ reason, hours, onLookBack }: { reason: string; hours: number; onLookBack: () => void }) {
  if (reason === "trace_log_off") {
    const [title, description] = EMPTY_WORDS.trace_log_off;
    return <EmptyState icon="history" title={title} description={description} />;
  }
  return (
    <EmptyState
      icon="history"
      title="No code lookups to show"
      description={`Nothing is recorded for this session in the repositories you can read in the last ${windowWords(hours)}. You see your own sessions; a repository's maintainers see everyone's.`}
      action={hours < TIMELINE_MAX_HOURS ? { label: "Look back 180 days", onClick: onLookBack } : undefined}
    />
  );
}

/** What only one of the two sessions touched: the files and the symbols, each side. */
function Compared({ compare, block, hours }: { compare: string; block: CompareBlock | null; hours: number }) {
  if (!block)
    return (
      <p className="text-sm text-text-muted">
        {`No step of ${short(compare)} is recorded in the repositories you can read in the last ${windowWords(hours)}, so nothing is compared.`}
      </p>
    );
  return (
    <section className="grid gap-4 md:grid-cols-2">
      <CompareSide title="Only in this session" side={block.only_here} none="Nothing only here." />
      <CompareSide title={`Only in ${short(compare)}`} side={block.only_there} none="Nothing only there." />
    </section>
  );
}

function CompareSide({ title, side, none }: { title: string; side: CompareBlock["only_here"]; none: string }) {
  return (
    <div>
      <SectionHeading level={2} label={title} />
      {side.paths.length === 0 && side.symbols.length === 0 ? (
        <p className="text-sm text-text-muted">{none}</p>
      ) : (
        <div className="space-y-2">
          <TouchedNames label="Files" names={side.paths} />
          <TouchedNames label="Symbols" names={side.symbols} />
        </div>
      )}
    </div>
  );
}

function TouchedNames({ label, names }: { label: string; names: readonly string[] }) {
  const [all, setAll] = useState(false);
  if (names.length === 0) return null;
  return (
    <div>
      <div className="text-xs font-medium text-text-muted">{`${label} (${fmtInt(names.length)})`}</div>
      <ul className="font-mono text-xs">
        {(all ? names : names.slice(0, NAMES_SHOWN)).map((n) => (
          <li key={n} className="break-all">
            {n}
          </li>
        ))}
      </ul>
      {names.length > NAMES_SHOWN && (
        <Button type="empty" htmlType="button" onClick={() => setAll((v) => !v)}>
          {all ? "Show fewer" : `Show all ${fmtInt(names.length)}`}
        </Button>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Compare with another session
// ---------------------------------------------------------------------------

type Scope = "this" | "all";

/** The sessions read for one scope, appended in order. */
interface Listed {
  scope: Scope;
  rows: AgentSessionRow[];
  next: string;
}

function CompareDialog({
  org,
  session,
  namespace,
  repos,
  onClose,
  onPick,
}: {
  org: string;
  session: string;
  /** The session's first step's namespace: "This repository" lists every branch of it. "" when
   *  the session has no step. */
  namespace: string;
  repos: readonly CodeRepoSummary[] | null;
  onClose: () => void;
  onPick: (id: string, firstTs?: string) => void;
}) {
  const [scope, setScope] = useState<Scope>(namespace ? "this" : "all");
  const [listed, setListed] = useState<Listed | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [filter, setFilter] = useState("");
  const [pasted, setPasted] = useState("");
  const [pasteProblem, setPasteProblem] = useState<string | null>(null);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const rowNav = useRowNav();
  const ns = scope === "this" ? namespace : "";

  useAbortableEffect(
    (signal, live) => {
      setListed(null);
      setError(null);
      setLoadingMore(false);
      return codeAgentSessions({ org, namespace: ns, since_days: COMPARE_DAYS }, { signal }).then(
        (a) => {
          if (live()) setListed({ scope, rows: a.sessions, next: a.next_cursor });
        },
        (e: unknown) => {
          if (live()) setError(e);
        },
      );
    },
    [org, ns, scope],
  );

  const loadMore = async () => {
    if (!listed?.next) return;
    const at = listed.scope;
    setLoadingMore(true);
    setError(null);
    try {
      const page = await codeAgentSessions({ org, namespace: ns, since_days: COMPARE_DAYS, cursor: listed.next });
      if (scopeRef.current !== at) return;
      setListed((l) =>
        l && l.scope === at ? { ...l, rows: [...l.rows, ...page.sessions], next: page.next_cursor } : l,
      );
    } catch (e) {
      if (scopeRef.current === at) setError(e);
    } finally {
      if (scopeRef.current === at) setLoadingMore(false);
    }
  };

  const repoOf = useMemo(() => new Map((repos ?? []).map((r) => [r.namespace, r])), [repos]);
  // One repository's sessions name the branch; every repository's name the repository too.
  const label = (n: string) => {
    const r = repoOf.get(n);
    if (!r) return n;
    return scope === "this" ? r.branch : `${r.repo} @ ${r.branch}`;
  };
  const words = (s: AgentSessionRow) => {
    const first = s.namespaces[0] ? label(s.namespaces[0]) : "";
    const others = s.namespaces.length > 1 ? ` +${s.namespaces.length - 1}` : "";
    return [
      s.own ? "you" : s.actor,
      clientLabel(s.client),
      `${first}${others}`,
      listTime(s.last_ts),
      `${fmtInt(s.checked)} checked`,
    ]
      .filter(Boolean)
      .join(" · ");
  };
  const needle = filter.trim().toLowerCase();
  const others = (listed?.rows ?? []).filter((s) => s.session_id !== session);
  const matching = needle
    ? others.filter((s) =>
        [s.own ? "you" : s.actor, ...s.namespaces.map(label)].some((t) => t.toLowerCase().includes(needle)),
      )
    : others;

  const comparePasted = () => {
    const id = pasted.trim();
    if (!id) setPasteProblem("Paste a session id, or pick a session above.");
    else if (!isSessionId(id))
      setPasteProblem("A session id is 1 to 128 letters, digits, underscores, dots, colons or hyphens.");
    else if (id === session) setPasteProblem("That is this session's id; paste another session's.");
    else onPick(id);
  };

  return (
    <Modal
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title="Compare with another session"
      description="Pick a session to mark what only one of the two touched, or paste a session id."
      className="max-w-[560px] w-full"
    >
      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          comparePasted();
        }}
      >
        <div className="flex flex-wrap items-end gap-2">
          <Select
            label="Repositories"
            value={scope}
            onSelect={(v) => setScope(v === "this" ? "this" : "all")}
            className="w-48"
          >
            {namespace && <Select.Item value="this">This repository</Select.Item>}
            <Select.Item value="all">All you can read</Select.Item>
          </Select>
          <div className="min-w-40 flex-1">
            <SearchField
              value={filter}
              onChange={setFilter}
              placeholder="Filter by person or branch"
              aria-label="Filter by person or branch"
              // Enter would submit the form, comparing the pasted id.
              onKeyDown={(e) => {
                if (e.key === "Enter") e.preventDefault();
              }}
            />
          </div>
        </div>
        {error !== null && !listed ? (
          <p role="status" className="text-sm text-text-muted">
            {`Paste a session id instead; couldn't load sessions: ${errorLine(error, { read: true })}`}
          </p>
        ) : !listed ? (
          <LoadingSkeleton label="Loading sessions">
            <div className="space-y-2">
              <RowSkeleton />
              <RowSkeleton />
            </div>
          </LoadingSkeleton>
        ) : (
          <div className="space-y-2">
            {matching.length === 0 ? (
              <p className="text-sm text-text-muted">
                {others.length === 0
                  ? `No other session in the last ${COMPARE_DAYS} days; paste a session id.`
                  : "No loaded session matches; load more or paste a session id."}
              </p>
            ) : (
              <div ref={rowNav} className="max-h-72 space-y-1 overflow-y-auto">
                {matching.map((s) => (
                  <ListRow key={s.session_id}>
                    <button
                      type="button"
                      data-row-open=""
                      title={s.session_id}
                      onClick={() => onPick(s.session_id, s.first_ts)}
                      className="list-row-open block w-full text-left text-sm"
                    >
                      {words(s)}
                    </button>
                  </ListRow>
                ))}
              </div>
            )}
            {listed.next && (
              <BusyButton type="secondary" htmlType="button" busy={loadingMore} onClick={() => void loadMore()}>
                Load more
              </BusyButton>
            )}
            {error !== null && (
              <p role="status" className="text-xs text-text-muted">
                {`Couldn't load more sessions: ${errorLine(error, { read: true })}`}
              </p>
            )}
          </div>
        )}
        <TextField
          id="compare-session-id"
          label="Session id"
          value={pasted}
          onChange={(v) => {
            setPasted(v);
            setPasteProblem(null);
          }}
          {...fieldError("compare-session-id-error", pasteProblem)}
        />
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit">
            Compare
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
