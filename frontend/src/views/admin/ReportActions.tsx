import {
  lazy,
  Suspense,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type FocusEvent,
  type FormEvent,
} from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  addEvidence,
  REASON_MAX,
  REPORT_ID_MAX,
  updateReport,
  type ReportDetail,
  type ReportState,
} from "../../api/reports";
import { toast } from "../../components/Toast";
import { Alert, ChoiceGroup, fieldError, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { TARGET_ROW_UNSERVED, TARGET_UNREADABLE } from "../../lib/reportReasons";
import { reviewDecided } from "../../lib/state";
import {
  ADD_SUITE_CASE,
  CHANGED_ELSEWHERE,
  DISMISS_LEAVES_OPEN,
  OPEN_STATES,
  REFLECTION,
  REFLECTION_ID,
  WRITING,
} from "../../lib/reportWords";
import { useOpReason } from "../../lib/useOpReason";
import { RemovalActions } from "./RemovalActions";
import { ReportResolveDialog } from "./ReportResolveDialog";

// The suite picker, with the suites client, loads when an administrator presses its action.
const ReportSuiteCaseDialog = lazy(() =>
  import("./ReportSuiteCaseDialog").then((m) => ({ default: m.ReportSuiteCaseDialog })),
);

/** What an opened report offers: a maintainer's six actions, a link to another report,
 *  the start of a regression suite case, and the reporter's evidence. */
type Control =
  | "take"
  | "release"
  | "request_evidence"
  | "resolve"
  | "dismiss"
  | "reopen"
  | "link"
  | "suite_case"
  | "evidence";
/** The controls this component sends itself. Resolve opens a dialog, which sends its own;
 *  the suite case opens a picker and sends nothing to the report. */
type Sent = Exclude<Control, "resolve" | "suite_case">;
type Reasoned = "request_evidence" | "dismiss" | "reopen";
type EvidenceKind = "run" | "gap" | "reflection";

/** The maintainer's controls in the order they are drawn, each with the states it is
 *  offered in (null for every state). The server holds the rule
 *  (`server/knowledge/domain/reports.py`): this only keeps a button it would refuse out of
 *  view, and a state this build does not know is offered none of the six actions. Take is
 *  left off a taken report, where the server would write a version that changes nothing
 *  for its assignee. */
const MAINTAINER: readonly [Exclude<Control, "evidence">, readonly ReportState[] | null][] = [
  ["take", ["open", "needs_evidence"]],
  ["release", ["taken"]],
  ["request_evidence", OPEN_STATES],
  ["resolve", OPEN_STATES],
  ["dismiss", OPEN_STATES],
  ["reopen", ["resolved", "dismissed"]],
  ["link", null],
  ["suite_case", null],
];

const LABEL: Record<Control, string> = {
  take: "Take",
  release: "Release",
  request_evidence: "Ask for evidence",
  resolve: "Resolve",
  dismiss: "Dismiss",
  reopen: "Reopen",
  link: "Link a related report",
  suite_case: ADD_SUITE_CASE,
  evidence: "Add evidence",
};

const DONE: Record<Sent, string> = {
  take: "Taken",
  release: "Released",
  request_evidence: "Evidence requested",
  dismiss: "Dismissed",
  reopen: "Reopened",
  link: "Linked",
  evidence: "Evidence added",
};

/** What a refusal starts with; the server's words follow. */
const REFUSED: Record<Sent, string> = {
  take: "Couldn't take this report:",
  release: "Couldn't release this report:",
  request_evidence: "Couldn't ask for evidence:",
  dismiss: "Couldn't dismiss this report:",
  reopen: "Couldn't reopen this report:",
  link: "Couldn't link the report:",
  evidence: "Couldn't add the evidence:",
};

const REASON_LABEL: Record<Reasoned, string> = {
  dismiss: "Why is this dismissed?",
  request_evidence: "What evidence is needed?",
  reopen: "Why is this reopened?",
};

/** The send button of each form, named apart from the control that opens the form. */
const SEND: Record<Reasoned | "link" | "evidence", string> = {
  dismiss: "Dismiss report",
  request_evidence: "Send request",
  reopen: "Reopen report",
  link: "Link report",
  evidence: "Send evidence",
};

/** The server's rule for the id of an evidence reference. */
const EVIDENCE_ID = /^[A-Za-z0-9._:-]{1,128}$/;
const EVIDENCE_ID_WORDS = "An id is 1 to 128 letters, digits, '.', '_', ':' or '-'.";
const EVIDENCE_KINDS = [
  { value: "run", label: "Run" },
  { value: "gap", label: "Knowledge gap" },
  { value: "reflection", label: REFLECTION },
] as const;
const EVIDENCE_ID_LABEL: Record<EvidenceKind, string> = { run: "Run id", gap: "Gap id", reflection: REFLECTION_ID };

const GONE_REASON = "The reason will not be shown while the item is gone.";

const isReasoned = (control: Control): control is Reasoned => control in REASON_LABEL;

/** The controls a removal request keeps: what settles one is `RemovalActions`'. A request
 *  asks for nothing a reporter's evidence or a suite case adds to. */
const REMOVAL_KEEPS: readonly Control[] = ["take", "release", "reopen", "link"];

/** The reference of one piece of evidence, or null for an id the server would refuse. A
 *  pasted reference of the chosen kind loses its prefix once, so it is not doubled. */
function evidenceReference(kind: EvidenceKind, typed: string): string | null {
  const text = typed.trim();
  const id = text.startsWith(`${kind}:`) ? text.slice(kind.length + 1) : text;
  return EVIDENCE_ID.test(id) ? `${kind}:${id}` : null;
}

export interface ReportActionsProps {
  org: string;
  namespace: string;
  /** The report as the dialog read it. */
  report: ReportDetail;
  /** A correction the dialog lists on this report is open: dismissing or resolving the
   *  report leaves it so, which the two forms say. */
  correctionOpen: boolean;
  /** The report on screen may be out of date, after a write or a refusal that says so:
   *  read it again, and the list behind it. Settles when the report's read does. */
  onChanged: () => Promise<void>;
}

/**
 * The acts on one opened report: a row of buttons and at most one open form. An
 * administrator takes, releases, asks for evidence on, resolves, dismisses and reopens the
 * report and links another to it; its reporter adds evidence while the report is open,
 * taken or waiting for evidence.
 * Resolve opens its own dialog (`ReportResolveDialog`), which reads the reported item and
 * sends the resolve. It is unavailable, with the reason, for a report whose item the caller
 * cannot read and for a memory report whose row the server does not name.
 * Add a suite case, offered in every state, opens a picker (`ReportSuiteCaseDialog`) that
 * lists the namespace's regression suites and opens the chosen suite's page with a new case
 * that names this report. It writes nothing to the report and never reads it again.
 *
 * The server holds every rule. A button is in view for what the report's state allows, and
 * the reporter's for a report the server says the caller filed (`filed_by_me`): no name is
 * compared here. A control the caller's role cannot use stays in view with its reason.
 * Every update names the version that was read, so a report another person changed is read
 * again and shown, never written over. One write runs at a time, with the other buttons
 * in view and unavailable so the keyboard keeps its place; nothing is sent again without a
 * press; and a refusal is one alert under the form, the act that was refused and then the
 * server's words. A form stays open with what was typed for as long as the report offers
 * its action: through a refusal, and through another control's write.
 *
 * The report on screen is always one the server answered: after a write it is read again,
 * and nothing is drawn ahead of that read. It is also read again after a refusal that may
 * mean it is out of date: a version conflict, a report that was not found, and an evidence
 * call refused as invalid (422), which names no version, so only a read shows whether the
 * report is still open. Any other refusal reads nothing again: the next update
 * still names the version on screen, so a change made meanwhile is refused and shown, not
 * written over, and the report is read again once the next evidence call succeeds or is
 * refused as invalid. An answer that comes after the dialog left the report shows nothing.
 */
export function ReportActions({ org, namespace, report, correctionOpen, onChanged }: ReportActionsProps) {
  const updateReason = useOpReason("knowledge.reports.update", namespace);
  const evidenceReason = useOpReason("knowledge.reports.evidence", namespace);
  // The picker's read is the suites list, which takes its own role.
  const suitesReason = useOpReason("knowledge.suites.list", namespace);
  const [form, setForm] = useState<Exclude<Sent, "take" | "release"> | null>(null);
  const [resolving, setResolving] = useState(false);
  const [picking, setPicking] = useState(false);
  const [text, setText] = useState("");
  const [kind, setKind] = useState<EvidenceKind>("run");
  const [invalid, setInvalid] = useState(false);
  const [line, setLine] = useState<string | null>(null);
  // The control whose write, or the read after it, is running: for Resolve, the read after
  // its dialog's write.
  const [sending, setSending] = useState<Control | null>(null);
  // Set before the first render that shows `sending`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  const mounted = useMounted();
  const group = useRef<HTMLFieldSetElement>(null);
  // The control or form the keyboard was last in, while it is inside this component.
  const held = useRef<string | null>(null);
  const formId = useId();
  const hintId = useId();
  const errorId = useId();

  const state = report.state;
  const removal = report.kind === "remove";
  const maintainer = MAINTAINER.filter(([, states]) => states === null || states.includes(state))
    .map(([c]) => c)
    .filter((c) => !removal || REMOVAL_KEEPS.includes(c));
  // The reporter is whom the server says, and only while the report still waits on someone.
  const reporter = !removal && OPEN_STATES.includes(state) && report.filed_by_me === true;
  const offered: Control[] = reporter ? [...maintainer, "evidence"] : maintainer;
  // A form whose action the report no longer offers is closed, with its text.
  const open = form !== null && offered.includes(form) ? form : null;
  useEffect(() => {
    if (form !== null && open === null) {
      setForm(null);
      setText("");
    }
  }, [form, open]);
  // Why no revision of the reported item can be named, so Resolve is unavailable. A memory
  // report that is readable and carries no agent comes from a server one release behind.
  const unresolvable =
    report.target_readable === false
      ? TARGET_UNREADABLE
      : report.target_kind === "memory" && !report.target_agent
        ? TARGET_ROW_UNSERVED
        : null;
  // The dialog stays over a report read again while that report still offers Resolve. One
  // that stopped offering it changed under the dialog: the dialog closes and the row says so.
  const resolveOpen = resolving && maintainer.includes("resolve") && unresolvable === null;
  useEffect(() => {
    if (resolving && !resolveOpen) {
      held.current = "resolve";
      setResolving(false);
      setLine(CHANGED_ELSEWHERE);
    }
  }, [resolving, resolveOpen]);
  /** Close the resolve dialog. The row holds the focus for the button that opened it: the
   *  read after a resolve can take that button away before the dialog has handed the focus
   *  back, and the row then takes it. */
  const closeResolve = () => {
    held.current = "resolve";
    setResolving(false);
  };
  /** The read after the dialog's write, with the row locked as after a write of its own. */
  const readAfterResolve = async () => {
    inFlight.current = true;
    setSending("resolve");
    try {
      await onChanged();
    } finally {
      inFlight.current = false;
      setSending(null);
    }
  };

  // The field of a form that opened takes the focus.
  useEffect(() => {
    if (open)
      group.current?.querySelector<HTMLElement>("[data-form] textarea, [data-form] input[type='text']")?.focus();
  }, [open]);
  // A control or a form that left while it held the focus hands it on: a form to the
  // control that opened it, a control that is gone to the row.
  useLayoutEffect(() => {
    const row = group.current;
    if (!row || held.current === null) return;
    if (document.activeElement && document.activeElement !== document.body) return;
    (row.querySelector<HTMLElement>(`button[data-control="${held.current}"]`) ?? row).focus();
  });
  // The resolve dialog is drawn outside the group, and React still passes its focus events
  // through here: they are the dialog's, and say nothing of where the focus is in the row.
  const noteFocus = (e: FocusEvent<HTMLElement>) => {
    if (!e.currentTarget.contains(e.target)) return;
    const at = e.target.closest<HTMLElement>("[data-control], [data-form]");
    held.current = at?.dataset.control ?? at?.dataset.form ?? "";
  };
  const noteBlur = (e: FocusEvent<HTMLElement>) => {
    if (!e.currentTarget.contains(e.target)) return;
    // Focus that went elsewhere is not handed back; focus that went nowhere may be a
    // control that was removed.
    if (e.relatedTarget instanceof Node && !e.currentTarget.contains(e.relatedTarget)) held.current = null;
  };

  const show = (control: Exclude<Sent, "take" | "release">) => {
    setForm(open === control ? null : control);
    setText("");
    setInvalid(false);
    setLine(null);
  };

  const send = async (control: Sent) => {
    if (inFlight.current) return;
    const scope = { org, namespace };
    const typed = text.trim();
    let write: () => Promise<unknown>;
    if (control === "evidence") {
      if (!typed) return;
      const reference = evidenceReference(kind, typed);
      if (reference === null) return void setInvalid(true);
      write = () => addEvidence(scope, report.report_id, [reference]);
    } else {
      if (control !== "take" && control !== "release" && !typed) return;
      const change =
        control === "link"
          ? { related: [typed] }
          : isReasoned(control)
            ? { action: control, reason: typed }
            : { action: control };
      write = () => updateReport(scope, report.report_id, { ...change, expected_version: report.version });
    }
    inFlight.current = true;
    setSending(control);
    setLine(null);
    try {
      await write();
      reviewDecided();
      // Another control's form stays: the report may still offer its action.
      if (control === open) {
        setForm(null);
        setText("");
      }
      // Said only on the report it is about: the dialog may have left it meanwhile.
      if (mounted.current) toast(DONE[control], "ok");
      await onChanged();
    } catch (e) {
      const status = e instanceof ApiError ? e.status : 0;
      // The report is at another version: it is read again and shown, and nothing is resent.
      if (e instanceof ApiError && status === 409 && e.code === "PRECONDITION_FAILED") {
        setLine(CHANGED_ELSEWHERE);
        await onChanged();
      } else {
        setLine(`${REFUSED[control]} ${errorLine(e)}`);
        // A report that was not found, which the read says in the dialog's own way; and
        // evidence refused as invalid (422), a call with no version: the report may no
        // longer be open.
        if (status === 404 || (control === "evidence" && status === 422)) await onChanged();
      }
    } finally {
      inFlight.current = false;
      setSending(null);
    }
  };

  const locked = sending !== null;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (open) void send(open);
  };
  const reasonOf = (control: Control) => (control === "evidence" ? evidenceReason : updateReason);
  const onType = (value: string) => {
    setText(value);
    setInvalid(false);
  };

  return (
    // biome-ignore lint/a11y/noNoninteractiveElementInteractions: the group only notes where the focus is, to hand it on; it takes no press and no key
    <fieldset
      ref={group}
      aria-label="Report actions"
      tabIndex={-1}
      className="m-0 min-w-0 space-y-3 border-0 p-0"
      onFocus={noteFocus}
      onBlur={noteBlur}
    >
      <div className="flex flex-wrap gap-2">
        {offered.map((control) =>
          control === "take" || control === "release" ? (
            <Unavailable key={control} reason={reasonOf(control) ?? (locked && sending !== control ? WRITING : null)}>
              <BusyButton
                type="secondary"
                htmlType="button"
                data-control={control}
                busy={sending === control}
                onClick={() => void send(control)}
              >
                {LABEL[control]}
              </BusyButton>
            </Unavailable>
          ) : control === "resolve" ? (
            <Unavailable key={control} reason={updateReason ?? unresolvable ?? (locked ? WRITING : null)}>
              <Button
                type="secondary"
                htmlType="button"
                data-control={control}
                aria-haspopup="dialog"
                onClick={() => {
                  setLine(null);
                  setResolving(true);
                }}
              >
                {LABEL[control]}
              </Button>
            </Unavailable>
          ) : control === "suite_case" ? (
            <Unavailable key={control} reason={suitesReason ?? (locked ? WRITING : null)}>
              <Button
                type="secondary"
                htmlType="button"
                data-control={control}
                aria-haspopup="dialog"
                onClick={() => setPicking(true)}
              >
                {LABEL[control]}
              </Button>
            </Unavailable>
          ) : (
            <Unavailable key={control} reason={reasonOf(control) ?? (locked ? WRITING : null)}>
              <Button
                type="secondary"
                htmlType="button"
                data-control={control}
                aria-expanded={open === control}
                aria-controls={open === control ? formId : undefined}
                onClick={() => show(control)}
              >
                {LABEL[control]}
              </Button>
            </Unavailable>
          ),
        )}
      </div>
      {open && (
        <form id={formId} data-form={open} className="space-y-3" onSubmit={submit} noValidate>
          {open === "evidence" && updateReason === null && (
            <ChoiceGroup
              label="Reference"
              value={kind}
              onChange={(next) => {
                setKind(next);
                setInvalid(false);
              }}
              options={EVIDENCE_KINDS}
              disabled={locked}
              inline
            />
          )}
          {/* In view when the form opens, so a status and no alert. */}
          {open === "dismiss" && correctionOpen && <Alert role="status" state="warning" text={DISMISS_LEAVES_OPEN} />}
          {isReasoned(open) ? (
            <div>
              <TextAreaField
                label={REASON_LABEL[open]}
                value={text}
                onChange={onType}
                readOnly={locked}
                maxLength={REASON_MAX}
                rows={3}
                aria-describedby={open === "dismiss" && report.target_readable === false ? hintId : undefined}
              />
              {open === "dismiss" && report.target_readable === false && (
                <p id={hintId} className="m-0 mt-1 text-xs text-text-muted">
                  {GONE_REASON}
                </p>
              )}
            </div>
          ) : open === "link" ? (
            <TextField
              type="text"
              label="Report id"
              value={text}
              onChange={onType}
              readOnly={locked}
              maxLength={REPORT_ID_MAX}
              autoComplete="off"
              spellCheck={false}
            />
          ) : (
            <div>
              <TextField
                type="text"
                label={EVIDENCE_ID_LABEL[kind]}
                value={text}
                onChange={onType}
                readOnly={locked}
                autoComplete="off"
                spellCheck={false}
                {...fieldError(errorId, invalid ? EVIDENCE_ID_WORDS : null)}
                aria-describedby={invalid ? `${errorId} ${hintId}` : hintId}
              />
              <p id={hintId} className="m-0 mt-1 text-xs text-text-muted">
                Enter the id with or without the {kind}: prefix.
              </p>
            </div>
          )}
          <div className="flex flex-wrap justify-end gap-2">
            <Unavailable reason={locked ? WRITING : null}>
              <Button type="secondary" htmlType="button" onClick={() => show(open)}>
                Cancel
              </Button>
            </Unavailable>
            <Unavailable reason={locked && sending !== open ? WRITING : null}>
              <BusyButton
                type={open === "dismiss" ? "danger" : "primary"}
                htmlType="submit"
                busy={sending === open}
                disabled={!text.trim()}
              >
                {SEND[open]}
              </BusyButton>
            </Unavailable>
          </div>
        </form>
      )}
      {line && <Alert role="alert" state="danger" text={line} />}
      {/* What settles a removal request, to an administrator while it waits. */}
      {removal && updateReason === null && OPEN_STATES.includes(state) && (
        <RemovalActions org={org} namespace={namespace} report={report} onChanged={onChanged} />
      )}
      {resolveOpen && (
        <ReportResolveDialog
          org={org}
          namespace={namespace}
          report={report}
          correctionOpen={correctionOpen}
          onChanged={readAfterResolve}
          onClose={closeResolve}
        />
      )}
      {picking && (
        <Suspense fallback={null}>
          <ReportSuiteCaseDialog
            org={org}
            namespace={namespace}
            reportId={report.report_id}
            onClose={() => setPicking(false)}
          />
        </Suspense>
      )}
    </fieldset>
  );
}
