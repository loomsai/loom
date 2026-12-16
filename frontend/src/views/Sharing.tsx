import { useState } from "react";
import { toolActivityRows } from "../lib/flowRows";
import { useAbortableEffect } from "../lib/hooks";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { Title } from "@clickhouse/click-ui/Title";
import {
  getMySharingSummary,
  isAuthDisabled,
  type SharingAgentNamespaceRow,
  type SharingSummary,
  type CodeRepoSummary,
} from "../api";
import { sharedCodeRepos, sharedMine } from "../lib/sharedReads";
import { useStore, useIdentity } from "../lib/state";
import { takeUpNamespace } from "../lib/takeUpNamespace";
import { canCallCodeRepos } from "../lib/canCall";
import { Skeleton } from "../components/Skeleton";
import { EmptyState } from "../components/EmptyState";
import { InYourSessions } from "../components/InYourSessions";
import { andList, displayAgent, SENTINEL_AGENTS } from "../lib/format";
import { humanizeError } from "../lib/errorWords";
import { PageContainer } from "../layout/PageContainer";
import { ScopeBadge } from "../components/ScopeBadge";
import { LoadingSkeleton, PageHeader, PathSteps, Stat, TipTarget } from "../components/ui";
import {
  collectionPlace,
  collectionTitleOf,
  knownCollections,
  useSharedCollections,
  withTwinNames,
} from "../lib/collectionPlaces";
import { isCollectionName } from "../lib/namespace";

export function Sharing() {
  // The summary itself spans every namespace the caller holds a grant on
  // ("what you're sharing" needs all of them); the Tool activity table is
  // filtered to the namespace this page shows. Re-fetch when the namespace picker fires
  // so the filter follows it.
  const identity = useIdentity();
  const [showAllNamespaces, setShowAllNamespaces] = useState(false);
  // One heading for the four render branches below: the H1 and the scope
  // it reads from.
  const heading = (
    <PageHeader title="Flow">
      <ScopeBadge kind="namespace" value={identity.namespace} />
    </PageHeader>
  );
  const [data, setData] = useState<SharingSummary | null>(null);
  const [repoNames, setRepoNames] = useState<Set<string>>(new Set());
  // repo @ branch + join rule per repository namespace (a repository is named by what it
  // indexes and how you join, never by "public"/"private", which mean something else on a
  // memory namespace).
  const [repoInfo, setRepoInfo] = useState<Map<string, CodeRepoSummary>>(new Map());
  const setView = useStore((s) => s.setView);
  const navigate = useStore((s) => s.navigate);
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  // The titles are read only once the summary names a collection.
  const collectionRows = useSharedCollections(
    data?.namespaces.some((n) => isCollectionName(n.namespace)) ? identity.org : null,
  );
  useAbortableEffect(
    (_signal, live) => {
      // `code.repos` follows the list_mine read and runs only when a code-kind row (or an
      // admin claim) says the caller can read repositories; a failed list_mine asks for
      // nothing.
      sharedMine(identity.org)
        .then((rows) => {
          if (!live()) return;
          setRepoNames(new Set(rows.filter((r) => r.kind === "code").map((r) => r.namespace)));
          if (!canCallCodeRepos(rows, whoami)) {
            setRepoInfo(new Map());
            return;
          }
          sharedCodeRepos(identity.org)
            .then((repos) => {
              if (live()) setRepoInfo(new Map(repos.map((r) => [r.namespace, r])));
            })
            .catch(() => {
              if (live()) setRepoInfo(new Map());
            });
        })
        .catch(() => {
          if (live()) {
            setRepoNames(new Set());
            setRepoInfo(new Map());
          }
        });
    },
    [identity.org],
  );
  const [error, setError] = useState<string | null>(null);

  useAbortableEffect(
    (signal, live) => {
      setData(null);
      setError(null);
      getMySharingSummary({ signal })
        .then((d) => {
          if (live()) setData(d);
        })
        .catch((e) => {
          if (live()) setError(humanizeError(e, { bare: true, read: true }));
        });
    },
    [identity.org, identity.namespace],
  );

  if (error) {
    return (
      <PageContainer>
        {heading}
        <p className="text-sm text-text-muted mb-6">Couldn't load activity: {error}</p>
      </PageContainer>
    );
  }

  if (!data) {
    return (
      <PageContainer>
        {heading}
        <p className="text-sm text-text-muted mb-6">
          Where your memories flow — which tools wrote, which read, and which namespaces you share with.
        </p>
        {/* Placeholders for the totals, then the two lists. */}
        <LoadingSkeleton label="Loading activity">
          <div className="space-y-3">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
              <Skeleton className="h-20 w-full" />
              <Skeleton className="h-20 w-full" />
              <Skeleton className="h-20 w-full" />
              <Skeleton className="h-20 w-full" />
            </div>
            <Skeleton className="h-40 w-full" />
            <Skeleton className="h-40 w-full" />
          </div>
        </LoadingSkeleton>
      </PageContainer>
    );
  }

  const { totals, window_days } = data;
  // A code index is a repository you read, not a namespace you share into — it gets its
  // own block and its own verbs (in the Repositories section), never a row among memory
  // namespaces. A collection is shared in the Library: listed apart, by title, and not
  // counted as a namespace.
  const namespaces = data.namespaces.filter((n) => !repoNames.has(n.namespace) && !isCollectionName(n.namespace));
  const repos = data.namespaces.filter((n) => repoNames.has(n.namespace));
  const collections = data.namespaces.filter((n) => isCollectionName(n.namespace));
  // Two that look the same are told apart by their names, as in the Library.
  const collectionName = withTwinNames(
    (ns) => collectionTitleOf(ns, collectionRows, mine),
    [...collections.map((c) => c.namespace), ...knownCollections(collectionRows, mine)],
  );
  // "1 namespace, 2 repositories and 1 collection" for a list of places; "2 collections",
  // never "0 namespaces and 2 collections"; "" for none, where the line says nothing of a count.
  // A repository's branches are one repository.
  const counted = (names: readonly string[]): string => {
    const memory = names.filter((n) => !repoNames.has(n) && !isCollectionName(n)).length;
    const repoCount = new Set(names.filter((n) => repoNames.has(n)).map((n) => repoInfo.get(n)?.repo ?? n)).size;
    const shared = names.filter(isCollectionName).length;
    const parts = [
      memory > 0 ? `${memory} namespace${memory === 1 ? "" : "s"}` : "",
      repoCount > 0 ? `${repoCount} ${repoCount === 1 ? "repository" : "repositories"}` : "",
      shared > 0 ? `${shared} collection${shared === 1 ? "" : "s"}` : "",
    ].filter(Boolean);
    return andList(parts);
  };
  const spanned = counted(data.namespaces.map((n) => n.namespace));
  const empty = totals.namespaces === 0 && totals.agents === 0;

  if (empty) {
    return (
      <PageContainer>
        {heading}
        <p className="text-sm text-text-muted mb-6">
          Where your memories flow — which tools wrote, which read, and which namespaces you share with.
        </p>
        <EmptyState
          icon="share-network"
          title="No activity yet"
          // With auth off the picker offers no public namespaces to join: one person uses the server.
          description={`Once your agents start writing memories — or you join a public namespace${
            isAuthDisabled() ? "" : " from the namespace picker → Find public namespaces to join"
          } — the cross-tool flow will appear here.`}
        />
      </PageContainer>
    );
  }

  return (
    <PageContainer>
      {heading}
      <p className="text-sm text-text-muted mb-6">
        Where your memories flow — which tools wrote, which read, and which namespaces you share with.
      </p>

      <section className="mb-8">
        <Title type="h2" size="sm" className="mb-3">
          Last {window_days} days
        </Title>
        <div className={`grid grid-cols-2 gap-3 ${namespaces.length > 0 ? "md:grid-cols-4" : "md:grid-cols-3"}`}>
          <Stat label="Writes" value={totals.writes.toLocaleString()} />
          <Stat label="Recalls" value={totals.recalls.toLocaleString()} />
          <Stat label="Cross-namespace recalls" value={totals.cross_namespace_recalls.toLocaleString()} />
          {/* Collections and repositories are counted in the line below, not as namespaces. */}
          {namespaces.length > 0 && <Stat label="Active namespaces" value={namespaces.length.toLocaleString()} />}
        </div>
        <p className="mt-2 text-xs text-text-muted leading-relaxed">
          {spanned && `Totals span the ${spanned} you hold a grant on. `}A write is any operation that puts knowledge
          into a namespace — a memory, a captured observation, a seeded conversation, a typed record. A recall is a
          memory search or a code read. A cross-namespace recall is a search that read more than the namespace it was
          addressed to: all your own namespaces, or the ones you took up. Served counts each memory an agent's read
          returned from a namespace, context packs included, so a namespace that reaches sessions through packs shows
          served memories with no recall.
        </p>
      </section>

      {/* WHAT YOU'RE SHARING — namespace membership with member count
          and your 7-day activity. Rows ordered by recent activity
          (heat) so high-traffic namespaces float to the top. */}
      <section className="mb-8">
        <Title type="h2" size="sm" className="mb-3">
          What you're sharing
        </Title>
        {namespaces.length === 0 ? (
          <div className="text-sm text-text-muted py-3">No namespace memberships yet.</div>
        ) : (
          <div className="space-y-2">
            {[...namespaces]
              .sort((a, b) => b.writes_7d + b.recalls_7d - (a.writes_7d + a.recalls_7d))
              .map((n) => (
                <div
                  key={n.namespace}
                  className="p-3.5 rounded-xl border border-border bg-surface flex items-center gap-3"
                >
                  <Icon
                    name={n.visibility === "public" ? "globe" : "lock"}
                    size="sm"
                    aria-hidden="true"
                    className="shrink-0"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="font-mono text-sm text-text truncate">{n.namespace}</span>
                      <RoleBadge role={n.role} />
                      <span className="text-xs text-text-muted">{n.visibility}</span>
                    </div>
                    <div className="mt-1 text-xs text-text-muted tabular flex items-center gap-3">
                      <span className="inline-flex items-center gap-1">
                        <Icon name="users" size="xs" aria-hidden="true" />
                        {n.member_count} member{n.member_count === 1 ? "" : "s"}
                      </span>
                      <span>·</span>
                      <span>
                        {n.writes_7d.toLocaleString()} write{n.writes_7d === 1 ? "" : "s"}
                      </span>
                      <span>
                        {n.recalls_7d.toLocaleString()} recall{n.recalls_7d === 1 ? "" : "s"}
                      </span>
                      <span title="Memories this namespace served to agents in the last 7 days, context packs included">
                        {n.served_7d == null ? "served: not recorded" : `${n.served_7d.toLocaleString()} served`}
                      </span>
                    </div>
                    {/* Stated only from the stored list_mine rows: no line while they are absent. */}
                    <InYourSessions
                      entry={mine?.find((r) => r.namespace === n.namespace)}
                      onTakeUp={() => takeUpNamespace(identity.org, n.namespace)}
                    />
                  </div>
                </div>
              ))}
          </div>
        )}
      </section>

      {collections.length > 0 && (
        <section className="mb-8">
          <Title type="h2" size="sm" className="mb-3">
            Collections
          </Title>
          <div className="space-y-2">
            {collections.map((n) => (
              <div
                key={n.namespace}
                className="p-3.5 rounded-xl border border-border bg-surface flex items-center gap-3"
              >
                <Icon name="folder-open" size="sm" aria-hidden="true" className="shrink-0" />
                <div className="min-w-0 flex-1">
                  <div className="flex min-w-0 items-center gap-2">
                    {/* The title wraps inside its link, so a long one is read whole and neither
                        widens the card nor has its ring clipped; the place under it is the link's
                        description, and look-alikes differ by name. */}
                    <Link
                      component="button"
                      type="button"
                      size="sm"
                      className="min-w-0 max-w-full text-left"
                      aria-describedby={`place-${n.namespace}`}
                      onClick={() => navigate("knowledge", { query: { collection: n.namespace } })}
                    >
                      <span className="break-words">{collectionName(n.namespace)}</span>
                    </Link>
                    <RoleBadge role={n.role} />
                  </div>
                  <div id={`place-${n.namespace}`} className="mt-1 break-words text-xs text-text-muted">
                    <PathSteps steps={collectionPlace(n.namespace, collectionRows)} />
                  </div>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      {repos.length > 0 && (
        <section className="mb-8">
          <Title type="h2" size="sm" className="mb-3">
            Repositories you read
          </Title>
          {/* One row per repository; the branches you read beneath it. */}
          <div className="space-y-2">
            {Array.from(
              repos
                .reduce((by, n) => {
                  const info = repoInfo.get(n.namespace);
                  const key = info?.repo ?? n.namespace;
                  const grp = by.get(key) ?? { repo: key, rule: info?.join_policy, rows: [] as typeof repos };
                  grp.rows.push(n);
                  if (!grp.rule && info?.join_policy) grp.rule = info.join_policy;
                  by.set(key, grp);
                  return by;
                }, new Map<string, { repo: string; rule?: string; rows: typeof repos }>())
                .values(),
            ).map((grp) => {
              const reads = grp.rows.reduce((a, n) => a + n.recalls_7d, 0);
              const readers = Math.max(...grp.rows.map((n) => n.member_count));
              return (
                <div key={grp.repo} className="p-3.5 rounded-xl border border-border bg-surface flex items-start gap-3">
                  <Icon name="code" size="sm" aria-hidden="true" className="shrink-0 mt-0.5" />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-sm font-medium text-text truncate">{grp.repo}</span>
                      {grp.rule && (
                        <Badge
                          size="sm"
                          state={grp.rule === "open" ? "success" : "warning"}
                          text={grp.rule === "open" ? "open" : grp.rule === "closed" ? "closed" : "restricted"}
                        />
                      )}
                      <span className="text-xs text-text-muted">read-only</span>
                    </div>
                    <div className="mt-1 flex items-center gap-1.5 flex-wrap">
                      {grp.rows.map((n) => {
                        const branch = repoInfo.get(n.namespace)?.branch;
                        const badge = (
                          <Badge
                            size="sm"
                            state="neutral"
                            text={<span className="font-mono">{branch ?? n.namespace}</span>}
                          />
                        );
                        return branch ? (
                          <TipTarget key={n.namespace} tip={n.namespace}>
                            {badge}
                          </TipTarget>
                        ) : (
                          <span key={n.namespace}>{badge}</span>
                        );
                      })}
                    </div>
                    <div className="mt-1 text-xs text-text-muted tabular">
                      {grp.rows.length} branch{grp.rows.length === 1 ? "" : "es"} you read · {readers.toLocaleString()}{" "}
                      reader{readers === 1 ? "" : "s"} incl. agents · {reads.toLocaleString()} read
                      {reads === 1 ? "" : "s"} in {window_days} days
                    </div>
                  </div>
                  <Button type="empty" htmlType="button" className="shrink-0" onClick={() => setView("code")}>
                    Open in Repositories
                  </Button>
                </div>
              );
            })}
          </div>
        </section>
      )}

      {/* TOOL ACTIVITY — per-agent writes vs recalls inside the namespace
          this page shows, with a switch to every namespace
          the summary covers. The asymmetry IS the story: an agent that
          recalls far more than it writes is a consumer; writes-heavy agents
          are producers. */}
      {(() => {
        const scope = toolActivityRows(data, identity.namespace, showAllNamespaces);
        const withNamespace = scope.kind === "all" || scope.kind === "outside";
        const rows = scope.rows;
        return (
          <section className="mb-8">
            <div className="flex items-baseline justify-between gap-3 mb-3 flex-wrap">
              <Title type="h2" size="sm">
                Tool activity
                {scope.kind === "namespace" && (
                  <span className="ml-2 font-mono font-normal text-xs">in {scope.namespace}</span>
                )}
                {withNamespace && scope.places.length > 0 && (
                  <span className="ml-2 font-normal text-xs">across the {counted(scope.places)} you can read</span>
                )}
              </Title>
              {scope.kind === "namespace" && scope.otherPlaces.length > 0 && (
                <Button type="empty" htmlType="button" onClick={() => setShowAllNamespaces(true)}>
                  Also show {counted(scope.otherPlaces)}
                </Button>
              )}
              {scope.kind === "all" && identity.namespace && (
                <Button type="empty" htmlType="button" onClick={() => setShowAllNamespaces(false)}>
                  Only {identity.namespace}
                </Button>
              )}
            </div>
            {scope.kind === "outside" && (
              <p className="text-xs text-text-muted mb-3 leading-relaxed">
                <span className="font-mono">{scope.namespace}</span> is not among the namespaces you hold a grant on, so
                this page has no activity for it. Showing every namespace the summary covers instead.
              </p>
            )}
            <Table
              size="sm"
              noDataMessage={
                scope.kind === "namespace"
                  ? `No tool activity in ${scope.namespace} in the last ${window_days} days.`
                  : "No agent activity yet."
              }
              headers={[
                { label: "Agent" },
                ...(withNamespace ? [{ label: "Where" }] : []),
                { label: "Writes" },
                { label: "Recalls" },
                {
                  label: "Fan-out",
                  title: "Searches that fanned out across all your own namespaces",
                },
                {
                  label: "Pack size",
                  title:
                    "Median size, in tokens, of the context packs this agent received in this namespace in the last 7 days",
                },
                {
                  label: "Taken up",
                  title:
                    "Largest size, in tokens, of the two pack sections served from namespaces taken up into a session",
                },
                { label: "Pattern" },
              ]}
              rows={rows.map((a) => {
                const isSentinel = SENTINEL_AGENTS.has(a.agent);
                const ns = a.namespace;
                return {
                  id: `${a.agent}::${ns}`,
                  items: [
                    {
                      label: (
                        <span className={isSentinel ? "italic text-text-muted" : "font-mono"}>
                          {displayAgent(a.agent)}
                        </span>
                      ),
                    },
                    ...(withNamespace
                      ? [
                          {
                            label: isCollectionName(ns) ? (
                              <span className="text-xs text-text-muted">collection {collectionName(ns)}</span>
                            ) : (
                              <span className="font-mono text-xs text-text-muted">{ns}</span>
                            ),
                          },
                        ]
                      : []),
                    { label: <span className="tabular">{a.writes.toLocaleString()}</span> },
                    { label: <span className="tabular">{a.recalls.toLocaleString()}</span> },
                    { label: <span className="tabular">{a.cross_namespace_recalls.toLocaleString()}</span> },
                    { label: <span className="tabular">{packSize(a)}</span> },
                    { label: <span className="tabular">{takenUpSizes(a)}</span> },
                    { label: <span className="text-xs text-text-muted">{isSentinel ? "—" : agentPattern(a)}</span> },
                  ],
                };
              })}
            />
          </section>
        );
      })()}
    </PageContainer>
  );
}

const NOT_RECORDED = "not recorded";

/** The median pack size with thousands separators; "not recorded" when no pack of the
 *  agent and namespace recorded a size, or the server answers no such figure. */
function packSize(a: SharingAgentNamespaceRow): string {
  return a.pack_tokens_p50 == null ? NOT_RECORDED : a.pack_tokens_p50.toLocaleString();
}

/** Both sections served from taken-up namespaces, by name, each with its largest size. */
function takenUpSizes(a: SharingAgentNamespaceRow): string {
  const { other_namespaces_tokens_max: others, taken_up_memories_tokens_max: memories } = a;
  if (others == null || memories == null) return NOT_RECORDED;
  return `other_namespaces ${others.toLocaleString()} · taken_up_memories ${memories.toLocaleString()}`;
}

/**
 * Bucket an agent into producer / consumer / mixed by the
 * writes:recalls ratio. Heuristic — the goal is a one-glance label,
 * not a calibrated metric.
 */
function agentPattern(a: { writes: number; recalls: number }): string {
  if (a.writes === 0 && a.recalls === 0) return "—";
  if (a.writes === 0) return "consumer";
  if (a.recalls === 0) return "producer";
  const ratio = a.recalls / Math.max(1, a.writes);
  if (ratio >= 3) return "consumer (reads >> writes)";
  if (ratio <= 0.33) return "producer (writes >> reads)";
  return "mixed";
}

const ROLE_STATE: Record<string, BadgeState> = { admin: "info", writer: "success" };

function RoleBadge({ role }: { role: string }) {
  return <Badge size="sm" state={ROLE_STATE[role] ?? "neutral"} text={role} />;
}
