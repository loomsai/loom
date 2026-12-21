// The copy rule preview: what a run of the rule would propose, memory by memory, who can
// read a proposal and who decides it, and for the rule's owner the run itself. The preview
// is the confirmation: the Run button names how many memories it proposes. Opened by the
// Schedule switch, the same preview is the owner's consent to a schedule: under the rows
// the owner sets its interval, and the button stores it for the revision previewed and
// runs nothing. The dialog shows the keys, agents and hash prefixes the answer carries,
// and no memory text.
import { Suspense, lazy, useId, useRef, useState, type MouseEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import { Table } from "@clickhouse/click-ui/Table";
import { listCopyRules, runCopyRule, setCopyRule, type CopyRule, type CopyRuleRun } from "../api/copyRules";
import { AgentBadge } from "../components/AgentBadge";
import { Alert, Loading, Unavailable, fieldError } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import {
  DAILY_FORM,
  ONLY_PREVIEWS,
  RUN_REFUSED,
  SCHEDULE_EVERY,
  SCHEDULE_IGNORED,
  SCHEDULE_LABEL,
  SCHEDULE_ON,
  SCHEDULE_RANGE,
  SCHEDULE_UNITS,
  SCHEDULE_UNIT_MAX,
  SCHEDULE_UNIT_NAME,
  TRUNCATED,
  outcomeWords,
  previewSummary,
  proposeLabel,
  runRefusal,
  runSummary,
  runUnavailable,
  scheduleHours,
  scheduleUnavailable,
  shownOf,
  whoDecides,
  whoReads,
  type ScheduleForm,
} from "../lib/copyRules";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { isModifiedClick } from "../lib/graphLink";
import { useAbortableEffect } from "../lib/hooks";
import { useNamespaceRoleRead } from "../lib/namespaceRole";
import { oneOf } from "../lib/oneOf";
import { adminEverywhere } from "../lib/role";
import { navigationHref, useIdentity, useStore } from "../lib/state";

// Its chunk loads on the first open, as on the Memories page.
const MembersDialog = lazy(() => import("./MembersDialog").then((m) => ({ default: m.MembersDialog })));

/** The most rows one answer lists; its counts cover every memory the rule selects. */
const ROWS = 200;

const ROWS_NAME = "Memories the rule selects";

const HEADERS = [
  { label: "Key" },
  { label: "Agent", width: "160px" },
  { label: "Revision", width: "110px" },
  { label: "Outcome" },
];

/** The preview's answer, or why there is none. */
interface PreviewRead {
  answer: CopyRuleRun | null;
  error: unknown;
}

/** Why the last run wrote nothing; `again` when only a new preview leads on. */
interface Refusal {
  text: string;
  state: "warning" | "danger";
  again: boolean;
}

/** The memories an answer lists, each with what a run does with it. */
function Rows({ answer }: { answer: CopyRuleRun }) {
  const cut = shownOf(answer);
  return (
    <>
      {/* A named, focusable region: a keyboard reaches and scrolls the rows under the summary. */}
      <section
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrolling region takes focus so its rows scroll from the keyboard
        tabIndex={0}
        aria-label={ROWS_NAME}
        className="max-h-[40vh] overflow-y-auto"
      >
        <Table
          aria-label={ROWS_NAME}
          size="sm"
          headers={HEADERS}
          rows={answer.rows.map((row, i) => ({
            id: `${row.memory_id}/${i}`,
            items: [
              { label: <span className="break-all font-mono">{row.memory_key}</span>, overflowMode: "wrap" },
              {
                // Blank for a copy whose source the rule no longer selects.
                label: row.agent ? (
                  <div className="flex min-w-0">
                    <AgentBadge agent={row.agent} quiet />
                  </div>
                ) : (
                  ""
                ),
              },
              // The start of the source's content hash; the server withholds a highly
              // sensitive memory's.
              { label: <span className="font-mono">{(row.content_sha256 || "").slice(0, 8)}</span> },
              { label: outcomeWords(row.status, row.reason), overflowMode: "wrap" },
            ],
          }))}
        />
      </section>
      {cut && <p className="m-0 text-xs text-text-muted">{cut}</p>}
    </>
  );
}

export function CopyRulePreviewDialog({
  rule,
  consent = false,
  onClose,
  onRule,
}: {
  /** The rule as the page lists it: its owner and its state decide who runs it. */
  rule: CopyRule;
  /** The owner's consent to a schedule: the schedule's form is drawn under the preview, and
   *  the primary button stores what it holds for the revision previewed, in place of the
   *  run, and the dialog closes. */
  consent?: boolean;
  onClose: () => void;
  /** The rule as the server stores it now: read again for a preview after the first, or
   *  answered by the save that scheduled it. */
  onRule: (rule: CopyRule) => void;
}) {
  const identity = useIdentity();
  const subject = useStore((s) => s.whoami?.subject ?? "");
  const navigate = useStore((s) => s.navigate);
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  // An administrator, who decides the copies a run proposes, is shown the way to the queue
  // after a run; a writer decides only the session memories it wrote. A delegated token's
  // admin claim counts only where it acts as admin (`adminEverywhere`, `roleOnNamespace`).
  const decides = adminEverywhere(whoami) || roleRead.role === "admin";
  const [attempt, setAttempt] = useState(0);
  const [read, setRead] = useState<PreviewRead | null>(null);
  // The answer of a run that wrote: it takes the preview's place.
  const [ran, setRan] = useState<CopyRuleRun | null>(null);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const [busy, setBusy] = useState(false);
  const [members, setMembers] = useState(false);
  // The consent's schedule form. Held here, not under the preview, so a new preview keeps
  // what was typed.
  const [form, setForm] = useState<ScheduleForm>(DAILY_FORM);
  // An empty interval is said from the first press of the button on.
  const [checked, setChecked] = useState(false);
  const everyId = useId();
  const everyField = useRef<HTMLInputElement>(null);

  useAbortableEffect(
    async (signal, live) => {
      try {
        // A preview after the first follows a run, or a refused one: the rule's state and
        // revision may have moved, so the rule is read again and handed to the page.
        if (attempt > 0) {
          const fresh = (await listCopyRules(identity, { ruleId: rule.rule_id, signal })).rules[0];
          if (fresh && live()) onRule(fresh);
        }
        const answer = await runCopyRule(identity, { ruleId: rule.rule_id, limit: ROWS }, { signal });
        if (live()) setRead({ answer, error: null });
      } catch (e) {
        if (live()) setRead({ answer: null, error: e });
      }
    },
    [identity.org, identity.namespace, rule.rule_id, attempt],
  );

  const again = () => {
    setRead(null);
    setRan(null);
    setRefusal(null);
    setAttempt((n) => n + 1);
  };

  const answer = read?.answer ?? null;

  const run = async () => {
    if (busy || answer === null) return;
    setBusy(true);
    setRefusal(null);
    try {
      // The revision the preview answered: the owner runs the conditions they looked at.
      const result = await runCopyRule(identity, { ruleId: rule.rule_id, limit: ROWS, revision: answer.revision });
      // Only an answer that says it wrote is a run: a server one build behind ignores the
      // run's fields and previews again.
      if (result.dry_run === false) {
        setRan(result);
        // The run is now the rule's last run: the rule is read again so the page's Schedule
        // cell says so. A read that fails leaves the cell as it was, and the run stays made.
        listCopyRules(identity, { ruleId: rule.rule_id })
          .then(({ rules }) => {
            if (rules[0]) onRule(rules[0]);
          })
          .catch(() => undefined);
      } else setRefusal({ text: ONLY_PREVIEWS, state: "warning", again: false });
    } catch (e) {
      const known = runRefusal(e);
      setRefusal(
        known === null
          ? { text: humanizeError(e), state: "danger", again: false }
          : { text: RUN_REFUSED[known], state: "warning", again: known !== "busy" },
      );
    } finally {
      setBusy(false);
    }
  };

  // Null for an interval the form cannot read as 1 hour to 30 days: nothing is sent then.
  const hours = scheduleHours(form);
  // A value out of range is said as it is typed; an empty field once the button was pressed.
  const everyError = form.on && hours === null && (form.every.trim() !== "" || checked) ? SCHEDULE_RANGE : null;
  const everyErrorId = `${everyId}error`;

  const schedule = async () => {
    if (busy || answer === null) return;
    if (hours === null) {
      setChecked(true);
      everyField.current?.focus();
      return;
    }
    setBusy(true);
    setRefusal(null);
    try {
      // The rule as stored, with the consent: the interval the form holds, for the revision
      // the preview answered. A form with the schedule off stores none, and names no
      // revision: the server refuses one sent without an interval.
      const saved = await setCopyRule(identity, {
        rule_id: rule.rule_id,
        from_namespace: rule.from_namespace,
        conditions: rule.conditions,
        enabled: rule.enabled,
        schedule_hours: hours,
        ...(hours > 0 && { schedule_revision: answer.revision }),
      });
      // A server one build behind stores no schedule, and names the field it did not read.
      // It holds none to turn off either, so a form with the schedule off closes.
      if (hours > 0 && saved.ignored_args?.includes("schedule_hours")) {
        setRefusal({ text: SCHEDULE_IGNORED, state: "warning", again: false });
        return;
      }
      onRule(saved.rule);
      onClose();
    } catch (e) {
      // Who may consent, and to what, is the server's to say: its words, whole. A rule that
      // changed since the preview is previewed again before it is scheduled. A deployment
      // that does not require sign-in answers 409 too, and no preview changes that.
      const again = e instanceof ApiError && e.status === 409 && e.detail.reason !== "unverified";
      setRefusal({ text: humanizeError(e), state: "danger", again });
    } finally {
      setBusy(false);
    }
  };

  const shown = ran ?? answer;
  const summary = answer !== null && ran === null ? previewSummary(answer, identity.namespace) : null;
  const previewAgain = (
    <Button type={refusal?.again ? "primary" : "secondary"} htmlType="button" onClick={again}>
      Preview again
    </Button>
  );

  return (
    <>
      <Modal
        open
        onOpenChange={(open) => !open && !busy && onClose()}
        title="Preview copy rule"
        className="w-full max-w-[760px]"
      >
        <div className="space-y-4">
          {read === null && <Loading label="Loading preview" />}
          {read !== null && shown === null && (
            <Alert role="alert" state="danger" text={humanizeError(read.error, { read: true })} />
          )}
          {shown !== null && (
            <>
              <p className="m-0 text-sm text-text-muted">
                <span className="break-all font-mono text-text">{shown.rule_id}</span> at revision{" "}
                {fmtInt(shown.revision)}, from{" "}
                <span className="break-all font-mono text-text">{shown.from_namespace}</span>
              </p>
              {/* In place before the run writes into it, so the run's result is announced. */}
              <div role="status">{ran !== null && <p className="m-0 text-sm">{runSummary(ran)}</p>}</div>
              {summary !== null && (
                <>
                  {answer?.truncated === true && <Alert state="warning" text={TRUNCATED} />}
                  <ul className="m-0 list-none space-y-1 p-0 text-sm">
                    {summary.lines.map((line) => (
                      <li key={line}>{line}</li>
                    ))}
                  </ul>
                  {summary.reasons.length > 0 && (
                    <ul
                      aria-label="Why memories are held back"
                      className="m-0 list-none space-y-1 p-0 pl-4 text-sm text-text-muted"
                    >
                      {summary.reasons.map((reason) => (
                        <li key={reason.words} className="flex gap-2">
                          <span className="tabular">{fmtInt(reason.count)}</span>
                          <span>{reason.words}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                    <p className="m-0 text-sm">{whoReads(identity.namespace)}</p>
                    <Button type="secondary" htmlType="button" onClick={() => setMembers(true)}>
                      See who can read it
                    </Button>
                  </div>
                </>
              )}
              <p className="m-0 text-sm">
                {whoDecides(identity.namespace)}
                {ran !== null && decides && (
                  <>
                    {" "}
                    <Link
                      href={navigationHref("admin:review_queue", { tab: "proposals" })}
                      onClick={(e: MouseEvent) => {
                        if (isModifiedClick(e)) return;
                        e.preventDefault();
                        onClose();
                        navigate("admin:review_queue", { query: { tab: "proposals" } });
                      }}
                    >
                      Open the review queue
                    </Link>
                  </>
                )}
              </p>
              {shown.rows.length > 0 && <Rows answer={shown} />}
            </>
          )}
          {consent && answer !== null && (
            <div className="space-y-3">
              <Checkbox
                label={SCHEDULE_ON}
                checked={form.on}
                onCheckedChange={(on) => setForm((was) => ({ ...was, on: on === true }))}
                disabled={busy}
              />
              {form.on && (
                <fieldset className="m-0 min-w-0 space-y-3 border-0 p-0">
                  <legend className="mb-1 p-0 text-sm font-semibold">{SCHEDULE_EVERY}</legend>
                  {/* Two narrow columns: the number is at most three digits, and its
                      message wraps under it. */}
                  <div className="grid grid-cols-[8rem_10rem] items-start gap-3">
                    <NumberField
                      ref={everyField}
                      id={everyId}
                      aria-label={SCHEDULE_EVERY}
                      value={form.every}
                      onChange={(every) => setForm((was) => ({ ...was, every }))}
                      min={1}
                      max={SCHEDULE_UNIT_MAX[form.unit]}
                      step={1}
                      disabled={busy}
                      {...fieldError(everyErrorId, everyError)}
                    />
                    <Select
                      value={form.unit}
                      onSelect={(v) => {
                        const unit = oneOf(SCHEDULE_UNITS, v);
                        if (unit !== null) setForm((was) => ({ ...was, unit }));
                      }}
                      disabled={busy}
                      triggerProps={{
                        "aria-label": SCHEDULE_UNIT_NAME,
                        "aria-describedby": everyError !== null ? everyErrorId : undefined,
                      }}
                    >
                      {SCHEDULE_UNITS.map((unit) => (
                        <Select.Item key={unit} value={unit}>
                          {unit}
                        </Select.Item>
                      ))}
                    </Select>
                  </div>
                </fieldset>
              )}
            </div>
          )}
          {refusal !== null && <Alert role="alert" state={refusal.state} text={refusal.text} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Close
          </Button>
          {consent ? (
            <>
              {/* A refused preview, or a refusal only a new preview leads on from. */}
              {read !== null && (answer === null || refusal?.again) && previewAgain}
              {/* Off until the preview answers, and for a rule wider than a run covers. */}
              {!refusal?.again && (
                <Unavailable reason={answer && scheduleUnavailable(answer)}>
                  <Button
                    type="primary"
                    htmlType="button"
                    loading={busy}
                    disabled={answer === null}
                    onClick={() => void schedule()}
                  >
                    {SCHEDULE_LABEL}
                  </Button>
                </Unavailable>
              )}
            </>
          ) : answer !== null && ran === null && !refusal?.again ? (
            <Unavailable reason={runUnavailable(rule, subject, answer)}>
              <Button type="primary" htmlType="button" loading={busy} onClick={() => void run()}>
                {proposeLabel(answer.would_apply)}
              </Button>
            </Unavailable>
          ) : (
            // After a run, a refused preview, or a refusal only a new preview leads on from.
            read !== null && previewAgain
          )}
        </ModalFooter>
      </Modal>
      {members && (
        <Suspense fallback={null}>
          {/* The namespace that keeps the rule, where a proposal is written: never the source. */}
          <MembersDialog open onOpenChange={setMembers} org={identity.org} namespace={identity.namespace} />
        </Suspense>
      )}
    </>
  );
}
