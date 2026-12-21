import { useEffect, useState } from "react";
import { useAbortableEffect } from "../../lib/hooks";
import { Badge } from "@clickhouse/click-ui/Badge";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Table } from "@clickhouse/click-ui/Table";
import { useStore } from "../../lib/state";
import { callReason } from "../../lib/callReason";
import { NO_NAMESPACE_PICKED, useNamespaceRoleRead } from "../../lib/namespaceRole";
import { ForgetMemoriesDialog } from "../../flows/ForgetMemoriesDialog";
import { RowMenu } from "../../components/ui/RowMenu";
import { listConnectedAgents, type ConnectedAgentRow } from "../../api";
import { parseChTime } from "../../lib/chTime";
import { AgentBadge } from "../../components/AgentBadge";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { BusyButton } from "../../components/ui/BusyButton";
import { IconButton } from "../../components/IconButton";
import { TableSkeleton } from "../../components/Skeleton";

/**
 * Usage's Clients tab — which AI clients have written to Loom in the last N hours.
 *
 * Rolls over agent_events, grouping every client request under its
 * self-identified `agent` (claude-desktop, cursor, claude-code, …): a
 * row appearing within seconds of a client write confirms the MCP
 * connection works. A client's operations and model cost are the Spend tab's
 * By agent breakdown, not repeated here. Troubleshooting copy lives in the
 * rendered description / empty states below.
 */
const HEADERS = [{ label: "Client" }, { label: "Namespaces" }, { label: "Primary" }, { label: "Last seen" }];
const ACTIONS_HEADER = { label: <span className="sr-only">Actions</span>, width: "52px" };

const WINDOWS = [
  { value: "1", label: "1 hour" },
  { value: "24", label: "24 hours" },
  { value: "168", label: "7 days" },
  { value: "720", label: "30 days" },
];

export function ClientsPanel() {
  const identity = useStore((s) => s.identity);
  const [windowHours, setWindowHours] = useState<number>(24);
  // The rows read, with the org and window they were read for: another's are not shown.
  const readFor = `${identity?.org}/${windowHours}`;
  const [read, setRead] = useState<{ key: string; rows: ConnectedAgentRow[] } | null>(null);
  const rows = read && read.key === readFor ? read.rows : null;
  const [error, setError] = useState<unknown>(null);
  // A refresh keeps the table on screen, marked busy, until it answers; a new window reads
  // as loading.
  const [refreshing, setRefreshing] = useState(false);
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity?.namespace);
  // Forget stays in each row's menu for a role that cannot call it, with the role it needs.
  // memory.clear names the picked namespace: with none picked there is nothing to clear.
  const forgetReason = !identity
    ? null
    : identity.namespace
      ? callReason("memory.clear", roleRead, whoami, identity.namespace)
      : NO_NAMESPACE_PICKED;
  const [forget, setForget] = useState<string | null>(null);
  // A reason that appears while the dialog is open closes it, so nothing is sent below the gate.
  useEffect(() => {
    if (forgetReason) setForget(null);
  }, [forgetReason]);
  const headers = [...HEADERS, ACTIONS_HEADER];

  // Refresh and Retry read again through the effect, so a newer read drops an older one.
  const [reads, setReads] = useState(0);
  const load = (signal: AbortSignal, live: () => boolean) => {
    if (!identity) return;
    setError(null);
    setRefreshing(true);
    const key = readFor;
    listConnectedAgents({ org: identity.org, window_hours: windowHours }, { signal })
      .then((r) => {
        if (live()) setRead({ key, rows: r.rows || [] });
      })
      .catch((e) => {
        if (live()) setError(e);
      })
      .finally(() => {
        if (live()) setRefreshing(false);
      });
  };
  useAbortableEffect(load, [identity?.org, windowHours, reads]);

  if (!identity) return null;

  return (
    <>
      <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
        <div className="text-sm text-text-muted max-w-[72ch]">
          The AI clients that write to Loom, when each was last active and where it writes.{" "}
          <span className="inline-flex align-middle">
            <IconButton
              icon="info-in-circle"
              size="xs"
              label="About clients"
              tooltip="Every client names itself in its requests, and this tab rolls them up. If a client you expect is not here within seconds of an action, check its config and restart it."
            />
          </span>
        </div>
        <BusyButton
          type="secondary"
          htmlType="button"
          iconLeft="refresh"
          onClick={() => setReads((n) => n + 1)}
          busy={refreshing}
        >
          Refresh
        </BusyButton>
      </div>

      <ListToolbar
        label="Time window and count"
        search={false}
        count={!error && rows !== null ? `${rows.length} client${rows.length === 1 ? "" : "s"}` : undefined}
      >
        <ButtonGroup
          aria-label="Time window"
          options={WINDOWS}
          selected={String(windowHours)}
          onClick={(value) => setWindowHours(Number(value))}
        />
      </ListToolbar>

      {!!error && (
        <ListState kind="error" things="connected clients" error={error} onRetry={() => setReads((n) => n + 1)} />
      )}
      {!error && rows === null && (
        <Table
          aria-label="Connected clients"
          aria-busy
          size="sm"
          headers={headers}
          rows={[]}
          noDataMessage={<TableSkeleton label="Loading connected clients" />}
        />
      )}
      {!error && rows !== null && rows.length === 0 && (
        <ListState
          kind="empty"
          icon="plug"
          title="No client has written in this window"
          description={
            windowHours <= 24
              ? "A client shows here once it writes. Connect an agent to set one up; a client you just set up writes after you restart it."
              : "Either no client has ever written to this org, or the window is too narrow. Try 7 days or 30 days."
          }
          connect="primary"
        />
      )}
      {!error && rows !== null && rows.length > 0 && (
        <div data-testid="clients-table" aria-busy={refreshing || undefined}>
          <Table
            aria-label="Connected clients"
            size="sm"
            headers={headers}
            rows={rows.map((r) => {
              const seen = parseChTime(r.last_seen);
              const stale = !seen || Date.now() - seen.getTime() > 24 * 3600 * 1000;
              return {
                id: r.agent,
                items: [
                  { label: <AgentBadge agent={r.agent} /> },
                  { label: <span className="tabular">{r.namespaces_touched}</span> },
                  { label: <span className="font-mono text-xs text-text-muted">{r.primary_namespace}</span> },
                  {
                    label: (
                      // Not seen for a day: said by a badge, not by the colour of the time alone.
                      <span className="inline-flex items-center gap-1.5">
                        <ListTime time={r.last_seen} quiet className="text-text-muted" />
                        {stale && <Badge text="Stale" state="warning" size="sm" />}
                      </span>
                    ),
                  },
                  // `-` is no agent: memory.clear refuses it as a confirmation anyone can type.
                  {
                    label: r.agent !== "-" && (
                      <RowMenu
                        name={r.agent}
                        items={[
                          {
                            label: identity.namespace
                              ? `Forget its memories in ${identity.namespace}`
                              : "Forget its memories",
                            icon: "trash",
                            danger: true,
                            reason: forgetReason,
                            onSelect: () => setForget(r.agent),
                          },
                        ]}
                      />
                    ),
                  },
                ],
              };
            })}
          />
        </div>
      )}
      {forget && <ForgetMemoriesDialog agent={forget} onClose={() => setForget(null)} />}
    </>
  );
}
