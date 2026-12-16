/**
 * AgentSessions — the Agent use tab's sessions: the coding-agent sessions on the repository
 * the caller may see (everyone's where it maintains the repository, its own elsewhere), read
 * with the tab's filters and again at its Refresh, latest first, a page at a time. A row opens
 * the session's timeline; two checked rows open the first compared with the second. A filter
 * change drops the rows and their selection; a Refresh keeps them on screen until its answer
 * lands, and keeps them when it fails. The server decides who sees which session; the list
 * draws what it answers.
 */
import { memo, useCallback, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import type { CodeRepoSummary } from "../../api";
import { codeAgentSessions, type AgentSessionRow, type CodeAgentSessions } from "../../api/agentUse";
import { NameBadge } from "../../components/AgentBadge";
import { RowSkeleton } from "../../components/Skeleton";
import { ListRow, ListTime, LoadingSkeleton, SectionHeading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { branchLabel, isReportTooBig } from "../../lib/agentUse";
import { clientLabel } from "../../lib/agentUseWords";
import { errorLine } from "../../lib/errorWords";
import { fmtInt, hoursSince, listTime } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { useStore } from "../../lib/state";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { useRowNav } from "../../lib/useRowNav";
import { useRowSelection } from "../../lib/useRowSelection";
import { TooMuchActivity } from "./TooMuchActivity";

/** The branches a row names before "+N". */
const BRANCHES_SHOWN = 3;
const SELECT_TWO = "Select two sessions to compare.";

/** The pages read for one set of filters, appended in order. */
interface Read extends CodeAgentSessions {
  /** The filters the rows are of. */
  filters: string;
  /** The read the rows answer: the filters and the Refresh. */
  key: string;
}

export function AgentSessions({
  repo,
  siblings,
  scopeNs,
  branch,
  days,
  client,
  refresh,
  onDays,
}: {
  repo: CodeRepoSummary;
  siblings: readonly CodeRepoSummary[];
  /** The namespace the tab sends: any branch of the repository lists all of it. */
  scopeNs: string;
  branch: string;
  days: number;
  client: string;
  /** The tab's Refresh and Retry presses, counted: each reads the list again, as it reads the report. */
  refresh: number;
  /** The tab's window: "Last 28 days" sets it when the list is too busy to read. */
  onDays: (days: number) => void;
}) {
  const navigate = useStore((s) => s.navigate);
  const [read, setRead] = useState<Read | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<unknown>(null);
  const filters = `${branch}\n${days}\n${client}`;
  // A Refresh is a read of its own: a Load more page of the read before it is dropped.
  const key = `${filters}\n${refresh}`;
  const keyRef = useRef(key);
  keyRef.current = key;
  const list = useRef<HTMLDivElement | null>(null);
  const rowNav = useRowNav();

  // A change of filter drops the rows read before, and with them the selection; a Refresh
  // keeps them, busy, until its answer lands.
  useAbortableEffect(
    (signal, live) => {
      setRead((r) => (r?.filters === filters ? r : null));
      setError(null);
      setMoreError(null);
      setLoadingMore(false);
      return codeAgentSessions(
        { org: repo.org, namespace: scopeNs, branch, since_days: days, client },
        { signal },
      ).then(
        (answer) => {
          if (live()) setRead({ ...answer, filters, key });
        },
        (e: unknown) => {
          if (live()) setError(e);
        },
      );
    },
    [repo.org, scopeNs, key, reads],
  );

  const rows = read?.sessions ?? [];
  const keys = rows.map((r) => r.session_id);
  const selection = useRowSelection(keys);
  // Whether the rows answer the read under way. While a Refresh reads, or after it failed, they
  // are of the read before: their cursor is that read's, so they offer no Load more.
  const current = read?.key === key;
  const more = current && !!read?.next_cursor;
  const markShown = useLastPageFocus({
    loading: loadingMore,
    more,
    rows: () =>
      [...(list.current?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [
        el.dataset.sessionId ?? "",
        el,
      ]),
    fallback: () => null,
  });

  // Load more extends the rows of the read under way only: a page that answers after a filter
  // change or a Refresh is dropped.
  const loadMore = async () => {
    if (!current || !read?.next_cursor) return;
    const at = read.key;
    markShown(keys);
    setLoadingMore(true);
    setMoreError(null);
    try {
      const page = await codeAgentSessions({
        org: repo.org,
        namespace: scopeNs,
        branch,
        since_days: days,
        client,
        cursor: read.next_cursor,
      });
      if (keyRef.current !== at) return;
      setRead((r) =>
        r && r.key === at ? { ...r, sessions: [...r.sessions, ...page.sessions], next_cursor: page.next_cursor } : r,
      );
    } catch (e) {
      if (keyRef.current === at) setMoreError(e);
    } finally {
      if (keyRef.current === at) setLoadingMore(false);
    }
  };

  const back = `Agent use of ${repo.repo}`;
  const open = useCallback(
    (row: AgentSessionRow) =>
      navigate("code", {
        query: { session: row.session_id, hours: String(hoursSince(row.first_ts)) },
        back,
        focusKey: `code-session:${row.session_id}`,
      }),
    [navigate, back],
  );
  const picked = rows.filter((r) => selection.selected.has(r.session_id));
  const compare = () => {
    const [first, second] = picked;
    navigate("code", {
      query: {
        session: first.session_id,
        compare: second.session_id,
        hours: String(Math.max(hoursSince(first.first_ts), hoursSince(second.first_ts))),
      },
      back,
      focusKey: `code-session:${first.session_id}`,
    });
  };

  const heading = <SectionHeading level={2} label="Sessions" />;
  // A replica a release behind answers a Refresh with the same 404: rows on screen stay.
  if (!read && isOpAbsent(error))
    return (
      <section>
        {heading}
        <p className="text-sm text-text-muted">This server does not list sessions yet.</p>
      </section>
    );
  const n = rows.length;
  const reread = () => setReads((r) => r + 1);
  const refreshing = read !== null && !current && error === null;
  return (
    <section aria-busy={refreshing || undefined}>
      {heading}
      {read && (
        <p className="mb-2 text-xs text-text-muted">
          {read.visible === "all"
            ? "As a maintainer, you see everyone's sessions."
            : "You see your own sessions. The counts above include everyone's; this repository's maintainers see every session."}
        </p>
      )}
      {/* No Try again here: the tab's Refresh, beside the filters, reads the list again. */}
      {read && error !== null && (
        <p role="status" className="mb-2 text-xs text-text-muted">
          {`Showing the last read; couldn't refresh the sessions: ${errorLine(error, { read: true })}`}
        </p>
      )}
      {read === null ? (
        isReportTooBig(error) ? (
          <TooMuchActivity days={days} onDays={onDays} onRetry={reread} />
        ) : error !== null ? (
          <ListState kind="error" things="sessions" error={error} onRetry={reread} />
        ) : (
          <LoadingSkeleton label="Loading sessions">
            <div className="space-y-2">
              {[0, 1, 2].map((i) => (
                <RowSkeleton key={i} />
              ))}
            </div>
          </LoadingSkeleton>
        )
      ) : n === 0 ? (
        <p className="py-2 text-sm text-text-muted">
          {read.empty_reason === "no_own_sessions"
            ? "None of your sessions in this window. A maintainer of this repository sees everyone's."
            : "No session in this window."}
        </p>
      ) : (
        <>
          <ListToolbar
            label="Sessions"
            search={false}
            count={`${fmtInt(n)} session${n === 1 ? "" : "s"}${more ? ", more below" : ""}`}
            selection={
              selection.selected.size > 0
                ? {
                    count: selection.selected.size,
                    onClear: selection.clear,
                    actions: [
                      {
                        label: "Compare",
                        icon: "resize-arrows-horizontal",
                        reason: picked.length === 2 ? null : SELECT_TWO,
                        onClick: compare,
                      },
                    ],
                  }
                : null
            }
          >
            {null}
          </ListToolbar>
          <div
            ref={(el) => {
              list.current = el;
              rowNav(el);
            }}
            className="space-y-2"
          >
            {rows.map((r) => (
              <SessionRow
                key={r.session_id}
                row={r}
                siblings={siblings}
                checked={selection.selected.has(r.session_id)}
                onToggle={selection.toggle}
                onOpen={open}
              />
            ))}
          </div>
          {/* Outside the rows' one tab stop: the button is a stop of its own. */}
          {more && (
            <div className="mt-3">
              <BusyButton type="secondary" htmlType="button" busy={loadingMore} onClick={() => void loadMore()}>
                Load more
              </BusyButton>
            </div>
          )}
          {moreError !== null && (
            <p role="status" className="mt-2 text-xs text-text-muted">
              {`Couldn't load more sessions: ${errorLine(moreError, { read: true })}`}
            </p>
          )}
        </>
      )}
    </section>
  );
}

/** Who ran a session, as its row and its checkbox name it. */
function whose(row: AgentSessionRow): string {
  return `the session of ${row.own ? "you" : row.actor}, ${clientLabel(row.client)}, last active ${listTime(row.last_ts)}`;
}

// Memoised, with stable callbacks: a page of rows of Click UI checkboxes and badges, drawn
// again on every selection change.
const SessionRow = memo(function SessionRow({
  row,
  siblings,
  checked,
  onToggle,
  onOpen,
}: {
  row: AgentSessionRow;
  siblings: readonly CodeRepoSummary[];
  checked: boolean;
  onToggle: (key: string, range?: boolean) => void;
  onOpen: (row: AgentSessionRow) => void;
}) {
  const branches = row.namespaces.map((ns) => branchLabel(ns, siblings));
  const hidden = branches.length - BRANCHES_SHOWN;
  return (
    <ListRow
      checked={checked}
      leading={
        <Checkbox
          checked={checked}
          aria-label={`Select ${whose(row)}`}
          onClick={(e) => {
            e.stopPropagation();
            onToggle(row.session_id, e.shiftKey);
          }}
          className="list-row-control"
        />
      }
    >
      <button
        type="button"
        data-row-open=""
        data-session-id={row.session_id}
        data-focus-key={`code-session:${row.session_id}`}
        onClick={() => onOpen(row)}
        className="list-row-open block w-full"
        aria-label={`Open ${whose(row)}`}
      >
        <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
          {/* The key leads: the session id, cut to 12. */}
          <code className="font-mono text-xs text-text">{row.session_id.slice(0, 12)}</code>
          <span className="text-sm">{clientLabel(row.client)}</span>
          <span className="basis-full text-xs text-text-muted sm:ml-auto sm:basis-auto">
            <ListTime time={row.last_ts} quiet />
          </span>
        </span>
        <span className="mt-1 block text-xs text-text-muted tabular">
          {`${fmtInt(row.checked)} checked · ${fmtInt(row.answered)} answered · ${fmtInt(row.re_ran + row.worked_around)} re-ran or worked around · ${fmtInt(row.mcp_calls)} code tool calls`}
        </span>
      </button>
      <span className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-text-muted">
        {row.own ? <Badge text="you" state="neutral" size="sm" /> : <NameBadge name={row.actor} quiet />}
        <span>{branches.slice(0, BRANCHES_SHOWN).join(", ")}</span>
        {hidden > 0 && <span>{`+${hidden}`}</span>}
      </span>
    </ListRow>
  );
});
