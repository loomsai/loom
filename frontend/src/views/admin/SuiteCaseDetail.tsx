// A suite case opened in place: the toggle that opens a row and what the open row adds.
// The Suite checks of a proposal's review, a past revision of a suite and the draft cases
// open a case to its text this way.
import { useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import type { SuiteCase } from "../../api/suites";

/** The ids of the cases whose rows are open, and what opens or closes one. */
export function useOpenCases(): [ReadonlySet<string>, (id: string) => void] {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const toggle = (id: string) =>
    setOpen((was) => {
      const next = new Set(was);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  return [open, toggle];
}

/** A case's id as the button that opens its row. `panel` is the id of what the open row
 *  adds, and `data-case` is how the list finds the toggle of a row. */
export function CaseToggle({
  caseId,
  open,
  panel,
  onToggle,
}: {
  caseId: string;
  open: boolean;
  panel: string;
  onToggle: (id: string) => void;
}) {
  return (
    <button
      type="button"
      data-case={caseId}
      aria-expanded={open}
      aria-controls={open ? panel : undefined}
      onClick={() => onToggle(caseId)}
      className="flex min-h-6 min-w-0 cursor-pointer items-center gap-1 text-left font-mono text-xs text-text underline-offset-2 hover:underline pointer-coarse:min-h-11"
    >
      <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" className="shrink-0" />
      <span className="min-w-0 break-all">{caseId}</span>
    </button>
  );
}

/** What an open row adds under its prompt: the expected behaviour or rubric and the
 *  withdrawn statement. */
export function CaseDetail({ id, suiteCase: c }: { id: string; suiteCase: SuiteCase }) {
  return (
    <div id={id} className="mt-2 space-y-2">
      {c.expectation && <CaseField label="Expected behaviour or rubric">{c.expectation}</CaseField>}
      {c.withdrawn && <CaseField label="Withdrawn statement">{c.withdrawn}</CaseField>}
      {!c.expectation && !c.withdrawn && (
        <p className="m-0 text-xs text-text-muted">Nothing more is stored for this case.</p>
      )}
    </div>
  );
}

export function CaseField({ label, children }: { label: string; children: string }) {
  return (
    <div>
      <div className="text-xs text-text-muted">{label}</div>
      <p className="m-0 whitespace-pre-wrap text-sm wrap-anywhere">{children}</p>
    </div>
  );
}
