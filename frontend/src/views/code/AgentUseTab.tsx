/**
 * AgentUseTab — a repository's Agent use tab: how coding agents used its code index, from one
 * report read. The report covers the whole repository, so the tab is keyed by the repository
 * and keeps the namespace it opened with: another branch page keeps its read, and the Branch
 * filter narrows it to one branch. The funnel and the figures sum the per-client totals, the
 * week table sums each week's rows, and every rate prints its two counts. The words for the
 * server's codes are lib/agentUseWords.ts; the notes keep the server's own text. Under the
 * report, the sessions the caller may see, with the same filters, open their timelines.
 */
import { useId, useMemo, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import { Table, type TableColumnConfigProps, type TableRowType } from "@clickhouse/click-ui/Table";
import type { CodeRepoSummary } from "../../api";
import {
  AGENT_USE_DEFAULT_DAYS,
  AGENT_USE_WINDOWS,
  codeAgentUse,
  type AgentUseNote,
  type AgentUseRow,
  type CodeAgentUse,
  type Outcomes,
  type Ratio,
  type ReasonCount,
} from "../../api/agentUse";
import { EmptyState } from "../../components/EmptyState";
import { IconButton } from "../../components/IconButton";
import { Skeleton } from "../../components/Skeleton";
import { Alert, ExternalLink, LoadingSkeleton, SectionHeading, Stat, TipTarget } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import {
  branchLabel,
  byChecked,
  byWeek,
  decisionBadge,
  isReportTooBig,
  ofText,
  share,
  sumRows,
  tokensText,
  type AgentUseSum,
} from "../../lib/agentUse";
import {
  CLIENT_BADGE_WORDS,
  DECISION_WORDS,
  EMPTY_WORDS,
  FOLLOW_WORDS,
  NEW_OP_WORDS,
  NOTE_PLACEMENT,
  REASON_WORDS,
  REPORT_CLIENT_ORDER,
  SETUP_REASONS,
  clientLabel,
  isClientId,
  type NotePlacement,
} from "../../lib/agentUseWords";
import { docsUrl } from "../../lib/docsLinks";
import { errorLine } from "../../lib/errorWords";
import { andList, fmtInt, sentenceCase, utcDay } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { branchOrder } from "../../lib/repositoryCard";
import { AgentSessions } from "./AgentSessions";
import { TooMuchActivity } from "./TooMuchActivity";

/** Click UI's Select cannot hold "": every branch and every client are this value. */
const ALL = "*";
const ABOUT_PAGE = "features/code-index/agent-use.md";
const CLIENTS_ANCHOR = "clients-with-a-code-hook";

/** An answer with the filters it was read for: the report on screen is drawn from these,
 *  so it stays whole while a read of other filters runs. */
interface Shown {
  branch: string;
  days: number;
  client: string;
  data: CodeAgentUse;
}

export function AgentUseTab({ repo, siblings }: { repo: CodeRepoSummary; siblings: readonly CodeRepoSummary[] }) {
  const [scopeNs] = useState(repo.namespace);
  const [days, setDays] = useState<number>(AGENT_USE_DEFAULT_DAYS);
  const [branch, setBranch] = useState("");
  const [client, setClient] = useState("");
  const [reads, setReads] = useState(0);
  const [shown, setShown] = useState<Shown | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const ids = useId();
  const branches = useMemo(() => siblings.filter((s) => s.readable !== false).sort(branchOrder), [siblings]);

  // Every change of a filter, Refresh and Retry read again, from no error: the skeleton, or the
  // last answer marked busy, shows meanwhile, so a failure that ends the read is drawn anew. An
  // answer for filters the tab has left is dropped (`live`).
  useAbortableEffect(
    (signal, live) => {
      setLoading(true);
      setError(null);
      return codeAgentUse({ org: repo.org, namespace: scopeNs, branch, since_days: days, client }, { signal }).then(
        (data) => {
          if (!live()) return;
          setShown({ branch, days, client, data });
          setLoading(false);
        },
        (e: unknown) => {
          if (!live()) return;
          setError(e);
          setLoading(false);
        },
      );
    },
    [repo.org, scopeNs, branch, days, client, reads],
  );

  // A replica a release behind answers a refresh with the same 404: an answer on screen stays.
  if (!shown && isOpAbsent(error))
    return <p className="text-sm text-text-muted">This server does not report agent use yet.</p>;

  const reread = () => setReads((n) => n + 1);
  const tooBig = isReportTooBig(error);
  // A link or button that unmounts once its filter changes (a client's name, Clear the client
  // filter, Show every branch, Last 28 days) moves the focus to that filter.
  const focusFilter = (name: "window" | "branch" | "client") => document.getElementById(`${ids}-${name}`)?.focus();
  const pickClient = (c: string) => {
    setClient(c);
    focusFilter("client");
  };
  const everyBranch = () => {
    setBranch("");
    focusFilter("branch");
  };
  const pickDays = (d: number) => {
    setDays(d);
    focusFilter("window");
  };
  const namedBranch = shown ? shown.branch : branch;
  return (
    <div className="space-y-5">
      {/* Each link ends a line of muted text, which the link colour is under 3:1 against: the
          underline tells it from the words before it. */}
      <div className="space-y-1">
        <div className="text-sm text-text-muted max-w-3xl">
          {`How coding agents used this repository's index${namedBranch ? ` on ${branchLabel(namedBranch, siblings)}` : ", on every indexed branch"}: the local reads and searches the code hook checked, how many the index answered, and what the agent did next. These numbers describe how agents use the index, not whether their tasks succeeded; a paired benchmark run measures that. `}
          <ExternalLink href={docsUrl("benchmarks/running.md", "code-index")} className="underline">
            How to run the benchmark
          </ExternalLink>
        </div>
        {shown && (
          <div className="text-xs text-text-muted">
            {windowLine(shown)}
            <ExternalLink href={docsUrl(ABOUT_PAGE)} size="sm" className="underline">
              About these numbers
            </ExternalLink>
          </div>
        )}
      </div>

      <div className="flex flex-wrap items-end gap-2">
        <Select
          id={`${ids}-window`}
          label="Window"
          value={String(days)}
          onSelect={(v) => setDays(AGENT_USE_WINDOWS.find((w) => String(w) === v) ?? AGENT_USE_DEFAULT_DAYS)}
          className="w-40"
        >
          {AGENT_USE_WINDOWS.map((w) => (
            <Select.Item key={w} value={String(w)}>
              {`Last ${w} days`}
            </Select.Item>
          ))}
        </Select>
        <Select
          id={`${ids}-branch`}
          label="Branch"
          value={branch || ALL}
          onSelect={(v) => setBranch(v === ALL ? "" : v)}
          className="w-48"
        >
          <Select.Item value={ALL}>All branches</Select.Item>
          {branches.map((b) => (
            <Select.Item key={b.namespace} value={b.namespace}>
              {b.branch}
            </Select.Item>
          ))}
        </Select>
        <Select
          id={`${ids}-client`}
          label="Client"
          value={client || ALL}
          onSelect={(v) => setClient(v === ALL ? "" : v)}
          className="w-56"
        >
          <Select.Item value={ALL}>All clients</Select.Item>
          {REPORT_CLIENT_ORDER.map((c) => (
            <Select.Item key={c} value={c}>
              {clientLabel(c)}
            </Select.Item>
          ))}
        </Select>
        <BusyButton type="secondary" htmlType="button" iconLeft="refresh" busy={loading} onClick={reread}>
          Refresh
        </BusyButton>
      </div>

      {shown && error !== null && (
        <p role="status" className="text-xs text-text-muted">
          {tooBig
            ? "Too much activity to report in time; showing the last read. Choose a shorter window, one branch or one client."
            : `Showing the last read; couldn't refresh agent use: ${errorLine(error, { read: true })}`}
        </p>
      )}

      {shown ? (
        <div aria-busy={loading || undefined}>
          <Report shown={shown} siblings={siblings} onClient={pickClient} onEveryBranch={everyBranch} />
        </div>
      ) : tooBig ? (
        <TooMuchActivity days={days} onDays={pickDays} onRetry={reread} />
      ) : error !== null ? (
        <ListState kind="error" things="agent use" error={error} onRetry={reread} />
      ) : (
        <LoadingSkeleton label="Loading agent use">
          <div className="space-y-3">
            <Skeleton className="h-16 w-full max-w-2xl" />
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
              {[0, 1, 2, 3, 4].map((i) => (
                <Skeleton key={i} className="h-16" />
              ))}
            </div>
            <Skeleton className="h-40 w-full" />
          </div>
        </LoadingSkeleton>
      )}

      <AgentSessions
        repo={repo}
        siblings={siblings}
        scopeNs={scopeNs}
        branch={branch}
        days={days}
        client={client}
        refresh={reads}
        onDays={pickDays}
      />
    </div>
  );
}

/** The line under the intro: the day the data starts when the server places it inside the
 *  window (`data_starts`), or that no hook reported when that is why the report is empty; the
 *  window; and who sees the sessions when lookups are recorded. */
function windowLine({ data, days }: Shown): string {
  const starts = data.notes.find((n) => n.code === "data_starts")?.detail.first_event;
  const recorded = !data.notes.some((n) => n.code === "trace_log_off");
  // Only an empty report's reason leaves these words to the line: a report of code tool calls
  // alone draws its no_hook_events note, which opens with them, and no other report says them.
  const parts = [
    data.empty_reason === "no_hook_events"
      ? "No code hook events in this window"
      : starts && `Data starts ${utcDay(starts)}`,
    `last ${days} days`,
    recorded &&
      "Code lookups and local read paths are recorded per session; this repository's maintainers see every session",
  ];
  return `${sentenceCase(parts.filter(Boolean).join(" · "))}. `;
}

// ---------------------------------------------------------------------------
// The report
// ---------------------------------------------------------------------------

function Report({
  shown,
  siblings,
  onClient,
  onEveryBranch,
}: {
  shown: Shown;
  siblings: readonly CodeRepoSummary[];
  onClient: (client: string) => void;
  onEveryBranch: () => void;
}) {
  const { data } = shown;
  const placement = (n: AgentUseNote) => NOTE_PLACEMENT[n.code] ?? "alert-info";
  // An empty report's empty state says what its own note would; the session list words
  // `no_own_sessions`, and the intro says where the data starts. A client filter hides the
  // By client table, so the badges its row would carry are alerts.
  const alerted = (p: NotePlacement) => p.startsWith("alert") || (p === "client-badge" && shown.client !== "");
  const alerts = data.notes.filter((n) => alerted(placement(n)) && n.code !== data.empty_reason);
  const noteAlerts = alerts.map((n) => <NoteAlert key={`${n.code}:${n.client}`} note={n} />);
  if (data.empty_reason) {
    const filtered = data.empty_reason === "no_hook_events" && (shown.client || shown.branch);
    return (
      <div className="space-y-3">
        {noteAlerts}
        {filtered ? (
          <p className="flex flex-wrap items-center gap-x-3 gap-y-1 py-3 text-sm text-text-muted">
            <span>
              {shown.client
                ? `Nothing from ${clientLabel(shown.client)}${shown.branch ? ` on ${branchLabel(shown.branch, siblings)}` : ""} in this window.`
                : `Nothing on ${branchLabel(shown.branch, siblings)} in this window.`}
            </span>
            {shown.client ? (
              <Link component="button" type="button" size="sm" onClick={() => onClient("")}>
                Clear the client filter
              </Link>
            ) : (
              <Link component="button" type="button" size="sm" onClick={onEveryBranch}>
                Show every branch
              </Link>
            )}
          </p>
        ) : (
          <EmptyReport reason={data.empty_reason} />
        )}
      </div>
    );
  }

  const sum = sumRows(data.totals);
  const savings = new Map(data.notes.filter((n) => placement(n) === "tokens").map((n) => [n.client, n.text]));
  const clientRows = byChecked(data.totals).map(
    (t): TableRowType => ({
      id: t.client,
      items: [
        { label: <ClientCell row={t} notes={data.notes} onPick={onClient} /> },
        ...figureCells(t, <ClientTokens row={t} note={savings.get(t.client)} />),
      ],
    }),
  );
  const weekRows = byWeek(data.rows).map(
    ({ week, sum: w }): TableRowType => ({
      id: week,
      items: [{ label: `Week of ${utcDay(week)}` }, ...figureCells(w, <SumTokens sum={w} />)],
    }),
  );
  const answers = sum.outcomes.followed + sum.outcomes.re_ran + sum.outcomes.worked_around + sum.outcomes.none;
  const reRanOrWorkedAround = sum.outcomes.re_ran + sum.outcomes.worked_around;
  const newOps = Object.entries(NEW_OP_WORDS).map(([op, words]) => ({ op, words, n: sum.new_ops[op] ?? 0 }));
  return (
    <div className="space-y-6">
      {noteAlerts.length > 0 && <div className="space-y-2">{noteAlerts}</div>}
      <Funnel sum={sum} />
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
        <Stat
          label="Ran locally by design"
          value={fmtInt(sum.ran_locally)}
          hint={ofText({ num: sum.ran_locally, den: sum.checked }, "checked")}
        />
        <Stat
          label="Index had no full answer"
          value={fmtInt(sum.no_full_answer)}
          hint={`of ${fmtInt(sum.eligible)} eligible`}
        />
        <Stat
          label="Re-ran or worked around"
          value={fmtInt(reRanOrWorkedAround)}
          hint={ofText(sum.re_ran_or_worked_around, "answers")}
        />
        <Stat
          label="Est. tokens saved (net)"
          value={
            <span className="inline-flex items-center gap-1">
              {tokensText(sum)}
              <IconButton icon="info-in-circle" size="sm" label="How tokens saved is estimated" tooltip={data.method} />
            </span>
          }
          hint={tokensHint(sum)}
        />
        <Stat label="Sessions" value={fmtInt(sum.sessions)} />
        {sum.observed > 0 && (
          <Stat
            label={sentenceCase(DECISION_WORDS.observed)}
            value={fmtInt(sum.observed)}
            hint="this client's refusals are not checked yet"
          />
        )}
      </div>

      {!shown.client && (
        <section>
          <SectionHeading level={2} label="By client" />
          <Table aria-label="By client" size="sm" headers={figureHeaders("Client")} rows={clientRows} />
        </section>
      )}
      <section>
        <SectionHeading level={2} label="By week" />
        <Table aria-label="By week" size="sm" headers={figureHeaders("Week")} rows={weekRows} />
      </section>

      <Reasons sum={sum} />

      {answers > 0 && (
        <section>
          <SectionHeading level={2} label="After an answer" />
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            {(["followed", "re_ran", "worked_around", "none"] as const).map((k) => (
              <Stat
                key={k}
                label={sentenceCase(FOLLOW_WORDS[k])}
                value={fmtInt(sum.outcomes[k])}
                hint={`of ${fmtInt(answers)} answers`}
              />
            ))}
          </div>
        </section>
      )}

      {sum.mcp.calls > 0 && (
        <section>
          <SectionHeading
            level={2}
            label="Code tool calls"
            hint="Calls the agent made to the code tools itself, not through the code hook"
          />
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-6">
            <Stat label="Calls" value={fmtInt(sum.mcp.calls)} />
            <Stat label="Sessions" value={fmtInt(sum.mcp.sessions)} />
            <Stat label="Index abstained" value={fmtInt(sum.mcp.abstained)} />
            <Stat label="Read a returned file" value={fmtInt(sum.mcp.followed)} />
            <Stat label={sentenceCase(FOLLOW_WORDS.fell_back)} value={fmtInt(sum.mcp.fell_back)} />
            <Stat
              label="Without a session"
              value={
                <TipTarget
                  tip="Calls from a client whose connection does not say which session it belongs to."
                  underline
                >
                  {fmtInt(sum.mcp.unattributed_calls)}
                </TipTarget>
              }
            />
          </div>
        </section>
      )}

      {newOps.some((o) => o.n > 0) && (
        <section>
          <SectionHeading level={2} label="Newer tools" />
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            {newOps.map(({ op, words, n }) => (
              <Stat key={op} label={words} value={<TipTarget tip={`Calls of ${op}`}>{fmtInt(n)}</TipTarget>} />
            ))}
          </div>
        </section>
      )}

      {sum.answered > 0 && (
        <section>
          <SectionHeading level={2} label="Answers agents re-ran or worked around" caption="the replies to improve" />
          {reRanOrWorkedAround === 0 ? (
            <p className="text-sm text-text-muted">No answer was re-run or worked around in this window.</p>
          ) : data.top_paths.length === 0 ? (
            // top_paths leaves out a restricted namespace's paths and an answer with no path.
            <p className="text-sm text-text-muted">
              Their files are not listed: a restricted namespace's paths stay hidden, and a search that named no path
              has none.
            </p>
          ) : (
            <Table
              aria-label="Answers agents re-ran or worked around"
              size="sm"
              headers={[
                { label: "File" },
                { label: "Branch" },
                { label: "Answers" },
                { label: "Re-ran" },
                { label: "Worked around" },
              ]}
              rows={data.top_paths.map((p) => {
                const name = branchLabel(p.namespace, siblings);
                return {
                  id: `${p.namespace}:${p.path}`,
                  items: [
                    { label: <span className="font-mono text-xs break-all">{p.path}</span> },
                    { label: <span className={name === p.namespace ? "font-mono text-xs" : ""}>{name}</span> },
                    { label: fmtInt(p.answers) },
                    { label: fmtInt(p.re_ran) },
                    { label: fmtInt(p.worked_around) },
                  ],
                };
              })}
            />
          )}
        </section>
      )}
    </div>
  );
}

/** The tokens saved figure's hint: what the figure is, and the clients it leaves out; none when
 *  no client is measured and none checked a call, as with code tool calls alone. */
function tokensHint(sum: AgentUseSum): string | undefined {
  const labels = andList(sum.unmeasured.map(clientLabel));
  if (sum.tokens_saved_net === null) return labels ? `not measured for ${labels}` : undefined;
  return labels ? `an estimate; it can be negative; excludes ${labels}` : "an estimate; it can be negative";
}

function NoteAlert({ note }: { note: AgentUseNote }) {
  const lead = note.client ? clientLabel(note.client) : "";
  return (
    <Alert
      state={NOTE_PLACEMENT[note.code] === "alert-warning" ? "warning" : "info"}
      text={
        <span className="break-words">
          {lead && !note.text.startsWith(lead) && <strong className="font-medium">{`${lead}. `}</strong>}
          {note.text}
          {note.code === "mcp_without_hook" && (
            <>
              {" "}
              <ExternalLink href={docsUrl(ABOUT_PAGE, CLIENTS_ANCHOR)} size="sm">
                Install the code hook
              </ExternalLink>
            </>
          )}
        </span>
      }
    />
  );
}

function EmptyReport({ reason }: { reason: string }) {
  if (reason === "no_hook_events")
    return (
      <EmptyState
        icon="code"
        title="No agent activity recorded yet"
        description="This tab fills once a coding agent works in a checkout of this repository with the Loom code hook installed, or calls the code tools over the plugin's connection."
      >
        <div className="mt-3 text-sm">
          <ExternalLink href={docsUrl(ABOUT_PAGE, CLIENTS_ANCHOR)}>Make your agent use the index</ExternalLink>
        </div>
      </EmptyState>
    );
  if (reason === "trace_log_off")
    return (
      <EmptyState
        icon="code"
        title="Code lookups are not recorded here"
        description="This deployment does not record code lookups, so there is nothing to report. An operator of this deployment can turn that on."
      />
    );
  if (reason === "no_readable_repositories")
    return (
      <EmptyState
        icon="code"
        title="Nothing to report"
        description="You cannot read this repository's index any more."
      />
    );
  return (
    <EmptyState
      icon="code"
      title="Nothing to report"
      description={EMPTY_WORDS[reason]?.[1] ?? "No agent activity in this window."}
    />
  );
}

// ---------------------------------------------------------------------------
// The funnel
// ---------------------------------------------------------------------------

/** One ordered series, so one hue, the accent; the figures are text, the bars decoration. */
function Funnel({ sum }: { sum: AgentUseSum }) {
  const eligible: Ratio = { num: sum.eligible, den: sum.checked };
  return (
    <dl className="max-w-2xl space-y-3">
      <FunnelStep label="Reads and searches checked" count={sum.checked} part={sum.checked > 0 ? 1 : 0}>
        {fmtInt(sum.checked)}
      </FunnelStep>
      <FunnelStep label="Eligible" count={sum.eligible} part={share(eligible)}>
        {`${fmtInt(sum.eligible)} · ${ofText(eligible, "checked")}`}
      </FunnelStep>
      <FunnelStep label="Answered from the index" count={sum.answered} part={share(sum.answered_of_checked)}>
        {`${fmtInt(sum.answered)} · ${ofText(sum.answered_of_eligible, "eligible")}; ${ofText(sum.answered_of_checked, "checked")}`}
      </FunnelStep>
    </dl>
  );
}

function FunnelStep({
  label,
  count,
  part,
  children,
}: {
  label: string;
  count: number;
  part: number;
  children: ReactNode;
}) {
  return (
    <div className="text-sm">
      <dt className="text-text-muted">{label}</dt>
      <dd>
        <span className="tabular">{children}</span>
        <span className="mt-1 block h-1 overflow-hidden rounded-full bg-surface-2" aria-hidden="true">
          {/* A count above 0 keeps a sliver, so it never reads as none. */}
          <span
            className="block h-full bg-accent"
            style={{ width: `${(part * 100).toFixed(1)}%`, minWidth: count > 0 ? 2 : 0 }}
          />
        </span>
      </dd>
    </div>
  );
}

// ---------------------------------------------------------------------------
// By client and by week: one set of columns, comparable fields, so a Table
// ---------------------------------------------------------------------------

/** What a row of either table counts: a client's totals or a week's sum. */
interface Figures {
  checked: number;
  eligible: number;
  answered: number;
  ran_locally: number;
  no_full_answer: number;
  outcomes: Outcomes;
  answered_of_eligible: Ratio;
  re_ran_or_worked_around: Ratio;
  tokens_saved_net: number | null;
}

const FIGURE_COLUMNS: readonly { label: string; tip: string }[] = [
  {
    label: "Reads and searches checked",
    tip: "Every local read or search the code hook judged in a checkout of this repository.",
  },
  { label: "Eligible", tip: "Calls the index could have answered: answered plus index had no full answer." },
  {
    label: "Answered from the index",
    tip: "The hook refused the local call and gave the index's answer in its place.",
  },
  {
    label: "Ran locally by design",
    tip: "Not eligible: the file differs from the indexed commit, the read is a range, the file is short, the search covers the whole tree, the command has several parts, and so on.",
  },
  {
    label: "Index had no full answer",
    tip: "Eligible, but the index timed out, found nothing or answered in part, so the call ran.",
  },
  {
    label: "Re-ran or worked around",
    tip: "Within 10 minutes of an answer, the agent repeated the refused call or read the same unchanged file another way.",
  },
  {
    label: "Est. tokens saved (net)",
    tip: "Per answer: the local result it replaced, minus the answer and the agent's follow-up reads of that file, floored at zero; an answer the agent re-ran or worked around counts minus its own size; searches count zero. The total can be negative.",
  },
];

function figureHeaders(first: string): TableColumnConfigProps[] {
  return [
    { label: first },
    ...FIGURE_COLUMNS.map((c) => ({
      label: (
        <TipTarget tip={c.tip} underline>
          {c.label}
        </TipTarget>
      ),
    })),
  ];
}

function figureCells(f: Figures, tokens: ReactNode): TableRowType["items"] {
  return [
    { label: fmtInt(f.checked) },
    { label: fmtInt(f.eligible) },
    { label: <OverRate value={f.answered} rate={ofText(f.answered_of_eligible, "eligible")} /> },
    { label: fmtInt(f.ran_locally) },
    { label: fmtInt(f.no_full_answer) },
    {
      label: (
        <OverRate
          value={f.outcomes.re_ran + f.outcomes.worked_around}
          rate={ofText(f.re_ran_or_worked_around, "answers")}
        />
      ),
    },
    { label: tokens },
  ];
}

function OverRate({ value, rate }: { value: number; rate: string }) {
  return (
    <span className="flex flex-col">
      <span>{fmtInt(value)}</span>
      <span className="text-xs text-text-muted">{rate}</span>
    </span>
  );
}

function ClientCell({
  row,
  notes,
  onPick,
}: {
  row: AgentUseRow;
  notes: readonly AgentUseNote[];
  onPick: (client: string) => void;
}) {
  const badges = notes.filter((n) => n.client === row.client && NOTE_PLACEMENT[n.code] === "client-badge");
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5">
      {isClientId(row.client) ? (
        <Link component="button" type="button" size="sm" onClick={() => onPick(row.client)}>
          {clientLabel(row.client)}
        </Link>
      ) : (
        clientLabel(row.client)
      )}
      {badges.map((n) => (
        <TipTarget key={n.code} tip={n.text}>
          <Badge text={CLIENT_BADGE_WORDS[n.code]} state="neutral" size="sm" />
        </TipTarget>
      ))}
      {row.observed > 0 && (
        <span className="text-xs text-text-muted">{`${fmtInt(row.observed)} ${DECISION_WORDS.observed}`}</span>
      )}
    </span>
  );
}

/** A client's tokens figure; "not measured" carries the server's note on why. */
function ClientTokens({ row, note }: { row: AgentUseRow; note: string | undefined }) {
  if (row.tokens_saved_net !== null) return <>{tokensText(row)}</>;
  const text = <span className="text-text-muted">{tokensText(row)}</span>;
  return note ? (
    <TipTarget tip={note} underline>
      {text}
    </TipTarget>
  ) : (
    text
  );
}

/** A sum's tokens figure, which covers only the clients whose savings are measured. */
function SumTokens({ sum }: { sum: AgentUseSum }) {
  if (sum.tokens_saved_net === null) return <span className="text-text-muted">{tokensText(sum)}</span>;
  return (
    <span className="flex flex-col">
      <span>{tokensText(sum)}</span>
      {sum.unmeasured.length > 0 && (
        <span className="text-xs text-text-muted">{`excludes ${andList(sum.unmeasured.map(clientLabel))}`}</span>
      )}
    </span>
  );
}

// ---------------------------------------------------------------------------
// Reasons
// ---------------------------------------------------------------------------

function Reasons({ sum }: { sum: AgentUseSum }) {
  const ranLocally = sum.ran_locally_reasons;
  const noFullAnswer = sum.no_full_answer_reasons;
  if (ranLocally.length === 0 && noFullAnswer.length === 0) return null;
  const setup = ranLocally.filter((r) => Object.hasOwn(SETUP_REASONS, r.reason));
  const byDesign = ranLocally.filter((r) => !Object.hasOwn(SETUP_REASONS, r.reason));
  return (
    <div className="grid gap-6 md:grid-cols-2">
      {ranLocally.length > 0 && (
        <section>
          <SectionHeading level={2} label="Why calls ran locally" />
          {setup.length > 0 && <ReasonGroup lead="Can be fixed:" decision="ran_locally" reasons={setup} fixable />}
          {byDesign.length > 0 && <ReasonGroup lead="By design:" decision="ran_locally" reasons={byDesign} />}
        </section>
      )}
      {noFullAnswer.length > 0 && (
        <section>
          <SectionHeading level={2} label="Why the index had no full answer" />
          <ReasonGroup decision="no_full_answer" reasons={noFullAnswer} />
        </section>
      )}
    </div>
  );
}

/** Words on the badge, the code in its tip (the decision is the heading's); a reason a person
 *  can fix is a warning, with the fix before the code. */
function ReasonGroup({
  lead,
  decision,
  reasons,
  fixable = false,
}: {
  lead?: string;
  decision: string;
  reasons: readonly ReasonCount[];
  fixable?: boolean;
}) {
  return (
    <div className="mb-2">
      {lead && <p className="mb-1 text-xs font-semibold">{lead}</p>}
      <ul className="flex flex-wrap gap-1.5">
        {reasons.map((r) => {
          const b = decisionBadge(decision, r.reason, false);
          const tip = fixable
            ? `${REASON_WORDS[r.reason][1]} Fix: ${SETUP_REASONS[r.reason]} Code: ${r.reason}.`
            : b.tip;
          return (
            <li key={r.reason}>
              <TipTarget tip={tip}>
                <Badge text={`${b.text} · ${fmtInt(r.count)}`} state={fixable ? "warning" : b.state} size="sm" />
              </TipTarget>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
