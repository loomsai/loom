// A repository's Catch up tab: what merged in a folder, a file or a symbol since the reader
// last caught up there, oldest first and by module, each pull request opening its review
// brief. Loading the tab moves no position: only Mark as caught up keeps one, up to the
// newest pull request the list showed, read up to the time the first page was read.
import { useEffect, useId, useMemo, useRef, useState, type ChangeEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  CATCH_UP_MAX_LIMIT,
  codeCatchUp,
  type CatchUpPR,
  type CatchUpResponse,
  type CatchUpScope,
  type CodeId,
} from "../../api";
import { Skeleton } from "../../components/Skeleton";
import { toast, toastError, toastWithId } from "../../components/Toast";
import { ListRow, ListTime, LoadingSkeleton, SectionHeading, Unavailable } from "../../components/ui";
import { fieldError } from "../../components/ui/fieldError";
import { ListState } from "../../components/ui/ListState";
import {
  calledFrom,
  CATCH_UP_NEEDS_NEWER,
  checksSummary,
  markedCaughtUp,
  NOT_INDEXED,
  nothingSince,
  PICK_COMMIT,
  PICK_DATE,
  PICK_SCOPE,
  PR_HISTORY_OFF,
  rememberWords,
  SCOPE_WORDS,
  showNext,
  sinceHeader,
  truncationLead,
  TRY_AFTER_UPGRADE,
} from "../../lib/codeWords";
import { utcDay } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsentNotMissing } from "../../lib/opAbsent";
import { setViewParam, urlParam } from "../../lib/state";
import { useRowNav } from "../../lib/useRowNav";
import { LinkedRuns } from "./LinkedRuns";
import { DecisionRef } from "./WhyPanel";

type SinceMode = "last" | "date" | "commit";

const KINDS: CatchUpScope["kind"][] = ["prefix", "path", "symbol"];
const KIND_LABELS: Record<CatchUpScope["kind"], string> = { prefix: "A folder", path: "A file", symbol: "A symbol" };
const SINCE_OPTIONS = [
  { value: "last", label: "My last catch-up" },
  { value: "date", label: "A date" },
  { value: "commit", label: "A commit" },
];
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const COMMIT = /^[0-9a-fA-F]{7,40}$/;
// A changed definition's callers are named up to this many a pull request.
const CALLERS_SHOWN = 3;
// The last scopes read, per repository namespace, offered back as suggestions.
const RECENT_KEY = "loom_catch_up_scopes_v1";
const RECENT_KEPT = 5;
export const NOTHING_TO_MARK = "Nothing to mark";
export const RUNS_UNREAD = "Couldn't read the runs linked to these PRs.";

/** The address form of a scope: `<kind>:<value>`, `prefix:server/tasks/`. */
export function scopeText(s: CatchUpScope): string {
  return `${s.kind}:${s.value}`;
}

export function parseScope(text: string | null): CatchUpScope | null {
  if (!text) return null;
  const at = text.indexOf(":");
  const kind = KINDS.find((k) => k === text.slice(0, at));
  const value = text.slice(at + 1).trim();
  return kind && value ? { kind, value } : null;
}

/** A folder is sent with its trailing `/`, the way the server names a module. */
function scopeOf(kind: CatchUpScope["kind"], text: string): CatchUpScope | null {
  const value = text.trim();
  if (!value) return null;
  return { kind, value: kind === "prefix" && !value.endsWith("/") ? `${value}/` : value };
}

function sinceModeOf(since: string): SinceMode {
  if (DAY.test(since)) return "date";
  if (COMMIT.test(since)) return "commit";
  return "last";
}

function readRecent(namespace: string): string[] {
  try {
    const all: unknown = JSON.parse(localStorage.getItem(RECENT_KEY) || "{}");
    const list = all && typeof all === "object" ? (all as Record<string, unknown>)[namespace] : null;
    return Array.isArray(list) ? list.filter((s): s is string => typeof s === "string") : [];
  } catch {
    return [];
  }
}

function keepRecent(namespace: string, scope: CatchUpScope): string[] {
  const text = scopeText(scope);
  const next = [text, ...readRecent(namespace).filter((s) => s !== text)].slice(0, RECENT_KEPT);
  try {
    const all: unknown = JSON.parse(localStorage.getItem(RECENT_KEY) || "{}");
    const kept = all && typeof all === "object" && !Array.isArray(all) ? (all as Record<string, unknown>) : {};
    localStorage.setItem(RECENT_KEY, JSON.stringify({ ...kept, [namespace]: next }));
  } catch {
    /* storage refused: the suggestions come from this page's answers alone */
  }
  return next;
}

/** The newest pull request an answer lists by `(merged_at, pr_number)`, the pair the server's
 *  catch-up position orders by. */
function newestPr(a: CatchUpResponse): number {
  let newest: CatchUpPR | null = null;
  for (const g of a.groups) {
    for (const pr of g.prs) {
      if (
        !newest ||
        pr.merged_at > newest.merged_at ||
        (pr.merged_at === newest.merged_at && pr.pr_number > newest.pr_number)
      )
        newest = pr;
    }
  }
  return newest?.pr_number ?? 0;
}

const prCount = (a: CatchUpResponse) => a.groups.reduce((n, g) => n + g.prs.length, 0);

/** Whether a change to the scope field is a pick from its suggestions: a browser fills a
 *  datalist pick as one replacement (`insertReplacementText`, or an event that is no
 *  InputEvent), while each typed key is an InputEvent of its own. */
function pickedSuggestion(e: ChangeEvent<HTMLInputElement> | undefined): boolean {
  const native = e?.nativeEvent;
  return native !== undefined && (!("inputType" in native) || native.inputType === "insertReplacementText");
}

/** What a read asked for: where it starts and where it ends ('' for the indexed head). */
type Page = { since: string; until: string };
type Shown = { answer: CatchUpResponse; scope: CatchUpScope; page: Page; key: string };

function PrRow({
  pr,
  runsRead,
  onOpen,
}: {
  pr: CatchUpPR;
  runsRead: boolean;
  onOpen: (pr: number, title: string) => void;
}) {
  const callers = pr.callers_changed.slice(0, CALLERS_SHOWN);
  const moreCallers = pr.callers_changed.length - callers.length;
  const checks = checksSummary(pr.checks);
  const leftOut = pr.runs_left_out ?? 0;
  return (
    <ListRow>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-sm">
        <button
          type="button"
          data-row-open=""
          data-focus-key={`pr:${pr.pr_number}`}
          onClick={() => onOpen(pr.pr_number, pr.title)}
          className="list-row-open min-w-0 flex-1 truncate font-medium"
        >
          #{pr.pr_number} {pr.title}
        </button>
        {pr.author && <span className="text-xs text-text-muted">{pr.author}</span>}
        <ListTime time={pr.merged_at} className="text-xs text-text-muted" />
      </div>
      {pr.headline && <p className="m-0 mt-1 text-sm break-words">{pr.headline}</p>}
      {callers.length > 0 && (
        <p className="m-0 mt-1 text-xs text-text-muted">
          Changed callers:{" "}
          {callers.map((c, i) => (
            <span key={`${c.path}\n${c.symbol}`}>
              {i > 0 && ", "}
              <span className="font-mono">{c.symbol}</span> ({calledFrom(c.fan_in)})
            </span>
          ))}
          {moreCallers > 0 && ` and ${moreCallers} more`}
        </p>
      )}
      {checks && <p className="m-0 mt-1 text-xs text-text-muted">{checks}</p>}
      <div className="mt-1">
        {/* A list cut by the answer's bounds names no run, and that says nothing of who made it. */}
        {runsRead && !(pr.runs.length === 0 && leftOut > 0) && <LinkedRuns runs={pr.runs} compact />}
        {leftOut > 0 && (
          <p className="m-0 text-xs text-text-muted">
            {leftOut} more linked {leftOut === 1 ? "run is" : "runs are"} not listed
          </p>
        )}
      </div>
      {pr.decisions.length > 0 && (
        <ul className="m-0 mt-1 list-none space-y-0.5 p-0 text-xs">
          {pr.decisions.map((d) => (
            <DecisionRef key={`${d.namespace}\n${d.memory_key}`} d={d} className="list-row-control" />
          ))}
        </ul>
      )}
    </ListRow>
  );
}

export function CatchUpTab({ id, onOpenPr }: { id: CodeId; onOpenPr: (pr: number, title: string) => void }) {
  const fieldId = useId();
  const listId = useId();
  const commitId = useId();
  const dateRef = useRef<HTMLInputElement>(null);
  // What the address names: a reload or a copied link reads the same list.
  const [scope, setScope] = useState<CatchUpScope | null>(() => parseScope(urlParam("scope")));
  const [kind, setKind] = useState<CatchUpScope["kind"]>(() => scope?.kind ?? "prefix");
  const [draft, setDraft] = useState(() => scope?.value ?? "");
  const [mode, setMode] = useState<SinceMode>(() => sinceModeOf(urlParam("since") ?? ""));
  const [day, setDay] = useState(() => (mode === "date" ? (urlParam("since") ?? "") : ""));
  const [commitDraft, setCommitDraft] = useState(() => (mode === "commit" ? (urlParam("since") ?? "") : ""));
  const [commit, setCommit] = useState(commitDraft);
  const [focusDate, setFocusDate] = useState(false);
  // The page on screen past the first ("show the next 200"); null reads the first.
  const [page, setPage] = useState<Page | null>(null);
  // The end of the window the first page was read up to: the next page and Mark read to it,
  // so a pull request merged while the person reads is neither listed nor marked.
  const [pinnedUntil, setPinnedUntil] = useState("");
  const [shown, setShown] = useState<Shown | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [marking, setMarking] = useState(false);
  const [reads, setReads] = useState(0);
  const [recent, setRecent] = useState(() => readRecent(id.namespace));
  const [modules, setModules] = useState<ReadonlySet<string>>(() => new Set());

  const since =
    mode === "last" ? "last" : mode === "date" ? (DAY.test(day) ? day : null) : COMMIT.test(commit) ? commit : null;
  const query: Page | null = scope && since !== null ? (page ?? { since, until: "" }) : null;
  const queryKey = query && scope ? `${scopeText(scope)}\n${query.since}\n${query.until}\n${reads}` : "";

  // A new scope or start reads the first page again, up to a new end.
  const restart = () => {
    setPage(null);
    setPinnedUntil("");
  };
  const applyScope = (next: CatchUpScope | null) => {
    if (!next || (scope && scopeText(next) === scopeText(scope))) return;
    setScope(next);
    setViewParam("scope", scopeText(next));
    restart();
  };
  const applySince = (next: string) => {
    setViewParam("since", next === "last" ? null : next);
    restart();
  };

  useAbortableEffect(
    async (signal, live) => {
      if (!query || !scope) return;
      setBusy(true);
      setError(null);
      setAbsent(false);
      try {
        const answer = await codeCatchUp(id, { scope, since: query.since, until: query.until }, signal);
        if (!live()) return;
        setShown({ answer, scope, page: query, key: queryKey });
        if (!query.until) setPinnedUntil(answer.until_at);
        setModules((had) => {
          const more = answer.groups.map((g) => g.module).filter((m) => !had.has(m));
          return more.length ? new Set([...had, ...more]) : had;
        });
        setRecent(keepRecent(id.namespace, scope));
      } catch (e) {
        if (!live()) return;
        if (isOpAbsentNotMissing(e)) setAbsent(true);
        else setError(e);
      } finally {
        if (live()) setBusy(false);
      }
    },
    [id.org, id.namespace, queryKey],
  );

  useEffect(() => {
    if (!focusDate) return;
    dateRef.current?.focus();
    setFocusDate(false);
  }, [focusDate]);

  const suggestions = useMemo(() => {
    const own = recent.map(parseScope).filter((s): s is CatchUpScope => s?.kind === kind);
    const values = [...own.map((s) => s.value), ...(kind === "prefix" ? modules : [])];
    return [...new Set(values)];
  }, [recent, modules, kind]);

  // The list the body shows, and so the one Mark as caught up marks: none while the body asks
  // for a date or a commit, says the server needs an upgrade or shows a failed read.
  const listed = since !== null && !absent && error === null ? shown : null;
  const answer = listed?.answer ?? null;
  const count = answer ? prCount(answer) : 0;
  const lastPr = answer ? newestPr(answer) : 0;
  const rowNav = useRowNav({ enabled: count > 0 });

  const mark = async () => {
    if (!listed || marking) return;
    setMarking(true);
    try {
      // The list on screen, to the end its first page was read up to.
      const until = listed.page.until || listed.answer.until_at;
      const out = await codeCatchUp(id, { scope: listed.scope, since: listed.page.since, until, remember: true });
      if (out.remembered) {
        toast(markedCaughtUp(newestPr(out)), "ok");
        setMode("last");
        applySince("last");
        setReads((n) => n + 1);
      } else {
        toastWithId(rememberWords(out.remember_cause), "info", null);
      }
    } catch (e) {
      toastError("Mark as caught up", e);
    } finally {
      setMarking(false);
    }
  };

  const pickSince = (v: string) => {
    const next: SinceMode = v === "date" ? "date" : v === "commit" ? "commit" : "last";
    if (next === mode) return;
    setMode(next);
    const value = next === "last" ? "last" : next === "date" ? day : commit;
    if (sinceModeOf(value) === next) applySince(value);
    else setViewParam("since", null);
  };
  const settleCommit = () => {
    if (commitDraft === commit || !COMMIT.test(commitDraft)) return;
    setCommit(commitDraft);
    applySince(commitDraft);
  };
  const commitProblem = commitDraft && !COMMIT.test(commitDraft) ? PICK_COMMIT : null;

  const runsRead = !(answer?.causes ?? []).includes("runs_unread");
  const current = listed !== null && listed.key === queryKey;

  let body;
  if (!scope) {
    body = <ListState kind="empty" icon="history" title="Pick an area" description={PICK_SCOPE} />;
  } else if (since === null) {
    body = <p className="text-sm text-text-muted">{mode === "date" ? PICK_DATE : PICK_COMMIT}</p>;
  } else if (absent) {
    body = <ListState kind="empty" icon="history" title={CATCH_UP_NEEDS_NEWER} description={TRY_AFTER_UPGRADE} />;
  } else if (error !== null) {
    body = <ListState kind="error" things="what merged here" error={error} onRetry={() => setReads((n) => n + 1)} />;
  } else if (!answer || !listed) {
    body = (
      <LoadingSkeleton label="Loading what merged here">
        <div className="space-y-2">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      </LoadingSkeleton>
    );
  } else if (!answer.coverage.indexed) {
    body = <ListState kind="empty" icon="history" title="Not indexed" description={NOT_INDEXED} />;
  } else if (answer.coverage.pr_history === "off") {
    body = <ListState kind="empty" icon="history" title="PR history is off" description={PR_HISTORY_OFF} />;
  } else {
    body = (
      <div className="space-y-3" aria-busy={(busy && !current) || undefined}>
        <p className="m-0 text-sm">
          {sinceHeader(
            answer.since_resolved,
            answer.since_at,
            listed.page.since,
            listed.scope,
            answer.coverage.receipts,
          )}{" "}
          <Link
            component="button"
            type="button"
            size="sm"
            onClick={() => {
              // As the Since choice does: the address names the start and the first page reads again.
              pickSince("date");
              setFocusDate(true);
            }}
          >
            Pick an earlier date
          </Link>
        </p>
        {count === 0 && <p className="m-0 text-sm text-text-muted">{nothingSince(utcDay(answer.since_at))}</p>}
        {answer.truncated && (
          <p className="m-0 text-sm">
            {truncationLead(count, lastPr)}{" "}
            <Link
              component="button"
              type="button"
              size="sm"
              onClick={() => setPage({ since: answer.next_since, until: pinnedUntil })}
            >
              {showNext(CATCH_UP_MAX_LIMIT)}
            </Link>
          </p>
        )}
        {!runsRead && <p className="m-0 text-sm text-text-muted">{RUNS_UNREAD}</p>}
        {count > 0 && (
          <div ref={rowNav} className="space-y-4">
            {answer.groups.map((g) => (
              <section key={g.module} className="space-y-2">
                <SectionHeading label={g.module} count={g.prs.length} level={2} />
                {g.prs.map((pr) => (
                  <PrRow key={pr.pr_number} pr={pr} runsRead={runsRead} onOpen={onOpenPr} />
                ))}
              </section>
            ))}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <form
        className="flex flex-wrap items-end gap-3"
        onSubmit={(e) => {
          e.preventDefault();
          applyScope(scopeOf(kind, draft));
        }}
      >
        <Select
          label="Look at"
          value={kind}
          onSelect={(v) => {
            const next = KINDS.find((k) => k === v) ?? "prefix";
            setKind(next);
            applyScope(scopeOf(next, draft));
          }}
          className="w-36"
        >
          {KINDS.map((k) => (
            <Select.Item key={k} value={k}>
              {KIND_LABELS[k]}
            </Select.Item>
          ))}
        </Select>
        <div className="w-80 max-w-full">
          <TextField
            id={fieldId}
            label={SCOPE_WORDS[kind].replace(/^./, (c) => c.toUpperCase())}
            className="font-mono"
            list={listId}
            autoComplete="off"
            maxLength={512}
            value={draft}
            onChange={(v, e) => {
              setDraft(v);
              // A suggestion picked from the list reads at once; a typed value waits for Show,
              // so a folder typed past a suggestion is not read halfway.
              if (pickedSuggestion(e) && suggestions.includes(v)) applyScope(scopeOf(kind, v));
            }}
          />
          <datalist id={listId}>
            {suggestions.map((s) => (
              <option key={s} value={s} />
            ))}
          </datalist>
        </div>
        <Button type="secondary" htmlType="submit">
          Show
        </Button>
      </form>
      <div className="flex flex-wrap items-end gap-3">
        <div className="flex flex-col gap-1">
          <span className="text-xs text-text-muted">Since</span>
          <ButtonGroup aria-label="Since" options={SINCE_OPTIONS} selected={mode} onClick={pickSince} />
        </div>
        {mode === "date" && (
          <label className="flex flex-col gap-1 text-xs text-text-muted">
            Date
            <input
              ref={dateRef}
              type="date"
              value={day}
              onChange={(e) => {
                setDay(e.target.value);
                if (DAY.test(e.target.value)) applySince(e.target.value);
              }}
              className="w-44"
            />
          </label>
        )}
        {mode === "commit" && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              settleCommit();
            }}
          >
            <TextField
              id={commitId}
              label="Commit"
              className="font-mono"
              maxLength={40}
              value={commitDraft}
              onChange={setCommitDraft}
              onBlur={settleCommit}
              {...fieldError(`${commitId}-error`, commitProblem)}
            />
          </form>
        )}
        <div className="ml-auto">
          <Unavailable reason={count === 0 ? NOTHING_TO_MARK : null}>
            <Button type="primary" htmlType="button" onClick={() => void mark()} loading={marking}>
              Mark as caught up
            </Button>
          </Unavailable>
        </div>
      </div>
      {body}
    </div>
  );
}
