import { useCallback, useEffect, useId, useMemo, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { Select } from "@clickhouse/click-ui/Select";
import { Table, type TableRowType } from "@clickhouse/click-ui/Table";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { NameBadge } from "../components/AgentBadge";
import { GuidanceLabel } from "../components/GuidanceLabel";
import {
  listMemories,
  searchMemory,
  listSearchTraceLog,
  type Coverage,
  type Identity,
  type MyNamespaceEntry,
  type SearchHit,
  type SearchTraceLogRow,
} from "../api";
import { type NewReportSearch, searchReference } from "../api/reports";
import { PageLink } from "../components/PageLink";
import { PastTimeControl, usePastTime } from "../components/PastTimeControl";
import { NOT_ANSWERED, SINCE, WITHHELD_WORDS } from "../lib/pastTimeWords";
import { REQUEST, REQUEST_LINK } from "../lib/runsWords";
import { useStore, useIdentity } from "../lib/state";
import { PageContainer } from "../layout/PageContainer";
import { MemoryReadScope } from "../components/MemoryReadScope";
import { MemoryTabs } from "../components/MemoryTabs";
import { EmptyState } from "../components/EmptyState";
import { ScopeBadge } from "../components/ScopeBadge";
import { Alert, Chip, ListTime, Loading, PageHeader, SectionHeading, TabTrigger, TipTarget } from "../components/ui";
import { DegradedNotes } from "../components/ui/DegradedNotes";
import { ListState } from "../components/ui/ListState";
import { ListToolbar } from "../components/ui/ListToolbar";
import { displayAgent, previewValue, SENSITIVE_LABEL } from "../lib/format";
import { ApiError } from "../lib/errors";
import { errorLine, humanizeError } from "../lib/errorWords";
import {
  KEYWORD_PAGE,
  searchReadIds,
  keywordThenRanked,
  namesWriter,
  parseSearchQuery,
  resolveSearchWriter,
  rowIdOf,
  type SearchWriter,
} from "../lib/memoriesSearch";
import { sharedMine } from "../lib/sharedReads";
import { PHONE_QUERY, useMedia } from "../lib/useMedia";
import { signed, termText, whyTerms } from "../lib/whyNote";
import { AskAboutThis, exact, quoted } from "../components/AskAboutThis";
import { ReportMissingButton } from "../flows/ReportProblemButton";

// One recorded search, expanded in place. A person reading "my agent answered badly an
// hour ago" needs more than the top score and the first eight keys — they need every key
// WITH its score (the two arrays are parallel on the wire), the whole query as it was
// sent, and which op sent it — a memory.ask query is what someone typed, a memory.search
// query from a harness may be text it composed.
const KEYS_FOLDED = 8;
const QUERY_FOLD_CHARS = 280;

/** Keys paired with their scores. A row written before scores were recorded
 *  (or a truncated projection) has fewer scores than keys; those keys show
 *  without a number rather than borrowing a neighbour's. */
export function pairKeysWithScores(keys: string[], scores: number[]): { key: string; score: number | null }[] {
  return keys.map((key, i) => ({ key, score: i < scores.length ? scores[i] : null }));
}

/** The badge's words for the operation that ran a recorded search; its tooltip keeps the name. */
const SEARCH_VIA: Record<string, string> = {
  "memory.search": "search",
  "memory.ask": "question",
  "context.pack": "session context",
  "search.query": "agent search tool",
};

function RecallHistoryRow({ r }: { r: SearchTraceLogRow }) {
  const [allKeys, setAllKeys] = useState(false);
  const [fullQuery, setFullQuery] = useState(false);
  const pairs = pairKeysWithScores(r.returned_keys, r.returned_scores);
  const shown = allKeys ? pairs : pairs.slice(0, KEYS_FOLDED);
  // Bars are relative to the row's own best score, so a weak result set still
  // shows its shape instead of eight slivers.
  const top = pairs.reduce((m, p) => Math.max(m, p.score ?? 0), 0);
  const longQuery = r.query.length > QUERY_FOLD_CHARS;
  return (
    <div className="rounded-xl border border-border bg-surface px-3 py-2.5">
      <div className="flex items-baseline justify-between gap-3">
        <div className="min-w-0 text-sm text-text">
          {r.query !== "" ? (
            <>
              <div className={`break-words whitespace-pre-wrap ${longQuery && !fullQuery ? "line-clamp-3" : ""}`}>
                {r.query}
              </div>
              {longQuery && (
                <Button type="empty" htmlType="button" onClick={() => setFullQuery((v) => !v)} className="mt-0.5">
                  {fullQuery ? "Show less" : `Show full query (${r.query.length.toLocaleString()} chars)`}
                </Button>
              )}
            </>
          ) : (
            <span className="italic text-text-muted">wording not recorded</span>
          )}
        </div>
        <ListTime time={r.ts} className="text-xs text-text-muted" />
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-muted">
        <span>
          <strong className="text-text">{r.result_count}</strong> of {r.top_k} returned
        </span>
        <span>{r.latency_ms} ms</span>
        {/* retrieval_risk is Literal["low","medium","high","abstain"],
            so the "abstain" band and abstain=true are the same fact.
            Showing both read as two separate problems ("abstained ·
            risk abstain"). One chip: the abstain outcome if it
            happened, otherwise the band when it is worth flagging. */}
        {r.abstain ? (
          <TipTarget tip="Nothing passed the relevance floor, so loom returned no answer rather than a weak guess.">
            <Badge text="abstained" state="warning" size="sm" />
          </TipTarget>
        ) : (
          (r.retrieval_risk === "medium" || r.retrieval_risk === "high") && (
            <TipTarget tip="Results were returned, but confidence was below the comfortable band.">
              <Badge text={`${r.retrieval_risk} risk`} state="warning" size="sm" />
            </TipTarget>
          )
        )}
        {r.operation !== "" && (
          <TipTarget
            tip={`How this search was asked (${r.operation}). A question and the agents' search tool carry the wording a person gave; a direct search carries whatever the calling program composed.`}
          >
            <Badge text={`via ${SEARCH_VIA[r.operation] ?? "another call"}`} state="neutral" size="sm" />
          </TipTarget>
        )}
        <span>{displayAgent(r.agent)}</span>
        {r.run_id !== "" && r.run_id !== "-" && <span>run {r.run_id}</span>}
      </div>
      {pairs.length > 0 && (
        <div className="mt-2 flex justify-end text-xs text-text-muted">
          <TipTarget tip="blended rank score at the time of the search" underline>
            score
          </TipTarget>
        </div>
      )}
      {pairs.length > 0 && (
        <ul className="mt-0.5 space-y-0.5" aria-label="Returned memories with scores">
          {shown.map(({ key, score }) => (
            <li key={key} className="grid grid-cols-[minmax(0,1fr)_3.5rem] items-center gap-x-2 text-xs">
              <span className="min-w-0 break-all font-mono text-text-muted">{key}</span>
              <span className="text-right font-mono tabular-nums text-text">
                {score == null ? "–" : score.toFixed(3)}
              </span>
              <div className="col-span-2 h-0.5 rounded-full bg-surface-2 overflow-hidden" aria-hidden="true">
                <div
                  className="h-full bg-accent"
                  style={{
                    width: `${score == null || top <= 0 ? 0 : Math.max(0, Math.min(100, (score / top) * 100)).toFixed(1)}%`,
                  }}
                />
              </div>
            </li>
          ))}
          {pairs.length > KEYS_FOLDED && (
            <li>
              <Button type="empty" htmlType="button" onClick={() => setAllKeys((v) => !v)} className="mt-1">
                {allKeys ? "Show fewer" : `Show all ${pairs.length}`}
              </Button>
            </li>
          )}
        </ul>
      )}
    </div>
  );
}

// Why the history is empty, from the server's `empty_reason`. An answer without one (a
// server one build behind) and a code this page has no words for read as nothing
// searched; under a run filter that case keeps the run's own sentence.
function emptyHistoryWhy(reason: string, runFilter: string | null): string {
  if (reason === "log_off")
    return "This deployment does not record searches. An operator can turn that on in Deployment settings.";
  if (reason === "own_rows_only")
    return "No search of yours in this window. An admin of this namespace sees everyone's.";
  return runFilter
    ? "A search is listed under a run when the agent tags it with the run, as the coding-agent plugins and the SDK's run scope do; this run's searches, if any, were not tagged."
    : "Nothing was searched in this window.";
}

// Searches that already ran, newest first. The scoring panel above re-runs a
// query against memory as it is NOW; only this can answer "my agent answered
// badly an hour ago — what did it actually retrieve then", because the memory
// may have changed since. Read-only, VIEWER, namespace-scoped server-side, so a
// non-operator sees their own history without an admin doing anything.
function RecallHistory() {
  const identity = useIdentity();
  // A run's replay opens this tab filtered to that run's recorded searches; the chip
  // clears it. Any window, since a run may be older than the default seven days.
  const runFilter = useStore((s) => s.recallRunFilter);
  const setRunFilter = useStore((s) => s.setRecallRunFilter);
  const [rows, setRows] = useState<SearchTraceLogRow[] | null>(null);
  const [emptyReason, setEmptyReason] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [hours, setHours] = useState(168);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setLoading(true);
      setError(null);
      try {
        const r = await listSearchTraceLog(identity, {
          since_hours: runFilter ? 720 : hours,
          limit: 100,
          ...(runFilter ? { run_id: runFilter } : {}),
        });
        if (!cancelled) {
          setRows(r.rows || []);
          setEmptyReason(r.empty_reason ?? "");
        }
      } catch (e) {
        if (!cancelled) {
          setError(e);
          setRows([]);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [identity, hours, runFilter, retry]);

  // Recording is an operator switch (LOOM_SEARCH_TRACE_LOG_ENABLED) and the
  // query wording needs the namespace's own consent on top, so "empty" has two
  // very different causes. Saying which one avoids reading a settings choice as
  // a broken page.
  const anyQueryText = rows != null && rows.some((r) => r.query !== "");

  return (
    <>
      <div className="flex items-center justify-between gap-3 mb-3">
        <p className="text-sm text-text-muted max-w-2xl">
          Searches that already happened — what came back, whether recall abstained, and how long it took.
        </p>
        <Select
          value={String(hours)}
          onSelect={(v) => setHours(Number(v))}
          triggerProps={{ "aria-label": "Time window" }}
          className="w-40 shrink-0"
        >
          <Select.Item value="24">Last 24 hours</Select.Item>
          <Select.Item value="168">Last 7 days</Select.Item>
          <Select.Item value="720">Last 30 days</Select.Item>
        </Select>
      </div>

      {runFilter && (
        <div className="mb-3 flex items-center gap-2 text-xs">
          <span className="text-text-muted">Searches under run</span>
          <Chip
            label={runFilter.length > 28 ? `${runFilter.slice(0, 28)}…` : runFilter}
            mono
            selected
            tip="Remove to show every recorded search again"
            onRemove={() => setRunFilter(null)}
          />
          <span className="text-text-muted">last 30 days</span>
        </div>
      )}

      {loading && <Loading layout="inline" label="Loading recorded searches" className="px-1 mb-2" />}
      {error !== null && (
        <ListState kind="error" things="recorded searches" error={error} onRetry={() => setRetry((n) => n + 1)} />
      )}

      {rows != null && !loading && error === null && rows.length === 0 && (
        <EmptyState
          icon="history"
          title={runFilter ? "No recorded searches under this run" : "No recorded searches"}
          description={emptyHistoryWhy(emptyReason, runFilter)}
        />
      )}

      {rows != null && rows.length > 0 && (
        <>
          {!anyQueryText && (
            <div className="mb-3 rounded-lg border border-border bg-surface-2 px-3 py-2 text-xs text-text-muted">
              Search wording isn&apos;t being recorded, so these rows show what was retrieved but not what was asked.
              Turn it on for this namespace in its settings &mdash;{" "}
              <em>&ldquo;Record what I search and what I store&rdquo;</em>.
            </div>
          )}
          <div className="space-y-2" aria-busy={loading || undefined}>
            {rows.map((r, i) => (
              <RecallHistoryRow key={`${r.ts}-${i}`} r={r} />
            ))}
          </div>
        </>
      )}
    </>
  );
}

/** One row of the Memories list's search order: a keyword match, a ranked hit, or both. */
interface RecallRow {
  id: string;
  key: string;
  text: string;
  memoryType: string;
  keyword: boolean;
  writer: SearchWriter;
  hit?: SearchHit;
  version?: string; // the keyword row's revision, which a ranked hit must match to merge into it
  preview?: boolean; // a hit beside a row of another revision: the inspector would open that row
}

// Writer lookups a search runs at once.
const LOOKUPS_IN_FLIGHT = 4;

function canInspect(row: RecallRow): boolean {
  return namesWriter(row.writer) && !row.preview && !row.key.startsWith("chunk:");
}

function recallRowId(
  namespace: string,
  row: Pick<SearchHit, "namespace" | "agent" | "user_id" | "session_id" | "memory_key">,
  unidentified: string,
): string {
  return namesWriter(row) ? rowIdOf(namespace, row) : unidentified;
}

// The entity boost has its own column; the other terms that moved a hit sit under its score.
const ENTITY = "entity";

const NUMERIC = "block w-full text-right [@media(max-width:768px)]:text-left tabular-nums";
// Under 769 px Click UI's Table lays each row out as a card of wrapping cells: the key and
// the value take a whole line each, the figures pair up two to a line, and none may grow
// past the card.
const CARD = "[@media(max-width:768px)]:min-w-0 [@media(max-width:768px)]:basis-1/2";
const CARD_WIDE = "[@media(max-width:768px)]:min-w-0 [@media(max-width:768px)]:basis-full";
// Shown to everyone: each row's "Ask", unavailable with why to a role the assistant does not admit.
const ASK_HEADERS = [
  { label: <span className={NUMERIC}>#</span>, width: "48px" },
  { label: "Key", width: "24%" },
  { label: "Value" },
  { label: <span className={NUMERIC}>Similarity</span>, width: "96px" },
  { label: "Score", width: "160px" },
  { label: <span className={NUMERIC}>Entity</span>, width: "80px" },
  { label: "Type", width: "140px" },
  { label: <span className="sr-only">Assistant</span>, width: "96px" },
];

// What matched a hit of a search at another time, in the badge's words and its tooltip's.
const MATCHED_ON: Record<string, { text: string; tip: string }> = {
  vector: { text: "by meaning", tip: "matched by the stored vector of a text unchanged since" },
  words: { text: "by words", tip: "matched by the words of the text held then" },
};

// The agent a namespace's shared copies are held under.
const SHARED_AGENT = "_shared";

// What happened since to a shared copy served by a search at another time: a copy leaves
// the shared set by a demotion.
const SHARED_SINCE: typeof SINCE = {
  current: { text: "current", state: "success" },
  changed: { text: "changed since", state: "warning" },
  deleted: { text: "demoted since", state: "danger" },
};

/** One scored row: the key opens the memory (a button, so the keyboard reaches it), the
 *  score draws Click UI's table bar against the top ranked hit, and the last cell asks the
 *  assistant about the result (its click, even an unavailable one, opens nothing). A hit of
 *  a search at another time also says what matched it, what happened to its key since and
 *  when the version shown was recorded, and a shared copy is labelled as one. */
function scoreRow(row: RecallRow, i: number, top: number, open: (row: RecallRow) => void, query: string): TableRowType {
  const hit = row.hit;
  const matched = hit?.matched_on ? MATCHED_ON[hit.matched_on] : undefined;
  const shared = hit?.agent === SHARED_AGENT && Boolean(hit.matched_on);
  const since = hit?.since ? (shared ? SHARED_SINCE : SINCE)[hit.since] : undefined;
  const terms = whyTerms(hit?.score_components);
  const entity = terms.find((t) => t.label === ENTITY);
  const width = hit && top > 0 ? Math.max(0, Math.min(100, (hit.rank_score / top) * 100)) : 0;
  return {
    id: row.id,
    onClick: (e) => {
      if (!e.defaultPrevented) open(row);
    },
    className: canInspect(row) ? "cursor-pointer" : undefined,
    items: [
      { className: CARD, label: <span className={`${NUMERIC} text-text-muted`}>{i + 1}</span> },
      {
        className: CARD_WIDE,
        label: (
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            <button
              type="button"
              disabled={!canInspect(row)}
              onClick={(e) => {
                e.stopPropagation();
                open(row);
              }}
              className="min-w-0 max-w-full line-clamp-1 break-all rounded text-left font-mono text-xs text-text"
            >
              {row.key}
            </button>
            {row.keyword && (
              <TipTarget tip="its text holds the query; the Memories list shows these first, newest first">
                <Badge text="keyword match" state="neutral" size="sm" />
              </TipTarget>
            )}
            {shared && (
              <TipTarget tip="the namespace's shared copy of this key, as it was at the time chosen">
                <Badge text="Shared copy" state="info" size="sm" />
              </TipTarget>
            )}
            {matched && (
              <TipTarget tip={matched.tip}>
                <Badge text={matched.text} state="neutral" size="sm" />
              </TipTarget>
            )}
            {since && <Badge text={since.text} state={since.state} size="sm" />}
          </div>
        ),
      },
      {
        className: CARD_WIDE,
        label: (
          <>
            <span
              className={`line-clamp-1 break-words text-sm ${hit?.withheld ? "text-text-muted" : ""}`}
              title={row.text}
            >
              {row.text}
            </span>
            {hit?.recorded_at && <span className="block text-xs text-text-muted">recorded {hit.recorded_at}</span>}
            {hit && <GuidanceLabel hit={hit} />}
          </>
        ),
      },
      {
        className: CARD,
        // A hit matched by its words has no measured similarity.
        label: <span className={NUMERIC}>{hit && hit.matched_on !== "words" ? hit.similarity.toFixed(3) : "—"}</span>,
      },
      {
        className: CARD,
        label: hit ? (
          <div className="min-w-0 w-full">
            <span className="tabular-nums">{hit.rank_score.toFixed(3)}</span>
            <span className="recall-bar" aria-hidden="true">
              <span style={{ width: `${Math.round(width * 10) / 10}%` }} />
            </span>
            {terms.some((t) => t !== entity) && (
              <span className="mt-0.5 flex flex-wrap gap-x-2 text-xs text-text-muted">
                {terms
                  .filter((t) => t !== entity)
                  .map((t) => (
                    <span key={t.label}>
                      {t.label} {termText(t)}
                    </span>
                  ))}
              </span>
            )}
          </div>
        ) : (
          "—"
        ),
      },
      { className: CARD, label: <span className={NUMERIC}>{entity ? signed(entity.value) : "—"}</span> },
      {
        className: CARD,
        label: (
          <span className="inline-flex min-w-0 flex-wrap items-center gap-1.5 text-xs text-text-muted">
            <span>{row.memoryType}</span>
            {hit?.source && <Badge text={hit.source} state="neutral" size="sm" />}
          </span>
        ),
      },
      {
        className: CARD,
        label: (
          <AskAboutThis
            what="result"
            short
            item={{
              chip: `result ${row.key}`,
              line: `result ${i + 1}, memory ${exact(row.key)}, for the query ${quoted(query)}`,
            }}
          />
        ),
      },
    ],
  };
}

/** What the search reads: this namespace, or this one and the ones the caller took up. */
type RecallScope = "this" | "taken_up";

/** What a search with the scope `taken_up` answered beside the home rows. */
interface TakenUp {
  hits: SearchHit[];
  skipped: string[];
  degraded: string[];
  /** The deployment's default scope read every namespace: the hits are home rows, and
   *  `skipped` names the ones past its fan-out limit. */
  everywhere: boolean;
}

/** Whether `rows` shows that the caller took up no memory namespace other than `namespace`.
 *  Only memory rows count: a taken-up collection says nothing of what a context pack reads.
 *  A list that states `in_sessions` for no memory row says nothing, so the server decides. */
function tookUpNoOther(rows: MyNamespaceEntry[], namespace: string): boolean {
  const memory = rows.filter((r) => !r.kind || r.kind === "memory");
  return (
    memory.some((r) => r.in_sessions != null) &&
    !memory.some((r) => r.namespace !== namespace && r.in_sessions === true)
  );
}

const TAKEN_UP_HEADERS = [
  { label: "Key", width: "24%" },
  { label: "Value" },
  { label: "Author", width: "24%" },
  { label: <span className={NUMERIC}>Similarity</span>, width: "96px" },
];

/** One taken-up hit. Its key is text: the memory drawer reads the page's namespace. */
function takenUpRow(hit: SearchHit, i: number): TableRowType {
  return {
    id: `${hit.memory_key}:${i}`,
    items: [
      {
        className: CARD_WIDE,
        label: <span className="line-clamp-1 break-all font-mono text-xs text-text">{hit.memory_key}</span>,
      },
      {
        className: CARD_WIDE,
        label: (
          <span className="line-clamp-1 break-words text-sm" title={hit.content_excerpt}>
            {hit.content_excerpt}
          </span>
        ),
      },
      {
        className: CARD,
        label: hit.author ? <NameBadge name={hit.author} /> : <span className="text-xs text-text-muted">unknown</span>,
      },
      { className: CARD, label: <span className={NUMERIC}>{hit.similarity.toFixed(3)}</span> },
    ],
  };
}

/** The hits of the namespaces the caller took up, under each namespace in the order of its
 *  first hit, then what the read left out. Each hit passed its own namespace's verdict, so
 *  the region shows whatever the home verdict is. `scoresShown` says the scores table is on
 *  the page: only then can the region point at it. */
function TakenUpHits({ answer, scoresShown }: { answer: TakenUp; scoresShown: boolean }) {
  const headingId = useId();
  const groups = new Map<string, SearchHit[]>();
  for (const hit of answer.hits) {
    const namespace = hit.namespace ?? "";
    groups.set(namespace, [...(groups.get(namespace) ?? []), hit]);
  }
  return (
    <section aria-labelledby={headingId} className="mt-6">
      <SectionHeading level={3} id={headingId} label="From namespaces you took up" />
      {[...groups].map(([namespace, hits]) => (
        <div key={namespace} className="mb-3">
          <h4 className="mb-1">
            <ScopeBadge kind="namespace" value={namespace} />
          </h4>
          <Table
            aria-label={`Hits from ${namespace}`}
            size="sm"
            headers={TAKEN_UP_HEADERS}
            rows={hits.map(takenUpRow)}
          />
        </div>
      ))}
      {answer.hits.length === 0 && (
        <p className="text-sm text-text-muted">
          {answer.everywhere && scoresShown
            ? "This deployment searches every namespace you read by default: their hits are in the table above."
            : "No match in the namespaces you took up."}
        </p>
      )}
      {answer.skipped.length > 0 && (
        <p className="mt-2 text-xs text-text-muted">
          Not searched: {answer.skipped.join(", ")}.{" "}
          {answer.everywhere
            ? "This deployment's search stops at its namespace limit; switch to one to search it."
            : "The search reads the first three namespaces you took up; switch to one to search it."}
        </p>
      )}
      <DegradedNotes notes={answer.degraded} className="mt-2" />
    </section>
  );
}

// Recall Lab — the "why did this rank here" surface: the rows the Memories list shows for a
// search, in its order, each with what put it there.
export function RecallLab() {
  return (
    <MemoryReadScope active="recall">
      {(reader, fields) => <RecallView reader={reader}>{fields}</RecallView>}
    </MemoryReadScope>
  );
}

function RecallView({ reader, children }: { reader: Identity; children?: ReactNode }) {
  const identity = useIdentity();
  // A run's "Recall history for this run" opens the lab with the run filter set. The
  // filter lives on the history tab, so the page has to land there (and move there when
  // the filter arrives while it is open); otherwise the reader sees the empty score box
  // and no sign of the run.
  const runFilter = useStore((s) => s.recallRunFilter);
  const [tab, setTab] = useState<"score" | "history">(runFilter ? "history" : "score");
  useEffect(() => {
    if (runFilter) setTab("history");
  }, [runFilter]);
  const [query, setQuery] = useState("");
  const [rows, setRows] = useState<RecallRow[] | null>(null);
  // The query the rows on screen answer (the box may hold a newer one still waiting).
  const [rowsQuery, setRowsQuery] = useState("");
  const [abstain, setAbstain] = useState(false);
  const [model, setModel] = useState("");
  const [loading, setLoading] = useState(false);
  // The failed read itself, so its request id shows beside the message.
  const [error, setError] = useState<unknown>(null);
  // Bumped by Retry: the same query is asked again.
  const [attempt, setAttempt] = useState(0);
  const inspect = useStore((s) => s.inspect);
  const open = useCallback(
    (row: RecallRow) => {
      if (!canInspect(row)) return;
      const { key, writer } = row;
      inspect(key, {
        agent: writer.agent,
        userId: writer.user_id,
        sessionId: writer.session_id,
        namespace: writer.namespace || identity.namespace,
        exact: true,
      });
    },
    [identity.namespace, inspect],
  );
  // The ranked search failed while keyword rows stood: those still show, with this said.
  const [rankedError, setRankedError] = useState<string | null>(null);
  // A result set the search abstained on stays collapsed until the user opts in.
  const [showWeak, setShowWeak] = useState(false);
  // What a report of missing knowledge would name of the search on screen: its request
  // id and verdict. None for a search at another time, for a ranked search that failed
  // and for an answer that carried no id.
  const [unfound, setUnfound] = useState<NewReportSearch | null>(null);
  // The time the search is asked at, from the address; none searches today's memory.
  const [time, setTime] = usePastTime();
  const { knownAsOf, asOf } = time;
  const atTime = knownAsOf !== null || asOf !== null;
  // What the answer on screen covers, when it is a search at another time.
  const [coverage, setCoverage] = useState<Coverage | null>(null);
  // The scope the search is sent with. Page state: it outlives a query and a namespace.
  const [scope, setScope] = useState<RecallScope>("this");
  // What the scoped search on screen answered beside the home rows.
  const [takenUp, setTakenUp] = useState<TakenUp | null>(null);
  // The server's refusal of the scope, shown until the picker next changes.
  const [refusal, setRefusal] = useState<ApiError | null>(null);
  // The caller's namespace list shows nothing taken up. A courtesy: when the list fails or
  // says nothing, the value stays offered and the server decides.
  const [noneTakenUp, setNoneTakenUp] = useState(false);
  useEffect(() => {
    let stale = false;
    setNoneTakenUp(false);
    sharedMine(identity.org)
      .then((mine) => {
        if (!stale) setNoneTakenUp(tookUpNoOther(mine, identity.namespace));
      })
      // A list that fails, or an answer that is no list, says nothing.
      .catch(() => {});
    return () => {
      stale = true;
    };
  }, [identity.org, identity.namespace]);
  // Why the second value cannot be chosen; a search at another time reads one namespace.
  const scopeOff = atTime
    ? "A search at another time reads this namespace alone"
    : noneTakenUp
      ? "You have taken up no other namespace"
      : null;
  if (scopeOff !== null && scope === "taken_up") setScope("this");
  const scopeWhyId = useId();
  const phone = useMedia(PHONE_QUERY);
  // Another namespace's rows are not this one's to open, and another time's rows are not
  // this time's: they go during render, before a click could open the old namespace's key
  // under the new one or a row of then reads as a row of today.
  const namespaceKey = `${identity.org}/${identity.namespace}@${knownAsOf ?? ""}/${asOf ?? ""}`;
  const [rowsFor, setRowsFor] = useState(namespaceKey);
  if (rowsFor !== namespaceKey) {
    setRowsFor(namespaceKey);
    setRows(null);
    setTakenUp(null);
    setCoverage(null);
    setAbstain(false);
    setUnfound(null);
    setRankedError(null);
    setShowWeak(false);
    setError(null);
  }

  useEffect(() => {
    // The text the Memories list would send; its tag: / agent: filters are not applied here.
    const q = parseSearchQuery(query).text;
    // The Memories list waits for two characters; so does this.
    if (q.length < 2) {
      setRows(null);
      setTakenUp(null);
      setUnfound(null);
      setError(null);
      setRankedError(null);
      // A query cleared mid-flight drops that answer below, so its "Scoring…" ends here.
      setLoading(false);
      return;
    }
    setShowWeak(false);
    // An answer that lands after the query, the scope or the namespace changed is dropped,
    // not shown under the new query; the abort stops the request itself.
    const ac = new AbortController();
    const t = setTimeout(async () => {
      setLoading(true);
      setError(null);
      setRankedError(null);
      try {
        if (knownAsOf !== null || asOf !== null) {
          // What the namespace held then, by meaning and by words. The keyword read lists
          // today's text and the writer lookup reads today's rows, so neither is made.
          const then = await searchMemory(identity, q, {
            ...searchReadIds(reader),
            top_k: 50,
            legs: ["memory"],
            known_as_of: knownAsOf ?? undefined,
            as_of: asOf ?? undefined,
            signal: ac.signal,
          });
          if (ac.signal.aborted) return;
          // An answer without `coverage` is today's hits from a server that did not read
          // the time fields: an error, never shown as the hits of then.
          if (!then.coverage) {
            setCoverage(null);
            setRows([]);
            setError(NOT_ANSWERED);
            return;
          }
          setRowsQuery(q);
          setRows(
            then.results.map((hit, i) => ({
              id: recallRowId(identity.namespace, hit, `ranked:${i}`),
              key: hit.memory_key,
              text: hit.withheld ? WITHHELD_WORDS : (hit.content_excerpt ?? ""),
              memoryType: hit.memory_type ?? "",
              keyword: false,
              writer: hit,
              hit,
            })),
          );
          setCoverage(then.coverage);
          setAbstain(false);
          setUnfound(null);
          setModel(then.embedding_model ?? "");
          return;
        }
        // The two reads the Memories list makes for a search, with the same arguments; the
        // second scope adds its field to the ranked one.
        const scoped = scope === "taken_up";
        let requestId = "";
        const search = searchMemory(identity, q, {
          ...searchReadIds(reader),
          top_k: 50,
          explain: true,
          legs: ["memory"],
          ...(scoped ? { namespace_scope: "taken_up" as const } : {}),
          signal: ac.signal,
          onRequestId: (id) => {
            requestId = id;
          },
        });
        search.catch(() => {}); // awaited below; a rejection before then is not unhandled
        const kw = await listMemories(reader, KEYWORD_PAGE, {
          contains: q,
          // `sensitivity` comes with every entry; naming it would 422 on an older replica
          fields: ["memory_key", "memory_type", "value", "agent", "user_id", "session_id", "version_text"],
          previewChars: 200,
          signal: ac.signal,
        }).catch(() => null);
        // A server that does not take the scope refuses it with 422: the picker returns to
        // this namespace, which sends the search again without the scope.
        const refused = scoped
          ? await search.then(
              () => null,
              (e: unknown) => (e instanceof ApiError && e.status === 422 ? e : null),
            )
          : null;
        if (ac.signal.aborted) return;
        if (refused) {
          setScope("this");
          setRefusal(refused);
          return;
        }
        // As on the Memories list, a failed ranked search keeps the keyword rows.
        const [r, failure] = await (kw?.entries.length
          ? search.then(
              (res) => [res, null] as const,
              (e: unknown) => [null, humanizeError(e, { bare: true, read: true })] as const,
            )
          : search.then((res) => [res, null] as const));
        if (ac.signal.aborted) return;
        const keyword = new Map(
          (kw?.entries ?? []).map((e, i) => [recallRowId(identity.namespace, e, `keyword:${i}`), e]),
        );
        // A legacy hit omits its writer, and another writer's row can share its key, so a hit
        // is never dropped here: the lookup below names it, and it merges into the row that
        // holds it. A key several rows share stays a preview no one can open unless one row holds its revision.
        const ranked = new Map<string, SearchHit>();
        (r?.results ?? []).forEach((h, i) => {
          ranked.set(recallRowId(identity.namespace, h, `ranked:${i}`), h);
        });
        const order = keywordThenRanked([...keyword.keys()], [...ranked.keys()]);
        const theirs = r?.taken_up_results ?? [];
        setTakenUp(
          scoped && r
            ? {
                hits: theirs,
                skipped: r.namespaces_skipped ?? [],
                degraded: r.degraded ?? [],
                // The taken-up read counts the namespaces it read; an answer of several
                // namespaces without that count is the deployment's default scope.
                everywhere:
                  theirs.length === 0 &&
                  (r.namespaces_searched ?? []).length > 1 &&
                  r.retrieval_work?.taken_up_namespaces === undefined,
              }
            : null,
        );
        setRowsQuery(q);
        setRows(
          order.flatMap((id): RecallRow | RecallRow[] => {
            const hit = ranked.get(id);
            const entry = keyword.get(id);
            const row = hit ?? entry;
            if (!row) return [];
            // A named hit joins the keyword row that holds it only at the same, known revision.
            if (hit && entry && !(entry.version_text && entry.version_text === hit.version_text)) {
              return [
                {
                  id,
                  key: entry.memory_key,
                  text: entry.sensitivity === "high" ? SENSITIVE_LABEL : previewValue(entry.value),
                  memoryType: entry.memory_type ?? "",
                  keyword: true,
                  writer: entry,
                  version: entry.version_text,
                },
                {
                  id: `${id}:ranked`,
                  key: hit.memory_key,
                  text: hit.content_excerpt ?? "",
                  memoryType: hit.memory_type ?? "",
                  keyword: false,
                  writer: hit,
                  hit,
                  preview: true,
                },
              ];
            }
            return {
              id,
              key: row.memory_key,
              // A high row comes without its value: say so rather than show an empty row.
              text:
                hit?.content_excerpt ?? (entry?.sensitivity === "high" ? SENSITIVE_LABEL : previewValue(entry?.value)),
              memoryType: hit?.memory_type ?? entry?.memory_type ?? "",
              keyword: entry !== undefined,
              writer: row,
              hit,
              version: entry?.version_text,
            };
          }),
        );
        // A lone legacy hit asks which writer holds it, a few lookups at a time, after the rows
        // are drawn; a hit that resolves to a row already shown is that row.
        const lookups = [...ranked].filter(([id]) => id.startsWith("ranked:"));
        let next = 0;
        const lookup = async () => {
          for (let item = lookups[next++]; item && !ac.signal.aborted; item = lookups[next++]) {
            const [id, h] = item;
            const writer = await resolveSearchWriter(reader, h, ac.signal).catch(() => undefined);
            if (!writer || ac.signal.aborted) continue;
            const named = rowIdOf(identity.namespace, { ...h, ...writer });
            setRows((cur) => {
              const mine = cur?.find((x) => x.id === id);
              if (!cur || !mine) return cur;
              // The keyword row that holds the hit's revision gains its score and evidence; a row
              // showing another revision stays as it is, and the hit keeps its own row and text.
              const held = cur.find((x) => x.id === named);
              if (held?.version && held.version === mine.hit?.version_text)
                return cur.filter((x) => x.id !== id).map((x) => (x.id === named ? { ...x, hit: mine.hit } : x));
              const rowId = held ? id : named;
              return cur.map((x) =>
                x.id === id ? { ...x, id: rowId, writer: { ...x.writer, ...writer }, preview: Boolean(held) } : x,
              );
            });
          }
        };
        void Promise.all(Array.from({ length: LOOKUPS_IN_FLIGHT }, lookup));
        // Keyword matches are real matches: the list hedges only when there are none.
        setAbstain(Boolean(r?.abstain) && keyword.size === 0);
        setUnfound(r && requestId ? searchReference(requestId, "memory.search", r) : null);
        setModel(r?.embedding_model ?? "");
        setRankedError(failure);
        setLoading(false);
      } catch (e) {
        if (ac.signal.aborted) return;
        setError(e);
        setRows([]);
        setUnfound(null);
      } finally {
        if (!ac.signal.aborted) setLoading(false);
      }
    }, 250);
    return () => {
      ac.abort();
      clearTimeout(t);
    };
  }, [query, identity, reader, attempt, knownAsOf, asOf, scope]);

  const showResults = !abstain || showWeak;
  // Where a report of the search on screen is filed: the namespace it read.
  const place = useMemo(
    () => ({ org: identity.org, namespace: identity.namespace }),
    [identity.org, identity.namespace],
  );
  const scoresTable = useMemo(() => {
    if (rows == null || rows.length === 0 || !showResults) return null;
    const topScore = Math.max(0, ...rows.map((row) => row.hit?.rank_score ?? 0));
    return (
      <Table
        aria-label="Recall scores"
        aria-busy={loading || undefined}
        size="sm"
        // Ask about this on every row; a role the assistant's route does not admit sees
        // it unavailable, with the role it needs.
        headers={ASK_HEADERS}
        rows={rows.map((row, i) => scoreRow(row, i, topScore, open, rowsQuery))}
      />
    );
  }, [rows, rowsQuery, open, loading, showResults]);
  const scopeSelect = (
    <Select
      value={scope}
      onSelect={(v) => {
        setScope(v === "taken_up" ? "taken_up" : "this");
        setRefusal(null);
      }}
      triggerProps={{ "aria-label": "Recall scope", "aria-describedby": scopeOff !== null ? scopeWhyId : undefined }}
      className="w-64 shrink-0"
    >
      <Select.Item value="this">This namespace</Select.Item>
      <Select.Item value="taken_up" disabled={scopeOff !== null}>
        This and the ones you took up
      </Select.Item>
    </Select>
  );
  const count =
    rows != null && rows.length > 0 && showResults && error == null
      ? `${rows.length} row${rows.length === 1 ? "" : "s"}${model ? ` · ${model}` : ""}`
      : undefined;

  return (
    <PageContainer>
      <div className="mb-4">
        <PageHeader title="Memories" tab="Recall">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </PageHeader>
        <MemoryTabs active="recall" />
        {children}
        <h2 className="flex items-center gap-2 text-text">
          <Icon name="flask" size="md" aria-hidden="true" /> Recall
        </h2>
        {tab === "score" && !atTime && (
          <p className="mt-1 text-sm text-text-muted max-w-2xl">
            Why did a memory land where it did on the Memories list? These are the rows it shows for a query with no
            filters set, in its order: memories whose text holds the query come first, newest first; then the ranked
            search, each hit with its similarity, final score and the terms that moved it (key match, entity, recency,
            …).
          </p>
        )}
        {tab === "score" && atTime && (
          <p className="mt-1 text-sm text-text-muted max-w-2xl">
            What this namespace held at the time chosen, searched by meaning and by words. Each hit is the version
            recorded then, with what happened to its key since. The ranking and the vectors are today's, and no keyword
            list is shown: it reads today's text.
          </p>
        )}
      </div>

      <Tabs value={tab} onValueChange={(v) => setTab(v === "history" ? "history" : "score")}>
        <Tabs.TriggersList className="mb-4" aria-label="Recall">
          <TabTrigger value="score" icon="flask">
            Score a query
          </TabTrigger>
          <TabTrigger value="history" icon="history">
            Recall history
          </TabTrigger>
        </Tabs.TriggersList>
        <Tabs.Content value="history">
          <RecallHistory />
        </Tabs.Content>
        <Tabs.Content value="score">
          <div className="mb-3">
            <PastTimeControl
              time={time}
              onChange={setTime}
              coverage={coverage}
              scope={children ? null : { org: identity.org, namespace: identity.namespace }}
            />
          </div>
          <ListToolbar label="Score a query" count={count}>
            <div className="min-w-0 flex-1">
              <SearchField
                aria-label="Recall query"
                autoFocus
                value={query}
                onChange={(value) => setQuery(value)}
                placeholder="Search your memories — see the scoring breakdown"
              />
            </div>
            {!phone && scopeSelect}
          </ListToolbar>
          {/* A phone's bar has room for the query and the count only: the picker sits under
              it. The reason its second value is off sits under the bar at any width. */}
          {(phone || scopeOff !== null) && (
            <div className="-mt-1 mb-3 flex flex-wrap items-center gap-2">
              {phone && scopeSelect}
              {scopeOff !== null && (
                <span id={scopeWhyId} className="text-xs text-text-muted">
                  {scopeOff}
                </span>
              )}
            </div>
          )}
          {refusal && (
            <Alert
              role="status"
              state="info"
              size="small"
              className="mb-3"
              text={`This server does not take that scope: ${errorLine(refusal, { read: true })}`}
            />
          )}
          {loading && <Loading layout="inline" label="Loading scores" className="px-1 mb-2" />}
          {error != null && !loading && (
            <ListState kind="error" things="scores" error={error} onRetry={() => setAttempt((n) => n + 1)} />
          )}
          {rankedError && !loading && (
            <div className="mb-2 text-xs text-text-muted px-1">
              Ranked search failed ({rankedError}); showing the keyword matches only.
            </div>
          )}

          {rows != null && !loading && error == null && rows.length === 0 && (
            <EmptyState
              icon="flask"
              title="No candidates"
              description={
                atTime
                  ? "Nothing this namespace held at the time asked matches that query."
                  : "Nothing in this namespace scored against that query."
              }
              actions={unfound && <ReportMissingButton place={place} search={unfound} />}
            />
          )}

          {rows != null && rows.length > 0 && (
            <>
              {abstain && (
                <div className="mb-3 rounded-lg border border-border bg-surface-2 px-3 py-2 text-xs text-text-muted">
                  No confident match — the search abstained on this query. These are the nearest memories, not real
                  matches.
                  {!showWeak && (
                    <>
                      {" "}
                      <Button type="empty" htmlType="button" onClick={() => setShowWeak(true)}>
                        Show {rows.length} anyway
                      </Button>
                    </>
                  )}{" "}
                  {unfound && <ReportMissingButton place={place} search={unfound} />}
                </div>
              )}
              {scoresTable}
              {/* The request's line stands under the rows: an abstained search holds both back. */}
              {unfound && scoresTable && (
                <p className="mt-2 flex flex-wrap items-baseline gap-x-2 text-xs text-text-muted">
                  <span>
                    {REQUEST} <span className="break-all font-mono">{unfound.request_id}</span>
                  </span>
                  <PageLink
                    view="runs"
                    query={{ request: unfound.request_id }}
                    namespace={identity.namespace}
                    mono={false}
                  >
                    {REQUEST_LINK}
                  </PageLink>
                </p>
              )}
            </>
          )}
          {scope === "taken_up" && takenUp && rows != null && !loading && error == null && (
            <TakenUpHits answer={takenUp} scoresShown={scoresTable !== null} />
          )}
        </Tabs.Content>
      </Tabs>
    </PageContainer>
  );
}
