// The Copy rules page, the Memories section's third tab: the rules that propose memories
// from another namespace to this one, each with what it selects in words. A rule's owner
// adds, revises, enables, pauses, schedules and deletes it here, and an admin of the
// namespace deletes any rule. A writer previews a rule, its owner runs it from the preview,
// and Past runs lists the records previews and runs left. Every viewer reads each rule's
// schedule, what its last run did and when the next is due. Every name, owner,
// revision, count and time shown is the server's.
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { Table } from "@clickhouse/click-ui/Table";
import { parseAuditSubject, type AuditEntry } from "../api/auditLog";
import { deleteCopyRule, listCopyRuleRuns, listCopyRules, setCopyRule, type CopyRule } from "../api/copyRules";
import { NameBadge } from "../components/AgentBadge";
import { confirmAction } from "../components/ConfirmDialog";
import { MemoryTabs } from "../components/MemoryTabs";
import { ScopeBadge } from "../components/ScopeBadge";
import { TableSkeleton } from "../components/Skeleton";
import { toast, toastError } from "../components/Toast";
import { Alert, ListTime, Loading, PageHeader, SectionHeading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { RowMenu } from "../components/ui/RowMenu";
import { CopyRuleDialog } from "../flows/CopyRuleDialog";
import { CopyRulePreviewDialog } from "../flows/CopyRulePreviewDialog";
import { PageContainer } from "../layout/PageContainer";
import {
  COPY_RULES_ABSENT,
  RUNS_OFF,
  SCHEDULE_HINT,
  SCHEDULE_NEEDS_ENABLED,
  SCHEDULE_ON,
  SOURCE_UNNAMED,
  UNREADABLE,
  WITHHELD,
  lastRunCounts,
  noPastRuns,
  pastBy,
  pastKind,
  pastProposed,
  pastRun,
  ruleWords,
  runWords,
  scheduleWords,
  scheduled,
  undecidedWords,
} from "../lib/copyRules";
import { fmtInt } from "../lib/format";
import { parseChTime } from "../lib/chTime";
import { useAbortableEffect } from "../lib/hooks";
import { useNamespaceRole } from "../lib/namespaceRole";
import { isOpAbsent } from "../lib/opAbsent";
import { focusViewHeading } from "../lib/place";
import { useIdentity, useStore } from "../lib/state";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { useOpReason } from "../lib/useOpReason";

const TAB = "Copy rules";

/** What a copy rule is and is not, beside Copy live to namespace… which writes at once:
 *  under the tabs, or in the empty state. */
const description = (namespace: string) =>
  `A copy rule proposes each new memory it selects in another namespace to ${namespace} for review: nothing lands until a reviewer approves it, and nobody gets access to the source. To write one memory's live copy here now, use Copy live to namespace… on the memory. To limit what agents may write here, use a guardrail policy.`;

const HEADERS = [
  { label: "Rule" },
  { label: "From" },
  { label: "Selects" },
  { label: "Owner", width: "180px" },
  { label: "Revision", width: "90px" },
  { label: "Schedule", width: "230px" },
  { label: "Enabled", width: "100px" },
  { label: <span className="sr-only">Actions</span>, width: "56px" },
];

/** How far back Past runs reads, in days, and how many records one page of it holds. */
const PAST_DAYS = 90;
const PAST_PAGE = 50;
const PAST = "Past runs";

const PAST_HEADERS = [
  { label: "When", width: "110px" },
  { label: "Rule and revision" },
  { label: "By", width: "180px" },
  { label: "Kind", width: "90px" },
  { label: "Proposed", width: "120px" },
  { label: "Held back", width: "100px" },
  { label: "Failed", width: "80px" },
];

/** The list's answer, or its failure. */
interface ListRead {
  rules: CopyRule[];
  /** False only when the answer says the deployment makes no scheduled run. */
  runsOn: boolean;
  error: unknown;
}

/** The rule whose preview is open, as its row listed it when the dialog opened; `consent`
 *  when the Schedule switch opened it. */
interface Previewing {
  rule: CopyRule;
  consent: boolean;
}

const STATE_LINE = "m-0 text-xs text-text-muted";

/** The records read so far, the cursor of the next, older page, or the first read's failure. */
interface PastRead {
  rows: AuditEntry[];
  older: string | null;
  error: unknown;
}

/** What the open dialog edits: a new rule, or the one to revise. */
type Editing = { rule: CopyRule | null };

const byId = (a: CopyRule, b: CopyRule) => (a.rule_id < b.rule_id ? -1 : a.rule_id > b.rule_id ? 1 : 0);

export function CopyRules() {
  const identity = useIdentity();
  // Keyed by the namespace: nothing read for one namespace is drawn under another.
  return <RuleList key={`${identity.org}/${identity.namespace}`} />;
}

function RuleList() {
  const identity = useIdentity();
  const subject = useStore((s) => s.whoami?.subject ?? "");
  const role = useNamespaceRole(identity.namespace);
  // Why the caller cannot save a rule here, or delete one: the role each takes.
  const saveReason = useOpReason("memory.copy_rule.set", identity.namespace);
  const deleteReason = useOpReason("memory.copy_rule.delete", identity.namespace);
  // A preview takes the same role; the server decides whether the caller reads the source.
  const previewReason = useOpReason("memory.copy_rule.run", identity.namespace);
  const [reload, setReload] = useState(0);
  const [read, setRead] = useState<ListRead | null>(null);
  const [editing, setEditing] = useState<Editing | null>(null);
  const [previewing, setPreviewing] = useState<Previewing | null>(null);
  // The rules with a save or a delete in flight: a second press on one waits for the first.
  const busy = useRef(new Set<string>());

  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await listCopyRules(identity, { signal });
        // An answer that leaves the switch out is one of a deployment that makes the runs.
        if (live())
          setRead({ rules: answer.rules ?? [], runsOn: answer.unattended_runs_enabled !== false, error: null });
      } catch (e) {
        if (live()) setRead({ rules: [], runsOn: true, error: e });
      }
    },
    [identity.org, identity.namespace, reload],
  );

  /** The listed rules with `rule` in its place by id. A save's answer carries no last
   *  run, and a save makes none: the row keeps the one it listed. */
  const put = (rule: CopyRule) =>
    setRead((was) => {
      if (was === null || was.error != null) return was;
      const listed = was.rules.find((r) => r.rule_id === rule.rule_id);
      const row = { ...rule, last_run: rule.last_run ?? listed?.last_run };
      return { ...was, rules: [...was.rules.filter((r) => r.rule_id !== rule.rule_id), row].sort(byId) };
    });

  const toggle = async (rule: CopyRule, enabled: boolean) => {
    if (busy.current.has(rule.rule_id)) return;
    busy.current.add(rule.rule_id);
    put({ ...rule, enabled });
    try {
      // The stored conditions as they are, so the save changes nothing but the state and
      // the rule keeps its revision.
      const answer = await setCopyRule(identity, {
        rule_id: rule.rule_id,
        from_namespace: rule.from_namespace,
        conditions: rule.conditions,
        enabled,
      });
      put(answer.rule);
    } catch (e) {
      put(rule);
      toastError(`Couldn't ${enabled ? "enable" : "pause"} ${rule.rule_id}`, e);
    } finally {
      busy.current.delete(rule.rule_id);
    }
  };

  /** Turn the rule's schedule off. Turning one on is a consent, given in the preview. */
  const unschedule = async (rule: CopyRule) => {
    if (busy.current.has(rule.rule_id)) return;
    busy.current.add(rule.rule_id);
    put({ ...rule, schedule: null, next_due: null });
    try {
      const answer = await setCopyRule(identity, {
        rule_id: rule.rule_id,
        from_namespace: rule.from_namespace,
        conditions: rule.conditions,
        enabled: rule.enabled,
        schedule_hours: 0,
      });
      put(answer.rule);
    } catch (e) {
      put(rule);
      toastError(`Couldn't turn off the schedule of ${rule.rule_id}`, e);
    } finally {
      busy.current.delete(rule.rule_id);
    }
  };

  const remove = async (rule: CopyRule) => {
    if (busy.current.has(rule.rule_id)) return;
    const ok = await confirmAction({
      title: `Delete copy rule ${rule.rule_id}?`,
      message: "Memories it already copied stay.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    busy.current.add(rule.rule_id);
    try {
      await deleteCopyRule(identity, rule.rule_id);
      setRead((was) => was && { ...was, rules: was.rules.filter((r) => r.rule_id !== rule.rule_id) });
      toast(`Copy rule ${rule.rule_id} deleted`);
      // The row's menu left with the row.
      focusViewHeading();
    } catch (e) {
      toastError(`Couldn't delete ${rule.rule_id}`, e);
    } finally {
      busy.current.delete(rule.rule_id);
    }
  };

  const add = (
    <Unavailable reason={saveReason}>
      <Button type="primary" htmlType="button" iconLeft="plus" onClick={() => setEditing({ rule: null })}>
        Add copy rule
      </Button>
    </Unavailable>
  );
  const absent = read?.error != null && isOpAbsent(read.error);
  const empty = read !== null && read.error == null && read.rules.length === 0;
  // Add is the header's action once the list has rows; the empty list offers it in the
  // rows' place, and a list that could not be read offers neither.
  const listed = read !== null && read.error == null && read.rules.length > 0;

  return (
    <PageContainer>
      <PageHeader title="Memories" tab={TAB} actions={listed && add}>
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      <MemoryTabs active="copy-rules" />
      {editing && (
        <CopyRuleDialog
          rule={editing.rule}
          rules={read?.rules ?? []}
          onClose={() => setEditing(null)}
          onSaved={(rule) => {
            put(rule);
            setEditing(null);
          }}
        />
      )}
      {previewing && (
        <CopyRulePreviewDialog
          // The row as it is listed now: a preview asked for again reads the rule and puts it here.
          rule={read?.rules.find((r) => r.rule_id === previewing.rule.rule_id) ?? previewing.rule}
          consent={previewing.consent}
          onClose={() => setPreviewing(null)}
          onRule={put}
        />
      )}
      {absent ? (
        // A server that does not serve copy rules (a replica of the build before them,
        // during a rolling upgrade): one line, with no Retry and no action.
        <p className="m-0 text-sm text-text-muted">{COPY_RULES_ABSENT}</p>
      ) : empty ? (
        <>
          <ListState
            kind="empty"
            icon="copy"
            title="No copy rules"
            description={description(identity.namespace)}
            actions={add}
          />
          {/* A deleted rule's records outlive it. */}
          <PastRuns />
        </>
      ) : (
        <>
          <p className="mb-4 max-w-2xl text-sm text-text-muted">{description(identity.namespace)}</p>
          {read?.error != null ? (
            <ListState
              kind="error"
              things="copy rules"
              error={read.error}
              onRetry={() => {
                // The failed read is dropped, so the read in flight shows in its place.
                setRead(null);
                setReload((n) => n + 1);
              }}
            />
          ) : (
            <>
              {read?.runsOn === false && (
                <div className="mb-4">
                  <Alert role="status" state="info" text={RUNS_OFF} />
                </div>
              )}
              <Table
                aria-label={TAB}
                aria-busy={read === null || undefined}
                noDataMessage={read === null ? <TableSkeleton label="Loading copy rules" /> : undefined}
                size="sm"
                headers={HEADERS}
                rows={(read?.rules ?? []).map((rule) => {
                  const words = ruleWords(rule);
                  // Its owner changes a rule; an admin of the namespace may also delete it.
                  const owns = subject !== "" && subject === rule.owner;
                  // A save sends the source back, so a rule whose source is withheld is not
                  // saved from here.
                  const changeReason =
                    saveReason ??
                    (!owns
                      ? `Only its owner, ${rule.owner}, changes this rule.`
                      : rule.from_namespace === ""
                        ? SOURCE_UNNAMED
                        : null);
                  const removeReason =
                    deleteReason ??
                    (owns || role === "admin"
                      ? null
                      : `Only its owner, ${rule.owner}, or an admin of ${identity.namespace} deletes this rule.`);
                  return {
                    id: rule.rule_id,
                    items: [
                      { label: <span className="break-all font-mono">{rule.rule_id}</span>, overflowMode: "wrap" },
                      {
                        label:
                          rule.from_namespace === "" ? (
                            <span className="text-text-muted">{WITHHELD}</span>
                          ) : (
                            <span className="break-all font-mono">{rule.from_namespace}</span>
                          ),
                        overflowMode: "wrap",
                      },
                      {
                        label: words ?? <span className="text-text-muted">{UNREADABLE}</span>,
                        overflowMode: "wrap",
                      },
                      {
                        label: (
                          // A flex box, so a long name is cut at the cell's width.
                          <div className="flex min-w-0">
                            <NameBadge name={rule.owner} quiet />
                          </div>
                        ),
                      },
                      { label: <span className="tabular">{fmtInt(rule.revision)}</span> },
                      {
                        label: (
                          <ScheduleCell
                            rule={rule}
                            runsOn={read?.runsOn !== false}
                            // The Enabled switch's test: the rule's owner, on a rule this
                            // dashboard can save.
                            switchable={changeReason === null && words !== null}
                            // Turning it on is a consent to what the preview shows.
                            onChange={(on) => (on ? setPreviewing({ rule, consent: true }) : void unschedule(rule))}
                          />
                        ),
                        overflowMode: "wrap",
                      },
                      {
                        // A rule that cannot be read is never saved from here, so its state
                        // is read, not switched.
                        label:
                          changeReason === null && words !== null ? (
                            <Switch
                              checked={rule.enabled}
                              onCheckedChange={(on) => void toggle(rule, on === true)}
                              aria-label={`${rule.rule_id} enabled`}
                            />
                          ) : rule.enabled ? (
                            "On"
                          ) : (
                            "Paused"
                          ),
                      },
                      {
                        label: (
                          <RowMenu
                            name={rule.rule_id}
                            items={[
                              {
                                label: "Preview…",
                                reason: previewReason,
                                onSelect: () => setPreviewing({ rule, consent: false }),
                              },
                              {
                                label: "Revise…",
                                reason: changeReason ?? (words === null ? UNREADABLE : null),
                                onSelect: () => setEditing({ rule }),
                              },
                              {
                                label: "Delete…",
                                danger: true,
                                reason: removeReason,
                                onSelect: () => void remove(rule),
                              },
                            ]}
                          />
                        ),
                      },
                    ],
                  };
                })}
              />
              <PastRuns />
            </>
          )}
        </>
      )}
    </PageContainer>
  );
}

/** A rule's Schedule cell: the owner's switch, or the schedule in words for anyone else,
 *  then what the last run did and when the next is due. */
function ScheduleCell({
  rule,
  runsOn,
  switchable,
  onChange,
}: {
  rule: CopyRule;
  /** False while the deployment makes no scheduled run: no due time is said. */
  runsOn: boolean;
  switchable: boolean;
  onChange: (on: boolean) => void;
}) {
  const id = useId();
  const held = scheduled(rule);
  // What the switch does not say itself: a schedule's interval, and what a paused rule
  // with no schedule needs first.
  const words = held ? scheduleWords(rule) : rule.enabled ? null : SCHEDULE_NEEDS_ENABLED;
  return (
    <div className="space-y-1">
      {switchable ? (
        <>
          <Switch
            label={SCHEDULE_ON}
            aria-label={`${SCHEDULE_ON}: ${rule.rule_id}`}
            checked={held}
            // A paused rule keeps its schedule; it is switched once the rule is enabled.
            disabled={!rule.enabled}
            onCheckedChange={(on) => onChange(on === true)}
            aria-describedby={words === null ? `${id}hint` : `${id}words ${id}hint`}
            orientation="horizontal"
            dir="start"
          />
          {words !== null && (
            <p id={`${id}words`} className="m-0 text-xs">
              {words}
            </p>
          )}
          <p id={`${id}hint`} className={STATE_LINE}>
            {SCHEDULE_HINT}
          </p>
        </>
      ) : (
        <p className="m-0">{scheduleWords(rule)}</p>
      )}
      <ScheduleState rule={rule} runsOn={runsOn} />
    </div>
  );
}

/** What a rule's last run did, in lines every viewer reads, and when the next
 *  is due while its schedule is live on a deployment that makes the runs. */
function ScheduleState({ rule, runsOn }: { rule: CopyRule; runsOn: boolean }) {
  const run = rule.last_run ?? null;
  const live = rule.enabled && rule.schedule?.live === true;
  const due = live && runsOn ? parseChTime(rule.next_due) : null;
  // A due time that is not in the future is due.
  const dueNow = due !== null && due.getTime() <= Date.now();
  if (run === null)
    return live ? (
      <p className={STATE_LINE}>
        Not run yet
        {due !== null && <>; due {dueNow ? "now" : <ListTime time={rule.next_due} quiet />}</>}
      </p>
    ) : null;
  const said = runWords(run.outcome, run.reason);
  // A run that stopped proposed nothing and counted nothing: its record holds zeros.
  const counted = run.outcome === "ran" || run.outcome === "waiting";
  return (
    <>
      <p className={STATE_LINE}>
        {/* A run by hand says so: the next scheduled run can still stop, at a restricted source. */}
        Last run{run.trigger === "manual" && " by hand"} <ListTime time={run.finished_at} quiet />
        {counted && `: ${lastRunCounts(run)}`}
      </p>
      {counted && <p className={STATE_LINE}>{undecidedWords(run)}</p>}
      {said !== null && <p className={STATE_LINE}>{said}</p>}
      {due !== null && (
        <p className={STATE_LINE}>
          {dueNow ? (
            "Next run: due now"
          ) : (
            <>
              Next run <ListTime time={rule.next_due} quiet />
            </>
          )}
        </p>
      )}
    </>
  );
}

/** Past runs, under the rules or the empty state: the records the namespace's previews and
 *  runs left. Closed when the page opens, so the page's load reads the rules alone; each
 *  opening reads. */
function PastRuns() {
  const id = useId();
  const [open, setOpen] = useState(false);
  const section = useRef<HTMLElement>(null);
  return (
    <section ref={section} className="mt-8">
      <SectionHeading
        label={PAST}
        caption={`the last ${PAST_DAYS} days`}
        level={2}
        fold={{ open, onToggle: () => setOpen((v) => !v), controls: `${id}runs` }}
      />
      <div id={`${id}runs`}>
        {open && <PastRunsList toggle={() => section.current?.querySelector("button") ?? null} />}
      </div>
    </section>
  );
}

function PastRunsList({ toggle }: { toggle: () => HTMLElement | null }) {
  const identity = useIdentity();
  const [reload, setReload] = useState(0);
  const [read, setRead] = useState<PastRead | null>(null);
  const [loading, setLoading] = useState(false);
  // The window the first page read; an older page keeps to it.
  const since = useRef("");
  const olderRead = useRef<AbortController | null>(null);
  useEffect(() => () => olderRead.current?.abort(), []);

  useAbortableEffect(
    async (signal, live) => {
      since.current = new Date(Date.now() - PAST_DAYS * 86_400_000).toISOString();
      try {
        const page = await listCopyRuleRuns(identity, { since: since.current, limit: PAST_PAGE, signal });
        if (live()) setRead({ rows: page.rows ?? [], older: page.next_cursor ?? null, error: null });
      } catch (e) {
        if (live()) setRead({ rows: [], older: null, error: e });
      }
    },
    [identity.org, identity.namespace, reload],
  );

  const older = read?.older ?? null;
  // The last page removes Load more, which held the focus: the section's heading takes it.
  const markShown = useLastPageFocus({ loading, more: older !== null, rows: () => [], fallback: toggle });

  const loadOlder = async () => {
    if (older === null || loading) return;
    const ctl = new AbortController();
    olderRead.current = ctl;
    markShown([]);
    setLoading(true);
    try {
      const page = await listCopyRuleRuns(identity, {
        since: since.current,
        limit: PAST_PAGE,
        cursor: older,
        signal: ctl.signal,
      });
      setRead((was) => was && { ...was, rows: [...was.rows, ...(page.rows ?? [])], older: page.next_cursor ?? null });
    } catch (e) {
      if (!ctl.signal.aborted) toastError("Couldn't load older runs", e, { read: true });
    } finally {
      if (!ctl.signal.aborted) setLoading(false);
    }
  };

  if (read === null) return <Loading label="Loading past runs" layout="inline" />;
  if (read.error != null)
    return (
      <ListState
        kind="error"
        things="past runs"
        error={read.error}
        onRetry={() => {
          setRead(null);
          setReload((n) => n + 1);
        }}
      />
    );
  if (read.rows.length === 0) return <p className="m-0 text-sm text-text-muted">{noPastRuns(PAST_DAYS)}</p>;
  return (
    <>
      <Table
        aria-label={PAST}
        size="sm"
        headers={PAST_HEADERS}
        rows={read.rows.map((entry, i) => {
          // A record this dashboard cannot read shows when it was made and by whom.
          const past = pastRun(parseAuditSubject(entry.subject));
          const by = pastBy(past, entry.actor ?? "");
          return {
            id: `${entry.ts}/${entry.request_id}/${i}`,
            items: [
              { label: <ListTime time={entry.ts} quiet /> },
              {
                label: past ? (
                  <>
                    <span className="break-all font-mono">{past.rule}</span>{" "}
                    <span className="text-text-muted">revision {fmtInt(past.revision)}</span>
                  </>
                ) : (
                  ""
                ),
                overflowMode: "wrap",
              },
              {
                // The owner on whose authority a run was made, and beside them the service
                // account that asked for one.
                label: by.authorizer ? (
                  <>
                    <div className="flex min-w-0 items-center">
                      <NameBadge name={by.authorizer} quiet />
                      {/* The comma closes the owner's line: the account's starts with its words. */}
                      {by.requester !== null && <span className="whitespace-pre text-text-muted">, </span>}
                    </div>
                    {by.requester !== null && (
                      <div className="mt-1 flex min-w-0 items-center text-text-muted">
                        <span className="whitespace-pre">requested by </span>
                        <NameBadge name={by.requester} quiet />
                      </div>
                    )}
                  </>
                ) : (
                  ""
                ),
              },
              { label: past ? pastKind(past) : "" },
              { label: past ? <span className="tabular">{pastProposed(past)}</span> : "" },
              {
                label: past ? <span className="tabular">{past.held === null ? WITHHELD : fmtInt(past.held)}</span> : "",
              },
              { label: past ? <span className="tabular">{fmtInt(past.failed)}</span> : "" },
            ],
          };
        })}
      />
      {older !== null && (
        <div className="mt-3">
          <BusyButton type="secondary" htmlType="button" busy={loading} onClick={() => void loadOlder()}>
            Load more
          </BusyButton>
        </div>
      )}
    </>
  );
}
