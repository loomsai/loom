import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import {
  assignStewardship,
  listStewardship,
  type ItemTarget,
  type StewardTarget,
  type StewardshipItem,
  type StewardshipList,
} from "../../api/stewardship";
import { NamespaceReminderInbox } from "../../flows/NamespaceReminderInbox";
import { StewardshipReviewDialog } from "../../flows/StewardshipReviewDialog";
import { AgentBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { RewrittenSinceMark } from "../../components/RewrittenSinceMark";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { Chip, TipTarget, Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { RowMenu } from "../../components/ui/RowMenu";
import { docsCount, docsText } from "../../lib/docsText";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { isSingleUser } from "../../api";
import { reviewDecided, STEWARDSHIP_ITEM_KEYS, useIdentity, useStore } from "../../lib/state";
import {
  ABSENT,
  DOCUMENT_UNAVAILABLE_WHY,
  FILTER_STATES,
  NEEDS_PERSON,
  problemLabel,
  resultLabel,
  stateLabel,
  stateTone,
  stewardName,
  UNAVAILABLE_WHY,
} from "../../lib/stewardship";
import { useOpReason } from "../../lib/useOpReason";
import { useRowNav } from "../../lib/useRowNav";
import { useUrlParam } from "../../lib/useUrlParam";
import { MORE_SHOWN, useShowMore } from "../../lib/useShowMore";

// The item dialog opens on a click: its chunk loads on the first open, here and in the
// memory drawer. The review dialog is part of this tab's own chunk: only the tab opens it.
const StewardshipDialog = lazy(() =>
  import("../../flows/StewardshipDialog").then((m) => ({ default: m.StewardshipDialog })),
);

/** The most items one read lists, which is also the most a namespace holds. */
const LISTED = 500;

const HEADERS = [
  { label: "Item" },
  { label: "Steward" },
  { label: "State" },
  { label: "Last review" },
  { label: "Next review" },
  { label: "Problems" },
  { label: <span className="sr-only">Actions</span>, width: "56px" },
];

// One empty list for every render before the first answer.
const NONE: StewardshipItem[] = [];

// A memory key and a document address can be spelled alike: the kind is part of the key.
const rowKey = (i: StewardshipItem) => `${i.target_kind}/${i.agent ?? "-"}/${i.target_key}`;
const isDocument = (i: StewardshipItem) => i.target_kind === "document";
/** What an item is, in a sentence about it. */
const noun = (i: StewardshipItem) => (isDocument(i) ? "document" : "memory");
const ROWS = {
  key: rowKey,
  rows: (box: HTMLDivElement | null): Array<[string, HTMLElement]> =>
    [...(box?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [el.dataset.key ?? "", el]),
};

const targetOf = (i: StewardshipItem): ItemTarget =>
  isDocument(i)
    ? { kind: "document", uri: i.target_key }
    : { kind: "memory", key: i.target_key, agent: i.agent ?? "-" };
/** One dialog per target: a draft never carries over to another item. Two memories of one
 *  key differ by their agent. */
function targetKey(t: StewardTarget): string {
  if (t.kind === "namespace") return "namespace";
  return t.kind === "memory" ? `memory/${t.agent}/${t.key}` : `document/${t.uri}`;
}

const NONE_YET = <span className="text-text-muted">—</span>;

const GONE = "That item is not under stewardship any more.";

/** The counts over every item of the namespace, whatever the filters: the total, then each
 *  state and each problem that holds an item, then the items nobody can act on. */
function countsLine(list: StewardshipList): string {
  const counts = list.counts ?? {};
  const nobody = counts.nobody_to_act ?? 0;
  const parts = [
    ...Object.entries(counts.by_state ?? {}).map(([state, n]) => `${stateLabel(state)} ${fmtInt(n)}`),
    ...Object.entries(counts.by_problem ?? {}).map(([problem, n]) => `${problemLabel(problem)} ${fmtInt(n)}`),
    ...(nobody > 0 ? [`Nobody to act ${fmtInt(nobody)}`] : []),
  ];
  const total = counts.total ?? 0;
  const lead = `In this namespace: ${fmtInt(total)} ${total === 1 ? "item" : "items"} under stewardship`;
  return parts.length ? `${lead}. ${parts.join(" · ")}` : lead;
}

/**
 * Stewardship: who answers for each shared memory and each document of the namespace, as a
 * register. Each row is an item (a memory by its key, a document by its address), its
 * steward, whether its review is current, its last and next review and what keeps the
 * steward from acting. A document whose text was stored again since its review under the
 * same content hash carries a mark beside its state, with a link to the document.
 * A writer who is signed in as a person records a review from
 * the row's menu; a service account, and anyone on a deployment with sign-in off, is told a
 * review needs a person. An admin changes or removes a steward and ends stewardship there, and
 * names the fallback steward; a first assignment is made from the memory's own menu or the
 * document's row in the Library. Every other role sees the rows, and each control says the
 * role it needs. Under the fallback steward, the weekly reminder's inbox is named
 * (`NamespaceReminderInbox`, which makes its own two reads).
 *
 * It reads when the tab opens, for a role that reaches the list, and again when a filter
 * changes (every filter runs on the server) or the memory drawer over it writes. A deployment
 * that does not serve stewardship says so in one line.
 *
 * An address that names an item (`STEWARDSHIP_ITEM_KEYS`) draws that item first, marked as selected,
 * and gives its link the focus; when the whole list (no filter, not cut) does not hold it, a line
 * says so over the list.
 */
export function StewardshipPanel() {
  const identity = useIdentity();
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  // Bumped by every write the memory drawer makes, an assignment among them: the register
  // is read again.
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const listReason = useOpReason("stewardship.list", identity.namespace);
  const assignReason = useOpReason("stewardship.assign", identity.namespace);
  const reviewRole = useOpReason("stewardship.review", identity.namespace);
  // A review is a person's: the server refuses a service account, and with sign-in off a
  // call carries no principal, except the single user's on a server only this machine reaches.
  const noPerson = useStore(
    (s) => (s.whoami?.authenticated === false && !isSingleUser()) || s.whoami?.is_service_account === true,
  );
  const reviewReason = reviewRole ?? (noPerson ? NEEDS_PERSON : null);
  const [mine, setMine] = useState(false);
  const [problemsOnly, setProblemsOnly] = useState(false);
  // The states listed; none lists every state.
  const [states, setStates] = useState<string[]>([]);
  const [list, setList] = useState<StewardshipList | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  // The read asked for and the one the rows answer: a filter change keeps the rows, busy.
  const asked = `${mine}/${problemsOnly}/${states.join()}/${reload}/${memoriesVersion}`;
  const [answered, setAnswered] = useState<string | null>(null);
  const [editing, setEditing] = useState<StewardTarget | null>(null);
  const [reviewing, setReviewing] = useState<ItemTarget | null>(null);
  const scope = { org: identity.org, namespace: identity.namespace };

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      if (listReason) {
        // What is held may be another role's answer.
        setList(null);
        return;
      }
      listStewardship(scope, { mine, problemsOnly, states, limit: LISTED, signal })
        .then((r) => live() && setList(r))
        .catch((e: unknown) => live() && setError(e))
        .finally(() => live() && setAnswered(asked));
    },
    [identity.org, identity.namespace, mine, problemsOnly, states.join(), reload, memoriesVersion, listReason],
  );

  const listed = list?.items ?? NONE;
  const namedKind = useUrlParam(STEWARDSHIP_ITEM_KEYS[0]);
  const namedKey = useUrlParam(STEWARDSHIP_ITEM_KEYS[1]);
  const namedAgent = useUrlParam(STEWARDSHIP_ITEM_KEYS[2]) || "-";
  const named = namedKind !== null && namedKey !== null;
  const selected = named
    ? (listed.find(
        (i) => i.target_kind === namedKind && i.target_key === namedKey && (i.agent || "-") === namedAgent,
      ) ?? null)
    : null;
  const selectedKey = selected ? rowKey(selected) : null;
  // The item the address names leads, whatever the list's order.
  const items = useMemo(
    () => (selected ? [selected, ...listed.filter((i) => i !== selected)] : listed),
    [listed, selected],
  );
  const {
    shown,
    list: box,
    moreLabel,
    showMore,
  } = useShowMore<StewardshipItem, HTMLDivElement>(items, MORE_SHOWN, ROWS);
  // The focus goes to the named item's link once, when its row is first drawn: a later
  // read of the same list leaves the focus where the person put it.
  const focused = useRef<string | null>(null);
  useEffect(() => {
    if (selectedKey === focused.current) return;
    focused.current = selectedKey;
    if (selectedKey === null) return;
    ROWS.rows(box.current)
      .find(([key]) => key === selectedKey)?.[1]
      .focus();
  }, [selectedKey, box]);
  // The keys are one tab stop, as every row list (lib/useRowNav).
  const nav = useRowNav({
    enabled: !inspectedMemoryKey && editing === null && reviewing === null && shown.length > 0,
  });

  if (listReason) return <p className="m-0 text-sm text-text-muted">{listReason}</p>;
  if (error)
    return isOpAbsent(error) ? (
      <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
    ) : (
      <ListState kind="error" things="stewardship" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  if (list === null) return <TableSkeleton label="Loading stewardship" />;

  const change = async (item: StewardshipItem, to: { steward?: string; review_every_days?: number }, done: string) => {
    try {
      await assignStewardship(scope, targetOf(item), to);
      toast(done, "ok");
      setReload((n) => n + 1);
    } catch (e) {
      toastError(`Couldn't change stewardship of ${item.target_key}`, e);
    }
  };
  const end = async (item: StewardshipItem) => {
    const sure = await confirmAction({
      title: `End stewardship of ${item.target_key}?`,
      message: `The ${noun(item)} stays as it is. It leaves this list, and its steward and review interval are removed.`,
      confirmLabel: "End stewardship",
      danger: true,
    });
    // Both fields: an interval of 0 alone keeps the stored steward on the ended item.
    if (sure) await change(item, { steward: "", review_every_days: 0 }, `Ended stewardship of ${item.target_key}`);
  };
  const filtered = mine || problemsOnly || states.length > 0;
  // A filter or a cut list may hide the item: only the whole list says that it is gone.
  const gone = named && !selected && !filtered && !list.truncated && answered === asked;
  const toggleState = (state: string) =>
    setStates((on) => (on.includes(state) ? on.filter((s) => s !== state) : [...on, state]));
  const fallback = list.fallback_steward ?? "";

  return (
    <div className="space-y-3">
      <p className="m-0 text-sm text-text-muted">{countsLine(list)}</p>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span>Fallback steward: {fallback ? stewardName(fallback) : "none"}</span>
        {list.fallback_problem && <Badge text={problemLabel(list.fallback_problem)} state="warning" size="sm" />}
        <Unavailable reason={assignReason}>
          <Button type="secondary" htmlType="button" onClick={() => setEditing({ kind: "namespace" })}>
            Change
          </Button>
        </Unavailable>
      </div>
      <NamespaceReminderInbox org={identity.org} namespace={identity.namespace} />
      <div className="flex flex-wrap items-center gap-2">
        <Chip label="Mine" selected={mine} onClick={() => setMine((v) => !v)} />
        <Chip label="Problems only" selected={problemsOnly} onClick={() => setProblemsOnly((v) => !v)} />
        {/* biome-ignore lint/a11y/useSemanticElements: a fieldset draws a frame the filter row has none of */}
        <span role="group" aria-label="State" className="flex flex-wrap items-center gap-2">
          {FILTER_STATES.map((state) => (
            <Chip
              key={state}
              label={stateLabel(state)}
              selected={states.includes(state)}
              onClick={() => toggleState(state)}
            />
          ))}
        </span>
      </div>
      {gone && (
        <p className="m-0 text-sm text-text-muted" role="status">
          {GONE}
        </p>
      )}
      {items.length === 0 && filtered ? (
        <ListState
          kind="filtered"
          things="items"
          onClear={() => {
            setMine(false);
            setProblemsOnly(false);
            setStates([]);
          }}
        />
      ) : items.length === 0 ? (
        <ListState
          kind="empty"
          icon="users"
          title="No stewards yet"
          description={
            assignReason
              ? "A namespace admin names a steward for a shared memory or a document."
              : "Name who answers for a shared memory or a document and how often it is reviewed: open a memory and choose Stewardship from its More menu, or choose it from a document's menu in Documents."
          }
        />
      ) : (
        <>
          <div ref={nav}>
            <div ref={box}>
              <Table
                aria-label="Stewardship"
                aria-busy={answered !== asked || undefined}
                size="sm"
                headers={HEADERS}
                rows={shown.map((item) => ({
                  id: rowKey(item),
                  "aria-current": item === selected ? ("true" as const) : undefined,
                  items: [
                    {
                      label: (
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          <Link
                            component="button"
                            type="button"
                            data-row-open=""
                            data-key={rowKey(item)}
                            size="sm"
                            weight="mono"
                            className="min-w-0 max-w-full truncate text-left"
                            onClick={() => setEditing(targetOf(item))}
                          >
                            {item.target_key}
                          </Link>
                          {item === selected && <Badge text="Selected" state="neutral" size="sm" />}
                          {isDocument(item) && <Badge text="Document" state="neutral" size="sm" />}
                          {!!item.open_marks && (
                            <Badge
                              text={docsText("ui.stewardship.open_marks", { n: fmtInt(item.open_marks) })}
                              state="neutral"
                              size="sm"
                            />
                          )}
                          {(item.open_drafts ?? 0) > 0 && (
                            <Badge
                              text={docsCount("ui.review.stewardship_drafts", item.open_drafts ?? 0)}
                              state="warning"
                              size="sm"
                            />
                          )}
                          {!!item.agent && item.agent !== "-" && <AgentBadge agent={item.agent} />}
                          {item.state === "missing" && (
                            <TipTarget tip={isDocument(item) ? DOCUMENT_UNAVAILABLE_WHY : UNAVAILABLE_WHY}>
                              <Badge text={stateLabel("missing")} state="neutral" size="sm" />
                            </TipTarget>
                          )}
                        </div>
                      ),
                      overflowMode: "wrap",
                    },
                    {
                      label: (
                        <div className="min-w-0">
                          <div className="break-all">
                            {item.steward ? stewardName(item.steward) : <span className="text-text-muted">—</span>}
                          </div>
                          {!!item.responsible && item.responsible !== item.steward && (
                            <div className="text-xs text-text-muted">falls to {stewardName(item.responsible)}</div>
                          )}
                        </div>
                      ),
                      overflowMode: "wrap",
                    },
                    {
                      label:
                        item.state && item.state !== "missing" ? (
                          <div className="flex min-w-0 flex-wrap items-center gap-2">
                            <Badge text={stateLabel(item.state)} state={stateTone(item.state)} size="sm" />
                            {item.rewritten_since_review && <RewrittenSinceMark uri={item.target_key} />}
                          </div>
                        ) : (
                          NONE_YET
                        ),
                      overflowMode: "wrap",
                    },
                    {
                      label: item.last_review ? (
                        <div className="min-w-0">
                          <div>
                            {resultLabel(item.last_review.result)},{" "}
                            <ListTime time={item.last_review.reviewed_at} quiet />
                          </div>
                          <div className="break-all text-xs text-text-muted">
                            by {stewardName(item.last_review.reviewed_by.replace(/^(human|process):/, ""))}
                          </div>
                        </div>
                      ) : (
                        NONE_YET
                      ),
                      overflowMode: "wrap",
                    },
                    {
                      label: item.next_review_at ? <ListTime time={item.next_review_at} quiet /> : NONE_YET,
                    },
                    {
                      label: item.problem ? (
                        <Badge text={problemLabel(item.problem)} state="warning" size="sm" />
                      ) : (
                        <span className="text-text-muted">—</span>
                      ),
                    },
                    {
                      label: (
                        <RowMenu
                          name={item.target_key}
                          items={[
                            // An unavailable item has no content to read.
                            ...(item.state === "missing"
                              ? []
                              : [
                                  {
                                    label: "Review…",
                                    reason: reviewReason,
                                    onSelect: () => setReviewing(targetOf(item)),
                                  },
                                ]),
                            {
                              label: "Change steward…",
                              reason: assignReason,
                              onSelect: () => setEditing(targetOf(item)),
                            },
                            ...(item.steward
                              ? [
                                  {
                                    label: "Remove steward",
                                    reason: assignReason,
                                    onSelect: () =>
                                      void change(item, { steward: "" }, `Removed the steward of ${item.target_key}`),
                                  },
                                ]
                              : []),
                            {
                              label: "End stewardship",
                              danger: true,
                              reason: assignReason,
                              onSelect: () => void end(item),
                            },
                          ]}
                        />
                      ),
                    },
                  ],
                }))}
              />
            </div>
          </div>
          {moreLabel && (
            <Button type="secondary" htmlType="button" onClick={showMore}>
              {moreLabel}
            </Button>
          )}
          {list.truncated && <p className="m-0 text-xs text-text-muted">The first {fmtInt(LISTED)} are listed.</p>}
        </>
      )}
      {reviewing && (
        <StewardshipReviewDialog
          key={targetKey(reviewing)}
          org={identity.org}
          namespace={identity.namespace}
          target={reviewing}
          onClose={() => setReviewing(null)}
          onReviewed={() => {
            setReload((n) => n + 1);
            // An overdue review is a worklist kind: the counts are read again.
            reviewDecided();
          }}
        />
      )}
      {editing && (
        <Suspense fallback={null}>
          <StewardshipDialog
            key={targetKey(editing)}
            org={identity.org}
            namespace={identity.namespace}
            target={editing}
            onClose={() => setEditing(null)}
            onChanged={() => setReload((n) => n + 1)}
          />
        </Suspense>
      )}
    </div>
  );
}
