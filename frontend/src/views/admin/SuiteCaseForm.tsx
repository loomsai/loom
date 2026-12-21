// One case of a regression suite as a form: the fields the New suite dialog and the case
// dialog share, and the case dialog. A case no revision holds yet names the runs and the
// reports it came from; a published case and a draft list the origin the server served.
// What a case may not hold is checked by `caseErrors`; every other refusal is the
// server's at Publish.
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { SuiteCase, SuiteCaseKind, SuiteOrigin } from "../../api/suites";
import { confirmAction } from "../../components/ConfirmDialog";
import { IconButton } from "../../components/IconButton";
import { PageLink } from "../../components/PageLink";
import { ChoiceGroup, described, fieldError, Unavailable } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import type { View } from "../../lib/state";
import { caseErrors, LIMITS, originIdError, sameCase, sameOrigin, type CaseErrors } from "../../lib/suiteChanges";
import { KINDS } from "../../lib/suiteCaseWords";
import { useSuitesScope } from "../../lib/suitesPlace";
import { Evidence } from "./SuiteCaseDetail";
import {
  ADD_ANOTHER,
  CAME_FROM,
  CAME_FROM_HINT,
  entryLabel,
  ORIGIN_ID_LABEL,
  ORIGIN_KINDS,
  removeEntry,
  tooManyOrigins,
} from "../../lib/suiteWords";

const KIND_HINTS: Record<SuiteCaseKind, string> = {
  expect: "The answer must show the expected behaviour.",
  decline: "The agent must decline.",
  must_not_state: "The answer must not make the withdrawn statement.",
};
const KIND_OPTIONS = KINDS.map(([value, label]) => ({ value, label, hint: KIND_HINTS[value] }));

/** A case as its form starts: no text, and no run or report named yet. */
export const NEW_CASE: SuiteCase = {
  case_id: "",
  kind: "expect",
  prompt: "",
  expectation: "",
  withdrawn: "",
  origin: [],
};

/** The case as it is checked and sent: the id without the spaces around it, no withdrawn
 *  statement on a kind that takes none (its field is not shown), and each run and each
 *  report of its origin once, as the server stores them. */
export const finished = (c: SuiteCase): SuiteCase => ({
  ...c,
  case_id: c.case_id.trim(),
  withdrawn: c.kind === "must_not_state" ? c.withdrawn : "",
  origin: c.origin.filter((o, i) => c.origin.findIndex((first) => sameOrigin([first], [o])) === i),
});

/** Asked before a dialog drops text typed into it (Escape, a click beside it, Close, or
 *  leaving the page): true to drop it. `where` follows "What you typed". */
export const discardTyped = (where: string) =>
  confirmAction({
    title: "Discard changes?",
    message: `What you typed ${where} is not saved.`,
    confirmLabel: "Discard",
    cancelLabel: "Keep editing",
    danger: true,
  });

export function CaseFields({
  value,
  onChange,
  errors,
  idFixed,
}: {
  value: SuiteCase;
  onChange: (next: SuiteCase) => void;
  errors: CaseErrors;
  /** Why the id cannot be changed: a published revision holds the case and a result names
   *  it by this id, or the case is a draft, which the server holds under this id. */
  idFixed: false | "published" | "draft";
}) {
  const id = useId();
  const set = (patch: Partial<SuiteCase>) => onChange({ ...value, ...patch });
  const idHint = {
    published: "The id of a published case cannot be changed: a result names its case by it.",
    draft: "The id of a draft case cannot be changed: the server keeps the runs it was drafted from under it.",
  };
  return (
    <div className="space-y-4">
      <div>
        <TextField
          id={`${id}id`}
          label="Case id"
          value={value.case_id}
          onChange={(v) => set({ case_id: v })}
          readOnly={idFixed !== false}
          {...described(`${id}id-hint`, fieldError(`${id}id-error`, errors.case_id))}
        />
        <p id={`${id}id-hint`} className="mt-1 text-xs text-text-muted">
          {idFixed
            ? idHint[idFixed]
            : "Letters, digits, _ . : and -. The id cannot be changed once the case is published."}
        </p>
      </div>
      <ChoiceGroup label="Kind" value={value.kind} onChange={(kind) => set({ kind })} options={KIND_OPTIONS} />
      <TextAreaField
        id={`${id}prompt`}
        label="Prompt"
        value={value.prompt}
        onChange={(v) => set({ prompt: v })}
        rows={3}
        {...fieldError(`${id}prompt-error`, errors.prompt)}
      />
      <TextAreaField
        id={`${id}expectation`}
        label={value.kind === "expect" ? "Expected behaviour or rubric" : "Expected behaviour or rubric (optional)"}
        value={value.expectation}
        onChange={(v) => set({ expectation: v })}
        rows={3}
        {...fieldError(`${id}expectation-error`, errors.expectation)}
      />
      {value.kind === "must_not_state" && (
        <TextAreaField
          id={`${id}withdrawn`}
          label="Withdrawn statement"
          value={value.withdrawn}
          onChange={(v) => set({ withdrawn: v })}
          rows={2}
          {...fieldError(`${id}withdrawn-error`, errors.withdrawn)}
        />
      )}
      {/* The server sets a case's origin when its id is first published and keeps a
          draft's: only a case no revision holds yet names where it came from. */}
      {idFixed === false ? (
        <OriginFields
          origin={value.origin}
          onChange={(origin) => set({ origin })}
          checked={errors.origin !== undefined}
        />
      ) : (
        <Origins origin={value.origin} />
      )}
    </div>
  );
}

type OriginKind = (typeof ORIGIN_KINDS)[number]["value"];

/** One row of the group: a run or a report, by the id typed. */
interface OriginRow {
  /** Names the row across renders: a removed row takes no other row's text. */
  key: number;
  kind: OriginKind;
  id: string;
}

/** The group that names where a new case came from: one row a run or a report, each by
 *  its id in the namespace the page reads. `onChange` gets one entry for each row that
 *  holds an id, in row order, in the shape a read serves; an empty row is no entry.
 *  `checked` shows each row what its id is refused for. No id is read from the server:
 *  it stores an entry as sent and serves it only to a caller who can read its run or its
 *  report. */
function OriginFields({
  origin,
  onChange,
  checked,
}: {
  /** The entries the form opened with: one row each, or one empty row for none. */
  origin: readonly SuiteOrigin[];
  onChange: (origin: SuiteOrigin[]) => void;
  checked: boolean;
}) {
  const id = useId();
  const { namespace } = useSuitesScope();
  const group = useRef<HTMLFieldSetElement>(null);
  const keys = useRef(0);
  const blank = (): OriginRow => ({ key: keys.current++, kind: "run", id: "" });
  const [rows, setRows] = useState<OriginRow[]>(() =>
    origin.length === 0
      ? [blank()]
      : origin.map((o) => ({ key: keys.current++, kind: o.report_id ? "report" : "run", id: o.report_id || o.run_id })),
  );
  // What takes the focus once the rows are drawn again: the row that was added, by its
  // key, or Add another after a row left.
  const focus = useRef<number | "add" | null>(null);
  useEffect(() => {
    const to = focus.current;
    focus.current = null;
    if (to === null) return;
    const target = to === "add" ? "[data-origin-add]" : `[data-origin-row="${to}"] [role="radio"][aria-checked="true"]`;
    group.current?.querySelector<HTMLElement>(target)?.focus();
  });
  const change = (next: OriginRow[]) => {
    setRows(next);
    onChange(
      next.flatMap((row) => {
        const typed = row.id.trim();
        if (!typed) return [];
        return [
          row.kind === "run"
            ? { namespace, run_id: typed, report_id: "" }
            : { namespace, run_id: "", report_id: typed },
        ];
      }),
    );
  };
  const patch = (key: number, part: Partial<OriginRow>) =>
    change(rows.map((row) => (row.key === key ? { ...row, ...part } : row)));
  return (
    <fieldset ref={group} aria-describedby={`${id}hint`} className="m-0 min-w-0 border-0 p-0">
      <legend className="p-0 text-sm font-semibold">{CAME_FROM}</legend>
      <p id={`${id}hint`} className="m-0 mt-1 text-xs text-text-muted">
        {CAME_FROM_HINT}
      </p>
      <div className="mt-2 flex flex-col gap-4">
        {rows.map((row, i) => (
          <fieldset
            key={row.key}
            aria-label={entryLabel(i + 1)}
            data-origin-row={row.key}
            className="m-0 flex min-w-0 flex-wrap items-end gap-x-4 gap-y-2 border-0 p-0"
          >
            <ChoiceGroup
              label={entryLabel(i + 1)}
              value={row.kind}
              onChange={(kind) => patch(row.key, { kind })}
              options={ORIGIN_KINDS}
              inline
            />
            <div className="min-w-40 flex-1">
              <TextField
                label={ORIGIN_ID_LABEL[row.kind]}
                value={row.id}
                onChange={(typed) => patch(row.key, { id: typed })}
                autoComplete="off"
                spellCheck={false}
                {...fieldError(
                  `${id}error${row.key}`,
                  checked && row.id.trim() ? originIdError(row.kind, row.id.trim()) : undefined,
                )}
              />
            </div>
            <IconButton
              icon="cross"
              label={removeEntry(i + 1)}
              onClick={() => {
                focus.current = "add";
                const rest = rows.filter((r) => r.key !== row.key);
                change(rest.length > 0 ? rest : [blank()]);
              }}
            />
          </fieldset>
        ))}
      </div>
      <div className="mt-3">
        <Unavailable reason={rows.length >= LIMITS.origins ? tooManyOrigins(LIMITS.origins) : null}>
          <Button
            type="secondary"
            htmlType="button"
            data-origin-add=""
            onClick={() => {
              const added = blank();
              focus.current = added.key;
              change([...rows, added]);
            }}
          >
            {ADD_ANOTHER}
          </Button>
        </Unavailable>
      </div>
    </fieldset>
  );
}

/** The runs and the reports a case was written from, the runs first: each id is the link
 *  to its run on the Runs page or to its report in the Review queue's Reports tab, in the
 *  entry's namespace, which is named beside an entry of another one than the page reads.
 *  A kind with no entry has no list. The server serves an entry only to a caller who can
 *  read its run or its report; an entry typed in the page is listed here once the case is
 *  published and read again. */
export function Origins({ origin }: { origin: SuiteCase["origin"] }) {
  const home = useSuitesScope().namespace;
  const runs: OriginEntry[] = origin.flatMap((o) =>
    o.run_id ? [{ id: o.run_id, namespace: o.namespace, view: "runs", query: { run: o.run_id } }] : [],
  );
  const reports: OriginEntry[] = origin.flatMap((o) =>
    o.report_id
      ? [
          {
            id: o.report_id,
            namespace: o.namespace,
            view: "admin:review_queue",
            query: { tab: "reports", report: o.report_id },
          },
        ]
      : [],
  );
  const lists: Array<[string, OriginEntry[]]> = [
    ["Origin runs", runs],
    ["Origin reports", reports],
  ];
  return (
    <>
      {lists
        .filter(([, entries]) => entries.length > 0)
        .map(([label, entries]) => (
          <div key={label}>
            <div className="text-xs text-text-muted">{label}</div>
            <ul aria-label={label} className="m-0 list-none p-0 text-xs">
              {entries.map((entry) => (
                <li
                  key={`${entry.namespace}/${entry.id}`}
                  className="flex flex-wrap items-baseline gap-x-2 wrap-anywhere"
                >
                  <PageLink view={entry.view} query={entry.query} namespace={entry.namespace}>
                    {entry.id}
                  </PageLink>
                  {entry.namespace !== home && <span className="font-mono text-text-muted">{entry.namespace}</span>}
                </li>
              ))}
            </ul>
          </div>
        ))}
    </>
  );
}

/** One origin entry as the page that opens it. */
interface OriginEntry {
  id: string;
  namespace: string;
  view: View;
  query: Record<string, string>;
}

/** The case dialog: a case being added (`suiteCase` null) or edited. Saving records an
 *  unpublished change; nothing is sent before Publish. */
export function SuiteCaseForm({
  suiteCase,
  origin,
  published,
  drafted = false,
  others,
  onSave,
  onClose,
  onDrafting,
}: {
  suiteCase: SuiteCase | null;
  /** The entries a case being added starts with: the report an opened report handed over. */
  origin?: SuiteCase["origin"];
  /** A published revision holds the case, so its id is fixed. */
  published: boolean;
  /** The case is a draft added to the suite: its id is the draft's, and fixed. */
  drafted?: boolean;
  /** The ids of the suite's other cases. */
  others: readonly string[];
  onSave: (next: SuiteCase) => void;
  onClose: () => void;
  /** Whether the form holds typed text that is not saved: the page then asks before it
   *  is left. */
  onDrafting: (drafting: boolean) => void;
}) {
  const opened = suiteCase ?? (origin ? { ...NEW_CASE, origin } : NEW_CASE);
  const [draft, setDraft] = useState<SuiteCase>(opened);
  // Errors show from the first Save on, not while the first value is being typed.
  const [checked, setChecked] = useState(false);
  const next = finished(draft);
  const idFixed = published ? "published" : drafted && "draft";
  // The origin is checked where the form has rows for it: a case whose id is fixed lists
  // the origin it was served, which the server keeps and the form cannot change.
  const errors = caseErrors(next, others, { originTyped: idFixed === false });
  // An entry is typed text too: a form that holds only one asks before it is closed.
  const typed =
    draft.case_id !== opened.case_id || !sameCase(draft, opened) || !sameOrigin(draft.origin, opened.origin);
  useEffect(() => {
    onDrafting(typed);
    return () => onDrafting(false);
  }, [typed, onDrafting]);
  // Escape, a click beside the dialog and Close ask before typed text is dropped. Cancel
  // says so itself.
  const dismiss = async () => {
    if (!typed || (await discardTyped("in this case"))) onClose();
  };
  return (
    <Modal
      open
      onOpenChange={(open) => !open && void dismiss()}
      title={suiteCase ? `Edit case ${suiteCase.case_id}` : "Add case"}
      className="w-full max-w-[640px]"
    >
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          setChecked(true);
          if (Object.keys(errors).length === 0) onSave(next);
        }}
      >
        <CaseFields value={draft} onChange={setDraft} errors={checked ? errors : {}} idFixed={idFixed} />
        {/* A published case keeps the pins it was served with; a draft and a new case have none. */}
        {published && (
          <div className="mt-4">
            <Evidence pins={suiteCase?.pins} />
          </div>
        )}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit">
            {suiteCase ? "Save case" : "Add case"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
