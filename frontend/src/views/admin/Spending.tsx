import { useEffect, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { ProgressBar } from "@clickhouse/click-ui/ProgressBar";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { Select } from "@clickhouse/click-ui/Select";
import { Table } from "@clickhouse/click-ui/Table";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { Title } from "@clickhouse/click-ui/Title";
import {
  lastDays,
  listCostRollup,
  getOrgBudgetStatus,
  getNamespace,
  reregisterNamespace,
  type CostRow,
  type CostGroupDim,
  type CostMeasure,
  type CostSummary,
  type BudgetStatus,
  type NamespaceInfo,
} from "../../api";
import { useStore, useIdentity } from "../../lib/state";
import { hasOrgAdminClaim } from "../../lib/role";
import { canUpdateNamespace, restrictedReason } from "../../lib/namespaceUpdate";
import { NO_NAMESPACE_PICKED, needsRole, serverDecides, useNamespaceRoleRead } from "../../lib/namespaceRole";
import { holdsDirectRow, roleGap, scopedUnseen, unreadLine } from "../../lib/callReason";
import { invalidateShared, sharedBudgetStatus } from "../../lib/sharedReads";
import { useGrantRows } from "../../lib/useGrantRows";
import { notApplied, notSupportedLine } from "../../lib/notApplied";
import { Skeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { ListToolbar, ListToolbarSearch } from "../../components/ui/ListToolbar";
import { TipTarget } from "../../components/ui/TipTarget";
import { PHONE_QUERY, useMedia } from "../../lib/useMedia";
import { ScopeBadge } from "../../components/ScopeBadge";
import { toast, toastError } from "../../components/Toast";
import { IconButton } from "../../components/IconButton";
import { displayAgent, SENTINEL_AGENTS } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { PageContainer } from "../../layout/PageContainer";
import { AgentSpend } from "./AgentSpend";
import { ClientsPanel } from "./Clients";
import { Alert, LoadingSkeleton, PageHeader, Stat, TabTrigger, Unavailable } from "../../components/ui";
import { COST_CAP_EFFECT } from "../../lib/costCap";
import { oneOf } from "../../lib/oneOf";
import { usePageTab } from "../../lib/usePageTab";

// Usage holds what the namespace spends and the clients that make the calls, one tab each.
// One name per tab, for its trigger and the document title.
const USAGE_TABS = { spend: "Spend", clients: "Clients" } as const;
type UsageTab = keyof typeof USAGE_TABS;
const USAGE_TAB_IDS = Object.keys(USAGE_TABS) as UsageTab[];

/** Usage: the Spend tab, and on Clients the AI clients that write to Loom (`?tab=clients`). */
export function Spending() {
  const identity = useIdentity();
  const [tab, pickTab] = usePageTab(USAGE_TAB_IDS, "spend");
  return (
    <PageContainer>
      <PageHeader
        title="Usage"
        tab={USAGE_TABS[tab]}
        description="Track model spend by agent and operation, how much of the daily cap is used, and which clients write to Loom."
      >
        <ScopeBadge kind="namespace" value={identity.namespace} />
      </PageHeader>
      <Tabs
        value={tab}
        onValueChange={(v) => {
          const picked = oneOf(USAGE_TAB_IDS, v);
          if (picked) pickTab(picked);
        }}
      >
        <Tabs.TriggersList className="mb-5" aria-label="Usage">
          <TabTrigger value="spend" icon="dollar">
            {USAGE_TABS.spend}
          </TabTrigger>
          <TabTrigger value="clients" icon="plug">
            {USAGE_TABS.clients}
          </TabTrigger>
        </Tabs.TriggersList>
        <Tabs.Content value="spend">
          <SpendTab />
        </Tabs.Content>
        <Tabs.Content value="clients">
          <ClientsPanel />
        </Tabs.Content>
      </Tabs>
    </PageContainer>
  );
}

/**
 * Usage's Spend tab — LLM operations / cost rollup view.
 *
 * Field shape mirrors loom.agent_cost_rollup MV directly: `cost_usd`,
 * `tokens` (in+out combined), `embed_tokens`, `ops`, `errors`,
 * `latency_*`. Backend rows are already aggregated by (day, agent,
 * operation, ...); we group again by day for the chart and otherwise
 * render the raw breakdown.
 */
// How the cost table is pivoted. "namespace" is the operator's org-wide view
// (namespace omitted → backend scopes by role); "user", "model", "bot", "source" and
// "group" route through the per-event scan. operation is the default per-namespace
// breakdown. By model, each row books that model's own cost, and an op of two models
// counts in both rows; by identity-provider group a call counts in each of its caller's
// groups. "turn", "run" and "session" roll up by a caller-declared id; a turn can span
// namespaces, so they are org-wide for every role and the server sums each over the
// namespaces the caller reads.
type Breakdown =
  | "operation"
  | "agent"
  | "user"
  | "model"
  | "bot"
  | "source"
  | "group"
  | "namespace"
  | "turn"
  | "run"
  | "session";
const BREAKDOWN_QUERY: Record<Breakdown, { groupBy: CostGroupDim[]; orgWide?: boolean }> = {
  operation: { groupBy: ["day", "agent", "operation"] },
  agent: { groupBy: ["day", "agent"] },
  user: { groupBy: ["day", "user_id"] },
  model: { groupBy: ["day", "model"] },
  bot: { groupBy: ["day", "bot"] },
  source: { groupBy: ["day", "source"] },
  group: { groupBy: ["day", "idp_group"] },
  namespace: { groupBy: ["day", "namespace"], orgWide: true },
  turn: { groupBy: ["prompt_id"], orgWide: true },
  run: { groupBy: ["run_id"], orgWide: true },
  session: { groupBy: ["session_id"], orgWide: true },
};
// The breakdown whose rows overlap: its totals are the server's, never a sum of its rows.
const GROUP_OVERLAP_LINE =
  "A call counts once for each of its caller's groups, so rows overlap; the total counts each call once.";

// The breakdowns by a declared id, each with the id column its rows carry.
const TURN_DIM = { turn: "prompt_id", run: "run_id", session: "session_id" } as const;
type TurnBreakdown = keyof typeof TURN_DIM;
// What the rows with no id (and an older server's) read as.
const UNDECLARED = "undeclared";
const ESTIMATED_TIP = "Estimated from the response bytes by content class, not the provider's token count.";

function isBreakdown(v: string): v is Breakdown {
  return Object.hasOwn(BREAKDOWN_QUERY, v);
}

function isTurn(b: Breakdown): b is TurnBreakdown {
  return Object.hasOwn(TURN_DIM, b);
}

function SpendTab() {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const [rows, setRows] = useState<CostRow[] | null>(null);
  // The server's count of the ops behind `rows`, each once: by model an op of two models
  // is in two rows.
  const [totalOps, setTotalOps] = useState(0);
  // The server's count of those ops that called a model with no price, each once.
  const [totalUnpriced, setTotalUnpriced] = useState(0);
  // The server's spend over the window, each op once: the group breakdown's rows overlap.
  const [serverCost, setServerCost] = useState<number | null>(null);
  const [budget, setBudget] = useState<BudgetStatus | null>(null);
  const [orgBudget, setOrgBudget] = useState<BudgetStatus | null>(null);
  const [pickedBreakdown, setPickedBreakdown] = useState<Breakdown>("operation");
  // The breakdown the rows on screen were read by: another one's rows are not drawn under
  // the toolbar, which stays (with its focused Select) while the new pivot reads.
  const [rowsBy, setRowsBy] = useState<Breakdown | null>(null);
  // The group_by values the last answer listed: a turn, run or session breakdown is offered
  // only when the server serves it.
  const [served, setServed] = useState<string[]>([]);
  // The turn table's id search, over the rows read.
  const [find, setFind] = useState("");
  // Default OFF: read ops (memory.list, audit.list, conflicts.list) dominate
  // the row count but have $0 cost and no tokens, drowning the few rows that
  // actually matter for spend. Toggle exposes them for performance debugging.
  const [showAllOps, setShowAllOps] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // Bumped by Retry after a failed read.
  const [reload, setReload] = useState(0);
  const phone = useMedia(PHONE_QUERY);

  // Org-wide breakdown is meaningful only for ORG_ADMIN+ (the operator); for
  // anyone below, resolve_org_scope narrows it to their own namespaces, so we
  // don't offer it.
  const isOrgAdmin = hasOrgAdminClaim(whoami);
  // A picked turn breakdown the server no longer lists falls back to the default.
  const picked: Breakdown =
    isTurn(pickedBreakdown) && !served.includes(TURN_DIM[pickedBreakdown]) ? "operation" : pickedBreakdown;
  // With no namespace picked the org-wide breakdown is the only one with a scope, so an org
  // admin reads that and anyone else reads nothing.
  const breakdown: Breakdown = identity.namespace ? picked : "namespace";
  const turnBy = isTurn(breakdown) ? breakdown : null;
  const readsUsage = !!identity.namespace || isOrgAdmin;
  const where = turnBy ? "the namespaces you read" : BREAKDOWN_QUERY[breakdown].orgWide ? "the org" : "this namespace";
  // The cap editor round-trips namespace.register, whose update path needs ADMIN on the
  // namespace or the owner of an auto-registered row, and on a restricted row a named,
  // directly granted admin; the row says which (owner, tags, classification).
  const [nsRow, setNsRow] = useState<NamespaceInfo | null>(null);
  // The row's read: still out, answered (a row, or null for a namespace with none), or failed.
  // Only a pending read says loading; a failed one says the access could not be checked.
  const [nsRowRead, setNsRowRead] = useState<"pending" | "answered" | "failed">("pending");
  useAbortableEffect(
    (signal, live) => {
      setNsRowRead("pending");
      if (!identity.namespace) return;
      getNamespace({ org: identity.org, namespace: identity.namespace }, { signal })
        .then((n) => {
          if (!live()) return;
          setNsRow(n);
          setNsRowRead("answered");
        })
        .catch(() => live() && setNsRowRead("failed"));
    },
    [identity.org, identity.namespace],
  );
  // Edit cap stays in view for whoever cannot change it, with what that needs (editCapReason).
  const capRead = useNamespaceRoleRead(identity.namespace);
  const canEditCap = canUpdateNamespace(whoami, capRead.rows, identity, nsRow);
  const bothRead = capRead.rows !== null && nsRowRead === "answered";
  const capUnread = roleGap(capRead, whoami, identity.namespace);
  // A restricted row's gate wants the direct grant even under an admin claim, whose role read
  // skips list_mine: the store's grants, else this page's own read, as the settings dialog's.
  const restricted = nsRow?.classification === "restricted";
  const grantRows = useGrantRows(identity.org, restricted && whoami?.authenticated !== false);
  const editCapReason = (): string | null => {
    const ns = identity.namespace;
    // Nothing is named while the role or the namespace's row is unread.
    if (nsRowRead !== "answered") {
      if (capUnread) return capUnread;
      return nsRowRead === "pending" ? `Reading the settings of ${ns}.` : unreadLine(false, ns);
    }
    if (restricted)
      return restrictedReason(grantRows, whoami, identity, { name: ns, adminWord: "admin", what: "its cap" });
    // canUpdateNamespace counts an unread grant list as admin, so an unread role wins over its
    // yes unless both reads answered (it then admits an auto-registered row's owner too).
    if (capUnread && !(canEditCap && bothRead)) return capUnread;
    if (canEditCap) return null;
    if (scopedUnseen(whoami, holdsDirectRow(capRead.rows, ns))) return serverDecides(ns);
    return needsRole("admin", ns, whoami, capRead.role);
  };
  const capReason = editCapReason();

  // Rows re-fetch when the pivot changes; the budget bars don't. Another namespace starts
  // from the skeleton, during render, so its usage never paints under the new badge.
  const rowsKey = `${identity.org}/${identity.namespace}`;
  const [rowsFor, setRowsFor] = useState(rowsKey);
  if (rowsFor !== rowsKey) {
    setRowsFor(rowsKey);
    setRows(null);
    setError(null);
    // The budget and its editor are the namespace's too; the org's budget is not.
    setBudget(null);
    setNsRow(null);
    setNsRowRead("pending");
  }
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      // With no namespace only the org-wide breakdown reads; the server scopes it to the
      // namespaces the caller reads (`resolve_org_scope`).
      if (!readsUsage) return;
      listCostRollup(
        { org: identity.org, namespace: identity.namespace },
        { days: 7, ...BREAKDOWN_QUERY[breakdown], signal },
      )
        .then((r) => {
          if (live()) {
            setRows(r.rows || []);
            setTotalOps(r.total_ops);
            setTotalUnpriced(r.total_unpriced_ops ?? 0);
            setServed(r.group_by_values ?? []);
            setServerCost(r.total_cost_usd ?? null);
            setRowsBy(breakdown);
          }
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity.org, identity.namespace, breakdown, readsUsage, reload],
  );

  // Bumped after a cap save: the bars re-read the server's answer instead of guessing it.
  const [budgetReload, setBudgetReload] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      setBudget(null);
      setOrgBudget(null);
      // The sidebar's poll and this page share one read. With no namespace picked there is no
      // namespace's cap to show or edit; the org's spend still shows.
      if (identity.namespace)
        sharedBudgetStatus({ org: identity.org, namespace: identity.namespace })
          .then((b) => {
            if (live()) setBudget(b);
          })
          .catch(() => {
            if (live()) setBudget(null);
          });
      getOrgBudgetStatus({ org: identity.org }, { signal })
        .then((b) => {
          if (live()) setOrgBudget(b);
        })
        .catch(() => {
          if (live()) setOrgBudget(null);
        });
    },
    [identity.org, identity.namespace, budgetReload],
  );

  // Dimension columns shown between Day and the metrics, per pivot.
  const agentColumn = { header: "Agent", cell: agentCell };
  const dimColumns: { header: string; cell: (r: CostRow) => ReactNode }[] =
    breakdown === "operation"
      ? [agentColumn, { header: "Op", cell: (r) => <span className="font-mono text-xs">{r.operation}</span> }]
      : breakdown === "agent"
        ? [agentColumn]
        : breakdown === "user"
          ? [
              {
                header: "User",
                cell: (r) =>
                  r.user_id && r.user_id !== "-" ? (
                    <span className="font-mono text-xs">{r.user_id}</span>
                  ) : (
                    <span className="text-text-muted">— unattributed</span>
                  ),
              },
            ]
          : breakdown === "model"
            ? [
                {
                  header: "Model",
                  cell: (r) =>
                    r.model ? (
                      <span className="font-mono text-xs">{r.model}</span>
                    ) : (
                      <span className="text-text-muted">— no model call</span>
                    ),
                },
              ]
            : breakdown === "bot"
              ? [{ header: "Bot", cell: (r) => labelCell(r.bot, "— no bot") }]
              : breakdown === "source"
                ? [{ header: "Source", cell: sourceCell }]
                : breakdown === "group"
                  ? [{ header: "Identity-provider group", cell: (r) => labelCell(r.idp_group, "— in no group") }]
                  : [
                      {
                        header: "Namespace",
                        cell: (r) => <span className="font-mono text-xs">{r.namespace || "—"}</span>,
                      },
                    ];
  // A call counts in each of its caller's groups: no sum of these rows is a total.
  const overlapping = rowsBy === "group";

  // A turn with only free calls is still a turn: its rows skip the zero-cost filter, and the
  // id search narrows them instead.
  const visibleRows = turnBy
    ? matching(rows || [], turnBy, find)
    : (rows || []).filter((r) => showAllOps || r.cost_usd > 0 || r.tokens > 0 || r.embed_tokens > 0);
  const hiddenCount = (rows || []).length - visibleRows.length;

  // Aggregate by day from full row set so totals are accurate even when
  // hidden — visible filter affects the table, not the headline stats.
  const byDay = new Map<string, number>();
  let totalCost = 0;
  let totalTokens = 0;
  let totalEmbedTokens = 0;
  for (const r of rows || []) {
    const day = r.day || "—";
    byDay.set(day, (byDay.get(day) || 0) + (r.cost_usd || 0));
    totalCost += r.cost_usd || 0;
    totalTokens += r.tokens || 0;
    totalEmbedTokens += r.embed_tokens || 0;
  }
  if (overlapping) totalCost = serverCost ?? 0;
  const days = Array.from(byDay.entries()).sort();
  const maxCost = Math.max(0.0001, ...days.map(([, c]) => c));
  // Ops that called a model with no price leave their cost out of every total here. The Model
  // breakdown names those models, and this namespace's other breakdowns offer it. The org-wide
  // one does not: its ops can lie in another namespace, whose models this one's breakdown omits.
  const unpricedShown = rows !== null && rows.length > 0 && totalUnpriced > 0;
  const unpricedModels =
    rowsBy === "model"
      ? [...new Set((rows || []).flatMap((r) => (r.model && (r.unpriced_ops ?? 0) > 0 ? [r.model] : [])))]
      : [];

  const allOps = (
    <Checkbox
      label={
        hiddenCount > 0 && !showAllOps
          ? `Show all operations (${hiddenCount} zero-cost rows hidden)`
          : "Show all operations"
      }
      checked={showAllOps}
      onCheckedChange={(c) => setShowAllOps(c === true)}
    />
  );

  // The share of the daily cap spent, in percent; past 100 once over the cap.
  const pct = budget?.pct_of_cap == null ? null : Math.round(budget.pct_of_cap * 100);

  return (
    <>
      {/* Spend that every unpriced call left at $0 still shows, as a lower bound. */}
      {orgBudget && orgBudget.spent_24h_usd !== null && (orgBudget.spent_24h_usd > 0 || orgBudget.partial) && (
        <div className="mb-4 rounded-xl border border-border bg-surface p-4 flex items-baseline justify-between gap-3">
          <div>
            <div className="text-xs text-text-muted mb-1">Org-wide 24h spend</div>
            <div className="text-xl font-semibold tabular">${orgBudget.spent_24h_usd.toFixed(4)}</div>
          </div>
          <div className="text-right text-xs text-text-muted">
            across {orgBudget.namespaces_with_spend ?? 0} namespace
            {(orgBudget.namespaces_with_spend ?? 0) === 1 ? "" : "s"} in{" "}
            <span className="font-mono">{identity.org}</span>
            {orgBudget.partial && <div>{lowerBound(orgBudget)}</div>}
          </div>
        </div>
      )}

      {budget && budget.cap_source !== "uncapped" && (
        <div className="mb-5 rounded-xl border border-border bg-surface p-4">
          {budget.over_cap && (
            <Alert
              className="mb-3"
              state="warning"
              size="small"
              showIcon
              text="Daily cost cap reached for this namespace"
            />
          )}
          <div className="flex items-baseline justify-between gap-3 mb-2">
            <div className="text-sm font-medium">Daily cost cap</div>
            <div className="text-xs tabular text-text-muted">
              {budget.spent_24h_usd === null ? "Spend withheld" : `$${budget.spent_24h_usd.toFixed(4)}`} / $
              {budget.cap_usd.toFixed(2)} ({budget.cap_source})
            </div>
          </div>
          {/* Click UI's ProgressBar sets no role or value, so the meter's ARIA is passed in.
              Past the cap the bar stays full and the value text says by how much. */}
          {budget.partial && <p className="mt-0 mb-2 text-xs text-text-muted">{lowerBound(budget)}</p>}
          {pct !== null && budget.spent_24h_usd !== null && (
            <ProgressBar
              type="small"
              progress={Math.min(100, pct)}
              role="progressbar"
              aria-label="Daily cost cap used"
              aria-valuenow={Math.min(100, pct)}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuetext={`${pct}% — $${budget.spent_24h_usd.toFixed(4)} of the $${budget.cap_usd.toFixed(2)} cap`}
            />
          )}
          <div className="mt-2 flex items-baseline justify-between gap-3">
            <div className="text-xs text-text-muted leading-relaxed">
              Upstream model and embedding cost on this namespace over the current hour and the 24 before it.{" "}
              {COST_CAP_EFFECT}
            </div>
            <BudgetCapEditor
              org={identity.org}
              namespace={identity.namespace}
              currentCap={budget.cap_source === "namespace" ? budget.cap_usd : 0}
              unavailable={capReason}
              onSaved={() => setBudgetReload((n) => n + 1)}
            />
          </div>
        </div>
      )}

      {/* With no namespace picked an org admin reads the org's usage, badged as the org's. */}
      {!identity.namespace &&
        (readsUsage ? (
          <div className="mb-3">
            <ScopeBadge kind="org" value={identity.org} />
          </div>
        ) : (
          <p className="m-0 text-sm text-text-muted">{NO_NAMESPACE_PICKED}</p>
        ))}
      {/* A turn, run or session sums over every namespace the caller reads, not the picked one. */}
      {!!identity.namespace && turnBy && (
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <ScopeBadge kind="org" value={identity.org} />
          <span className="text-xs text-text-muted">namespaces you read</span>
        </div>
      )}
      {!!error && <ListState kind="error" things="usage" error={error} onRetry={() => setReload((n) => n + 1)} />}
      {!error && rows === null && readsUsage && (
        <LoadingSkeleton label="Loading usage">
          <Skeleton className="h-40 w-full" />
        </LoadingSkeleton>
      )}
      {rows !== null && rows.length === 0 && (
        <ListState
          kind="empty"
          icon="dollar"
          title="No operations recorded"
          description={`No API calls against ${where} in the last 7 days. Activity (reads + LLM-touching writes) shows up here once your agent runs.`}
        />
      )}
      {unpricedShown && (
        <div className="mb-5">
          <Alert
            state="warning"
            showIcon
            text={
              <>
                <strong>
                  {totalUnpriced.toLocaleString()} {totalUnpriced === 1 ? "operation" : "operations"} called a model
                  with no price.
                </strong>{" "}
                Their cost is missing from these totals.{" "}
                {unpricedModels.length > 0 && (
                  <>
                    Models with no price: <span className="font-mono">{unpricedModels.join(", ")}</span>.{" "}
                  </>
                )}
                An assistant route alias (an inference profile, for example) is priced as the model set in{" "}
                <code>assistant_price_model</code>. Any other model is priced by a Loom release that adds it.
              </>
            }
          />
          {rowsBy !== null && rowsBy !== "model" && !BREAKDOWN_QUERY[rowsBy].orgWide && (
            <Button type="secondary" htmlType="button" className="mt-2" onClick={() => setPickedBreakdown("model")}>
              Show by model
            </Button>
          )}
        </div>
      )}
      {!unpricedShown &&
        rows !== null &&
        rows.length > 0 &&
        totalCost === 0 &&
        totalTokens === 0 &&
        totalEmbedTokens === 0 && (
          <Alert
            className="mb-5"
            state="neutral"
            showIcon
            text={
              <>
                <strong>$0 in this window.</strong> The {totalOps.toLocaleString()} operations counted are all read-only
                API calls (memory listing, audit reads, etc.) that don't hit a paid provider. Cost shows up here once
                Loom makes a model or embedding call for {where} (indexing memories, extracting entities, answering
                questions, summarising code).
              </>
            }
          />
        )}

      {!unpricedShown && rows !== null && rows.length > 0 && totalEmbedTokens > 0 && totalCost === 0 && (
        <Alert
          className="mb-5"
          state="warning"
          showIcon
          text={
            <>
              <strong>{fmt(totalEmbedTokens)} embed tokens but $0 cost.</strong> Embedding calls here were recorded at
              $0: the model has no price in Loom's table, or each operation's embedding cost was below the $0.000001 a
              row records.
            </>
          }
        />
      )}

      {rows !== null && rows.length > 0 && (
        <>
          <div className="grid grid-cols-4 gap-3 mb-6">
            <Stat label="Operations (7d)" value={fmt(totalOps)} />
            <Stat
              label="Total cost"
              value={`$${totalCost.toFixed(4)}`}
              hint="upstream model and embedding calls, on priced models"
            />
            {/* Overlapping rows sum to no token total; the server's totals carry none. */}
            {!overlapping && <Stat label="LLM tokens" value={fmt(totalTokens)} hint="extraction / classify / rerank" />}
            {!overlapping && (
              <Stat label="Embed tokens" value={fmt(totalEmbedTokens)} hint="memory + knowledge writes" />
            )}
          </div>
          {overlapping && <p className="-mt-3 mb-6 text-xs text-text-muted">{GROUP_OVERLAP_LINE}</p>}

          {/* Cost-by-day chart only renders when any row has a `day` value.
              When everything's null (e.g. all rows are aggregated-without-day
              groups), skip the empty chart entirely. Overlapping rows sum to no day's cost. */}
          {!overlapping && days.some(([d]) => d !== "—") && (
            <div className="rounded-2xl border border-border bg-surface p-5 mb-6">
              <Title type="h2" size="sm" className="mb-4">
                Cost by day
              </Title>
              <div className="flex items-end gap-2 h-[140px]">
                {days.map(([day, cost]) => (
                  <div key={day} className="flex-1 flex flex-col items-center gap-1.5">
                    <div className="text-xs tabular text-text-muted">${cost.toFixed(4)}</div>
                    <div
                      className="w-full bg-accent rounded-t"
                      style={{ height: `${(cost / maxCost) * 100}%`, minHeight: "2px" }}
                    />
                    <div className="text-xs tabular text-text-muted">{day === "—" ? "—" : day.slice(5)}</div>
                  </div>
                ))}
              </div>
            </div>
          )}

          <ListToolbar
            label="Usage breakdown"
            // A phone's search sits under the bar, so there the bar holds no search.
            search={!!turnBy && !phone}
            count={
              rowsBy === breakdown
                ? `${visibleRows.length.toLocaleString()} ${visibleRows.length === 1 ? "row" : "rows"}`
                : undefined
            }
          >
            <Select
              value={breakdown}
              onSelect={(value) => {
                if (!isBreakdown(value)) return;
                setPickedBreakdown(value);
                setFind("");
              }}
              triggerProps={{ "aria-label": "Break down by" }}
              className={phone ? "min-w-0 flex-1" : "w-80 shrink-0"}
            >
              {/* With no namespace picked only the org-wide breakdown has a scope to read. */}
              {!!identity.namespace && <Select.Item value="operation">By operation</Select.Item>}
              {!!identity.namespace && <Select.Item value="agent">By agent</Select.Item>}
              {!!identity.namespace && <Select.Item value="user">By user</Select.Item>}
              {!!identity.namespace && <Select.Item value="model">By model</Select.Item>}
              {!!identity.namespace && <Select.Item value="bot">By bot</Select.Item>}
              {!!identity.namespace && <Select.Item value="source">By source</Select.Item>}
              {!!identity.namespace && <Select.Item value="group">By identity-provider group</Select.Item>}
              {isOrgAdmin && <Select.Item value="namespace">By namespace (org-wide)</Select.Item>}
              {!!identity.namespace &&
                (Object.keys(TURN_DIM) as TurnBreakdown[]).map(
                  (by) =>
                    served.includes(TURN_DIM[by]) && (
                      <Select.Item key={by} value={by}>
                        {`By ${by} (all namespaces you read)`}
                      </Select.Item>
                    ),
                )}
            </Select>
            {!phone && (turnBy ? <TurnSearch by={turnBy} value={find} onChange={setFind} /> : allOps)}
          </ListToolbar>
          {/* A phone's toolbar has room for the breakdown only; the switch or search sits under it. */}
          {phone && (
            <div className="-mt-1 mb-3">
              {turnBy ? <TurnSearch by={turnBy} value={find} onChange={setFind} /> : allOps}
            </div>
          )}
          {rowsBy !== breakdown && !error && (
            <LoadingSkeleton label="Loading usage">
              <Skeleton className="h-40 w-full" />
            </LoadingSkeleton>
          )}
          {rowsBy === breakdown && visibleRows.length === 0 && turnBy && (
            <ListState kind="filtered" things={`${turnBy}s`} filter={find} onClear={() => setFind("")} />
          )}
          {rowsBy === breakdown && visibleRows.length === 0 && !turnBy && (
            <ListState
              kind="filtered"
              // The filter in force is the hidden no-cost operations: Clear filters shows them.
              things="operations"
              among="this window"
              onClear={() => setShowAllOps(true)}
            />
          )}
          {rowsBy === breakdown && visibleRows.length > 0 && turnBy && (
            <TurnTable rows={visibleRows} by={turnBy} phone={phone} />
          )}
          {rowsBy === breakdown && visibleRows.length > 0 && !turnBy && (
            <Table
              aria-label={`Usage by day and ${breakdown}`}
              size="sm"
              headers={[
                { label: "Day", width: "110px" },
                ...dimColumns.map((c) => ({ label: c.header })),
                { label: "Ops", width: "70px" },
                { label: "Err", width: "60px" },
                { label: "Tokens" },
                { label: "p95 ms", width: "80px" },
                { label: "$", width: "90px" },
              ]}
              rows={visibleRows.map((r, i) => ({
                id: i,
                items: [
                  { label: <span className="font-mono text-xs tabular text-text-muted">{r.day || "—"}</span> },
                  ...dimColumns.map((c) => ({ label: c.cell(r) })),
                  { label: <span className="tabular">{fmt(r.ops)}</span> },
                  {
                    label: (
                      <span className={`tabular ${r.errors > 0 ? "text-danger" : "text-text-muted"}`}>
                        {r.errors || ""}
                      </span>
                    ),
                  },
                  {
                    label: (
                      <span className="tabular text-xs">
                        {fmt(r.tokens)}
                        {r.embed_tokens > 0 && <span className="text-text-muted"> + {fmt(r.embed_tokens)} embed</span>}
                      </span>
                    ),
                  },
                  { label: <span className="tabular text-xs text-text-muted">{Math.round(r.latency_p95_ms)}</span> },
                  {
                    label: (
                      <span className="inline-flex items-center gap-1.5">
                        {r.cost_usd > 0 ? (
                          <span className="tabular font-mono">${r.cost_usd.toFixed(4)}</span>
                        ) : (
                          <span className="text-text-muted">—</span>
                        )}
                        {breakdown === "model" && (r.unpriced_ops ?? 0) > 0 && (
                          <Badge text="no price" state="warning" size="sm" />
                        )}
                      </span>
                    ),
                  },
                ],
              }))}
            />
          )}
        </>
      )}
      {/* Keyed apart from AgentSpend, its sibling, so a namespace switch drops the last answer. */}
      {readsUsage && <MeasuresSection key={`measures:${rowsKey}`} org={identity.org} namespace={identity.namespace} />}
      {/* Keyed so one namespace's spend never paints under another's badge. */}
      {identity.namespace && <AgentSpend key={rowsKey} />}
    </>
  );
}

/** A turn row's id for its breakdown; '' is the undeclared group. */
function turnId(r: CostRow, by: TurnBreakdown): string {
  return r[TURN_DIM[by]] ?? "";
}

/** The rows whose id holds `find`, in any case; "undeclared" finds the undeclared group. */
function matching(rows: CostRow[], by: TurnBreakdown, find: string): CostRow[] {
  const q = find.trim().toLowerCase();
  return q ? rows.filter((r) => (turnId(r, by) || UNDECLARED).toLowerCase().includes(q)) : rows;
}

function TurnSearch({ by, value, onChange }: { by: TurnBreakdown; value: string; onChange: (v: string) => void }) {
  return (
    <ListToolbarSearch>
      <SearchField aria-label={`Find a ${by}`} placeholder={`Find a ${by}`} value={value} onChange={onChange} />
    </ListToolbarSearch>
  );
}

function ms(n: number | null | undefined): string {
  return n == null ? "—" : n.toLocaleString();
}

function topOpsText(ops: { op: string; n: number }[]): string {
  return ops.map((o) => `${o.op} ×${o.n}`).join(", ");
}

/** The figures a phone's four columns leave out, said under the row's id. */
function turnDetail(r: CostRow): string {
  return [
    `${r.calls_empty ?? 0} empty`,
    `first evidence ${ms(r.first_evidence_ms)} ms`,
    `Loom ${ms(r.loom_ms)} ms`,
    `provider wait ${ms(r.provider_wait_ms)} ms`,
    `${fmt(r.response_tokens ?? 0)} response tokens (estimated)`,
    topOpsText(r.top_ops ?? []),
  ]
    .filter(Boolean)
    .join(" · ");
}

/** One row per turn, run or session: when it started, its calls and the reads among them that
 *  found nothing, the time to its first finding read, and where its time and money went. A
 *  phone shows the id, Started, Calls and $, and says the rest under the id. */
function TurnTable({ rows, by, phone }: { rows: CostRow[]; by: TurnBreakdown; phone: boolean }) {
  const idCell = (r: CostRow) => {
    const id = turnId(r, by);
    return (
      <span className="block min-w-0">
        {id ? (
          <span className="font-mono text-xs break-all">{id}</span>
        ) : (
          <span className="text-text-muted">{UNDECLARED}</span>
        )}
        {phone && <span className="block text-xs text-text-muted">{turnDetail(r)}</span>}
      </span>
    );
  };
  const columns: { label: ReactNode; width?: string; cell: (r: CostRow) => ReactNode; phone?: boolean }[] = [
    { label: "Started", width: "110px", cell: (r) => <ListTime time={r.started_at} quiet />, phone: true },
    { label: by[0].toUpperCase() + by.slice(1), cell: idCell, phone: true },
    { label: "Calls", width: "70px", cell: (r) => <span className="tabular">{fmt(r.calls ?? 0)}</span>, phone: true },
    { label: "Empty", width: "70px", cell: (r) => <span className="tabular">{fmt(r.calls_empty ?? 0)}</span> },
    {
      label: (
        <TipTarget tip={ESTIMATED_TIP} underline>
          Response tokens (estimated)
        </TipTarget>
      ),
      cell: (r) => <span className="tabular text-xs">{fmt(r.response_tokens ?? 0)}</span>,
    },
    {
      label: "First evidence ms",
      cell: (r) => <span className="tabular text-xs">{ms(r.first_evidence_ms)}</span>,
    },
    { label: "Loom ms", cell: (r) => <span className="tabular text-xs">{ms(r.loom_ms)}</span> },
    { label: "Provider wait ms", cell: (r) => <span className="tabular text-xs">{ms(r.provider_wait_ms)}</span> },
    { label: "Top ops", cell: (r) => <TopOps ops={r.top_ops ?? []} /> },
    {
      label: "$",
      width: "90px",
      phone: true,
      cell: (r) => (
        <span className="inline-flex items-center gap-1.5">
          {r.cost_usd > 0 ? (
            <span className="tabular font-mono">${r.cost_usd.toFixed(4)}</span>
          ) : (
            <span className="text-text-muted">—</span>
          )}
          {(r.unpriced_ops ?? 0) > 0 && <Badge text="no price" state="warning" size="sm" />}
        </span>
      ),
    },
  ];
  const shown = phone ? columns.filter((c) => c.phone) : columns;
  return (
    <Table
      aria-label={`Usage by ${by}`}
      size="sm"
      headers={shown.map((c) => ({ label: c.label, width: c.width }))}
      rows={rows.map((r, i) => ({ id: i, items: shown.map((c) => ({ label: c.cell(r) })) }))}
    />
  );
}

/** A turn's first three ops as `op ×n`, and the rest of its ten in a tooltip. */
function TopOps({ ops }: { ops: { op: string; n: number }[] }) {
  const rest = ops.length - 3;
  return (
    <span className="font-mono text-xs">
      {topOpsText(ops.slice(0, 3))}
      {rest > 0 && (
        <>
          {" "}
          <TipTarget tip={topOpsText(ops)} underline>
            +{rest}
          </TipTarget>
        </>
      )}
    </span>
  );
}

const MEASURES: CostMeasure[] = ["storage", "index_memory", "compute"];
const MEASURE_DAYS = 7;

/** Bytes on disk, loaded vector index bytes and ClickHouse CPU seconds per namespace, read
 *  on request: the read scans every table the namespace has rows in and the query log. */
function MeasuresSection({ org, namespace }: { org: string; namespace: string }) {
  const [answer, setAnswer] = useState<CostSummary | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const read = () => {
    setBusy(true);
    setError(null);
    listCostRollup(
      { org, namespace },
      { days: MEASURE_DAYS, groupBy: ["namespace"], orgWide: !namespace, measures: MEASURES },
    )
      .then(setAnswer)
      .catch(setError)
      .finally(() => setBusy(false));
  };
  const windowStart = lastDays(MEASURE_DAYS).from_date;
  const estimated = answer?.estimated === true;
  // A server a release behind answers the ledger sums alone and names `measures` as ignored.
  const unsupported = !!answer && notApplied(answer, ["measures"]).length > 0;
  return (
    <div className="rounded-2xl border border-border bg-surface p-5 mb-6">
      <div className="flex items-baseline justify-between gap-3 mb-2">
        <Title type="h2" size="sm">
          Storage, index memory and compute
        </Title>
        <Button type="secondary" htmlType="button" className="shrink-0" onClick={read} disabled={busy}>
          {answer ? "Measure again" : "Measure"}
        </Button>
      </div>
      <p className="m-0 mb-3 text-xs text-text-muted leading-relaxed">
        Each namespace's bytes on disk and loaded vector index memory today, and the ClickHouse CPU seconds of its calls
        and source syncs over the last {MEASURE_DAYS} days.
      </p>
      {busy && (
        <LoadingSkeleton label="Measuring storage, index memory and compute">
          <Skeleton className="h-20 w-full" />
        </LoadingSkeleton>
      )}
      {!busy && !!error && <ListState kind="error" things="measures" error={error} onRetry={read} />}
      {!busy && !error && unsupported && <p className="m-0 text-xs text-text-muted">{notSupportedLine("measures")}</p>}
      {!busy && !error && answer && !unsupported && (
        <>
          {estimated && <p className="m-0 mb-2 text-xs text-text-muted">Estimated at this deployment's unit prices.</p>}
          {!!answer.compute_from && answer.compute_from > windowStart && (
            <p className="m-0 mb-2 text-xs text-text-muted">
              The query log holds compute from {answer.compute_from}; earlier days count none.
            </p>
          )}
          <Table
            aria-label="Storage, index memory and compute by namespace"
            size="sm"
            headers={[
              { label: "Namespace" },
              { label: "Storage", width: "110px" },
              { label: "Index memory", width: "120px" },
              { label: "CPU s", width: "90px" },
              ...(estimated ? [{ label: "Est. $", width: "90px" }] : []),
            ]}
            rows={answer.rows.map((r, i) => ({
              id: i,
              items: [
                { label: <span className="font-mono text-xs">{r.namespace || "—"}</span> },
                { label: <span className="tabular text-xs">{bytes(r.storage_bytes)}</span> },
                { label: <span className="tabular text-xs">{bytes(r.index_memory_bytes)}</span> },
                { label: <span className="tabular text-xs">{cpuSeconds(r.compute_cpu_s)}</span> },
                ...(estimated
                  ? [{ label: <span className="tabular font-mono text-xs">{usd(r.estimated_cost_usd)}</span> }]
                  : []),
              ],
            }))}
          />
          <p className="m-0 mt-2 text-xs tabular text-text-muted">
            Total: {bytes(answer.total_storage_bytes)} storage, {bytes(answer.total_index_memory_bytes)} index memory,{" "}
            {cpuSeconds(answer.total_compute_cpu_s)} CPU s
            {estimated && `, ${usd(answer.total_estimated_cost_usd)} estimated`}
          </p>
        </>
      )}
    </div>
  );
}

/** A byte count in binary units, the unit the unit prices use. */
function bytes(n: number | null | undefined): string {
  if (n == null) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = n;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return unit === 0 ? `${value} B` : `${value.toFixed(1)} ${units[unit]}`;
}

function cpuSeconds(n: number | null | undefined): string {
  return n == null ? "—" : n.toFixed(2);
}

function usd(n: number | null | undefined): string {
  return n == null ? "—" : `$${n.toFixed(4)}`;
}

/** A dimension's value, or what an empty one means. */
function labelCell(value: string | null | undefined, none: string): ReactNode {
  return value ? <span className="font-mono text-xs">{value}</span> : <span className="text-text-muted">{none}</span>;
}

/** A source by name, a removed one's included, its id on hover; an id the registry no longer holds, or a source
 *  not readable here, reads "unknown source". */
function sourceCell(r: CostRow): ReactNode {
  if (!r.source) return <span className="text-text-muted">— no source</span>;
  return r.source_name ? (
    <span className="font-mono text-xs" title={r.source}>
      {r.source_name}
    </span>
  ) : (
    <span className="italic text-text-muted" title={r.source}>
      unknown source
    </span>
  );
}

function agentCell(r: CostRow): ReactNode {
  if (!r.agent) return <span className="text-text-muted">—</span>;
  return SENTINEL_AGENTS.has(r.agent) ? (
    <span className="italic text-text-muted">{displayAgent(r.agent)}</span>
  ) : (
    displayAgent(r.agent)
  );
}

/** The budget line for a spend that leaves out the ops that called a model with no price. */
function lowerBound(b: BudgetStatus): string {
  const n = b.unpriced_ops;
  if (n == null) return "Spend is a lower bound: some operations had no price";
  return `Spend is a lower bound: ${n.toLocaleString()} ${n === 1 ? "operation" : "operations"} had no price`;
}

function fmt(n: number): string {
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(n);
}

/**
 * BudgetCapEditor — inline cap editor on the Usage tab, so a user staring at "you're over
 * the $1 cap" changes it where they read it instead of in NamespaceSettingsDialog.
 * Round-trips namespace.register, then the page re-reads the budget.
 */
function BudgetCapEditor({
  org,
  namespace,
  currentCap,
  unavailable,
  onSaved,
}: {
  org: string;
  namespace: string;
  currentCap: number;
  /** Why the caller cannot change the cap: Edit cap stays in view, unavailable, with it. */
  unavailable: string | null;
  onSaved: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<string>(String(currentCap || 0));
  const [busy, setBusy] = useState(false);
  // A reason that appears while the editor is open closes it: nothing is sent once the role
  // falls short, and the editor does not come back by itself if the reason clears.
  useEffect(() => {
    if (unavailable) setEditing(false);
  }, [unavailable]);

  if (!editing || unavailable) {
    return (
      <Unavailable reason={unavailable} tip="Edit this namespace's daily cost cap">
        <Button
          type="empty"
          htmlType="button"
          iconLeft="pencil"
          className="shrink-0"
          onClick={() => {
            setDraft(String(currentCap || 0));
            setEditing(true);
          }}
        >
          Edit cap
        </Button>
      </Unavailable>
    );
  }

  const save = async () => {
    if (unavailable) return;
    const v = parseFloat(draft);
    if (Number.isNaN(v) || v < 0) {
      toast("Cap must be a non-negative number", "error");
      return;
    }
    setBusy(true);
    try {
      // Fetch the full namespace row so we don't clobber other fields
      // on the ReplacingMergeTree write. namespace.register replaces
      // EVERY field in the row on insert; passing partial = wipes.
      const ns = await getNamespace({ org, namespace });
      if (!ns) {
        toast("Namespace not found", "error");
        return;
      }
      await reregisterNamespace({ org, namespace }, ns, { daily_cost_cap_usd: v });
      // The sidebar's badge and this page read budget status through one shared cache.
      invalidateShared(`budget:${org}/${namespace}`);
      toast(v > 0 ? `Cap set to $${v.toFixed(4)}/day` : "Cap removed (inherits global default)", "ok");
      setEditing(false);
      onSaved();
    } catch (e) {
      toastError("Couldn't save cap", e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="inline-flex items-center gap-1.5 shrink-0">
      <div className="w-32">
        <NumberField
          aria-label="Daily cost cap in dollars"
          startContent="$"
          step="0.01"
          min="0"
          autoFocus
          value={draft}
          onChange={(value) => setDraft(value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void save();
            if (e.key === "Escape") setEditing(false);
          }}
          disabled={busy}
        />
      </div>
      <IconButton label="Save" icon="check" size="sm" onClick={save} disabled={busy} />
      <IconButton label="Cancel" icon="cross" size="sm" onClick={() => setEditing(false)} disabled={busy} />
    </div>
  );
}
