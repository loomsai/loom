import { useLayoutEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import {
  detachSchemaCheck,
  listSchemaChecks,
  type SchemaCheckList,
  type SchemaCheckSummary,
} from "../../api/schemaChecks";
import type { ItemTarget } from "../../api/stewardship";
import { AgentBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { Chip, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { focusInMain, ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import {
  ABSENT,
  detachConfirm,
  keepCheckSectionOpen,
  STATE_LABEL,
  stateTone,
  stateWords,
} from "../../lib/schemaChecks";
import { setViewParam, useIdentity, useStore } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";
import { openButtonRows, useRowNav } from "../../lib/useRowNav";
import { MORE_SHOWN, useShowMore } from "../../lib/useShowMore";
import { useUrlParam } from "../../lib/useUrlParam";

/** The address key of the filter: the chosen states, joined by commas. */
const FILTER_KEY = "check_state";

/** The states a check is in, in the order of the chips: those that need a person first. */
const STATES = ["drift", "unable", "out_of_date", "missing", "never_run", "passed"];

const HEADERS = [
  { label: "Item" },
  { label: "Source" },
  { label: "State" },
  { label: "Last checked" },
  { label: <span className="sr-only">Actions</span>, width: "96px" },
];

// One empty list for every render before the first answer.
const NONE: SchemaCheckSummary[] = [];
const NONE_YET = <span className="text-text-muted">—</span>;

// A memory key and a document address can be spelled alike: the kind is part of the key.
const rowKey = (i: SchemaCheckSummary) => `${i.target_kind}/${i.agent || "-"}/${i.target_key}`;
const isDocument = (i: SchemaCheckSummary) => i.target_kind === "document";
const targetOf = (i: SchemaCheckSummary): ItemTarget =>
  isDocument(i)
    ? { kind: "document", uri: i.target_key }
    : { kind: "memory", key: i.target_key, agent: i.agent || "-" };
const ROWS = { key: rowKey, rows: openButtonRows };

/** The states the address names, in the chips' order: a value that is no state is dropped. */
function chosenStates(named: string | null): string[] {
  const asked = (named ?? "").split(",");
  return STATES.filter((state) => asked.includes(state));
}

/**
 * Schema checks: every check attached in the namespace, one row a check, with the item it
 * is attached to, the registration it names, its state and its newest result. The counts
 * above the list are the namespace's, whatever the filter, and each state's chip filters
 * the list to it; the filter is the address's `check_state`. A row opens its document or
 * its memory with the Schema check section open, where the check is run, changed or
 * detached. A check whose target is gone has nothing to open: an admin detaches it from
 * its row, and every other role sees the control with the role it needs.
 *
 * It reads when the tab opens, for a role that reaches the list, when the filter changes
 * (it runs on the server) and after a detach. Every value is the server's: nothing is
 * counted or derived here.
 */
export function SchemaChecksPanel() {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const openDocument = useStore((s) => s.openDocument);
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  const listReason = useOpReason("knowledge.schema_checks.list", identity.namespace);
  const detachReason = useOpReason("knowledge.schema_checks.set", identity.namespace);
  const states = chosenStates(useUrlParam(FILTER_KEY));
  const filter = states.join();
  // Writing the address draws nothing: the count draws the panel again.
  const [, setFilterWrites] = useState(0);
  const [list, setList] = useState<SchemaCheckList | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  // The read asked for and the one the rows answer: a filter change keeps the rows, busy.
  const asked = `${filter}/${reload}`;
  const [answered, setAnswered] = useState<string | null>(null);
  // The row whose detach is out.
  const [detaching, setDetaching] = useState<string | null>(null);
  const sending = useRef(false);
  // The panel is keyed by namespace, so a detach that answers after it goes is dropped.
  const mounted = useMounted();
  const scope = { org: identity.org, namespace: identity.namespace };

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      if (listReason) {
        // What is held may be another role's answer.
        setList(null);
        return;
      }
      listSchemaChecks(scope, { states, signal })
        .then((r) => live() && setList(r))
        .catch((e: unknown) => live() && setError(e))
        .finally(() => live() && setAnswered(asked));
    },
    [identity.org, identity.namespace, filter, reload, listReason],
  );

  const items = list?.items ?? NONE;
  const {
    shown,
    list: box,
    moreLabel,
    showMore,
  } = useShowMore<SchemaCheckSummary, HTMLDivElement>(items, MORE_SHOWN, ROWS);
  // The keys are one tab stop, as every row list (lib/useRowNav).
  const nav = useRowNav({ enabled: !inspectedMemoryKey && shown.length > 0 });
  // A detach removes the row whose button held the focus: once the list is read again,
  // focus that fell to the page goes to the first row, or to the first state when the
  // filter matches no row, or to the page's heading when no check is left.
  const refocus = useRef(false);
  const chips = useRef<HTMLSpanElement | null>(null);
  useLayoutEffect(() => {
    if (!refocus.current || answered !== asked) return;
    refocus.current = false;
    if (document.activeElement === document.body)
      focusInMain(ROWS.rows(box.current)[0]?.[1] ?? chips.current?.querySelector<HTMLElement>("button") ?? null);
  }, [answered, asked, box]);

  if (listReason) return <p className="m-0 text-sm text-text-muted">{listReason}</p>;
  if (error)
    return isOpAbsent(error) ? (
      <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
    ) : (
      <ListState kind="error" things="schema checks" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  if (list === null) return <TableSkeleton label="Loading schema checks" />;

  const total = list.counts?.total ?? 0;
  const byState = list.counts?.by_state ?? {};
  // While a read is out, the rows held answer the read before it, under another filter.
  const reading = answered !== asked;
  if (total === 0)
    return (
      <ListState
        kind="empty"
        icon="database"
        title="No schema check is attached in this namespace."
        description="A namespace admin attaches one to a document on the Documents page or to a shared memory, under Schema check."
      />
    );

  const setStates = (next: string[]) => {
    setViewParam(FILTER_KEY, next.length ? next.join() : null);
    setFilterWrites((n) => n + 1);
  };
  const toggle = (state: string) =>
    setStates(states.includes(state) ? states.filter((s) => s !== state) : chosenStates([...states, state].join()));
  const open = (item: SchemaCheckSummary) => {
    // The item opens with its Schema check section open, by the session's remembered choice.
    keepCheckSectionOpen(true);
    if (isDocument(item)) openDocument(item.target_key);
    else inspect(item.target_key, { agent: item.agent || "-" });
  };
  const detach = async (item: SchemaCheckSummary) => {
    // A second click while the question or the call is out sends nothing.
    if (sending.current || !(await confirmAction(detachConfirm(item.target_key))) || sending.current) return;
    sending.current = true;
    setDetaching(rowKey(item));
    try {
      await detachSchemaCheck(scope, targetOf(item));
      toast("Check detached", "ok");
      if (!mounted.current) return;
      refocus.current = true;
      setReload((n) => n + 1);
    } catch (e) {
      toastError("Couldn't detach the check", e);
    } finally {
      sending.current = false;
      if (mounted.current) setDetaching(null);
    }
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <p className="m-0 text-sm text-text-muted">
          In this namespace: {fmtInt(total)} {total === 1 ? "schema check" : "schema checks"}
        </p>
        {/* biome-ignore lint/a11y/useSemanticElements: a fieldset draws a frame the filter row has none of */}
        <span ref={chips} role="group" aria-label="State" className="flex flex-wrap items-center gap-2">
          {STATES.map((state) => (
            <Chip
              key={state}
              label={STATE_LABEL[state]}
              count={byState[state] ?? 0}
              selected={states.includes(state)}
              onClick={() => toggle(state)}
            />
          ))}
        </span>
      </div>
      {items.length === 0 && reading ? (
        // No row is held, and what the read that is out matches is not known yet.
        <TableSkeleton label="Loading schema checks" />
      ) : items.length === 0 ? (
        <ListState kind="filtered" things="schema checks" onClear={() => setStates([])} />
      ) : (
        <>
          <div ref={nav}>
            <div ref={box}>
              <Table
                aria-label="Schema checks"
                aria-busy={reading || undefined}
                size="sm"
                headers={HEADERS}
                rows={shown.map((item) => {
                  const missing = item.state === "missing";
                  const last = item.last_result;
                  return {
                    id: rowKey(item),
                    items: [
                      {
                        label: (
                          <div className="flex min-w-0 flex-wrap items-center gap-2">
                            {missing ? (
                              // The target is gone: there is nothing to open.
                              <span className="min-w-0 max-w-full truncate font-mono text-sm">{item.target_key}</span>
                            ) : (
                              <Link
                                component="button"
                                type="button"
                                data-row-open=""
                                data-key={rowKey(item)}
                                size="sm"
                                weight="mono"
                                className="min-w-0 max-w-full truncate text-left"
                                onClick={() => open(item)}
                              >
                                {item.target_key}
                              </Link>
                            )}
                            {isDocument(item) && <Badge text="Document" state="neutral" size="sm" />}
                            {!isDocument(item) && !!item.agent && item.agent !== "-" && (
                              <AgentBadge agent={item.agent} />
                            )}
                          </div>
                        ),
                        overflowMode: "wrap" as const,
                      },
                      {
                        label: <span className="break-all text-sm">{item.source}</span>,
                        overflowMode: "wrap" as const,
                      },
                      {
                        label: (
                          <Badge text={stateWords(item.state, last?.reason)} state={stateTone(item.state)} size="sm" />
                        ),
                      },
                      {
                        label: last ? (
                          <div className="min-w-0">
                            <ListTime time={last.checked_at} quiet />
                            {!last.of_current_content && <div className="text-xs text-text-muted">earlier content</div>}
                            {!last.of_current_definition && (
                              <div className="text-xs text-text-muted">earlier definition</div>
                            )}
                          </div>
                        ) : (
                          NONE_YET
                        ),
                      },
                      {
                        label: missing ? (
                          <Unavailable reason={detachReason}>
                            {/* The row's one control: the row's stop in the list's keys. */}
                            <BusyButton
                              type="secondary"
                              htmlType="button"
                              data-row-open=""
                              data-key={rowKey(item)}
                              aria-label={`Detach the schema check of ${item.target_key}`}
                              busy={detaching === rowKey(item)}
                              onClick={() => void detach(item)}
                            >
                              Detach
                            </BusyButton>
                          </Unavailable>
                        ) : null,
                      },
                    ],
                  };
                })}
              />
            </div>
          </div>
          {moreLabel && (
            <Button type="secondary" htmlType="button" onClick={showMore}>
              {moreLabel}
            </Button>
          )}
        </>
      )}
    </div>
  );
}
