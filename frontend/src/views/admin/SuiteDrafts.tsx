// The Draft cases of a regression suite: the cases agents filed for it that no revision
// holds. Details opens a draft to its whole prompt, its expected behaviour and its
// withdrawn statement. Add to suite makes a draft an unpublished added case, which goes
// out with Publish under the draft's id. Dismiss removes one draft, or the ticked ones in
// one call, for good.
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Table } from "@clickhouse/click-ui/Table";
import { dismissDrafts, type SuiteDraft } from "../../api/suites";
import { NameBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { Alert, ListTime, SectionHeading, Unavailable } from "../../components/ui";
import { RowMenu } from "../../components/ui/RowMenu";
import { errorLine } from "../../lib/errorWords";
import { writeWarning } from "../../lib/errors";
import { isOpAbsent } from "../../lib/opAbsent";
import { kindLabel } from "../../lib/suiteCaseWords";
import { useSuitesScope } from "../../lib/suitesPlace";
import {
  DETAILS,
  detailsOf,
  DISMISS_SELECTED,
  DISMISS_WARNING,
  dismissTitle,
  draftsDismissed,
  draftsPartlyDismissed,
  MAX_DISMISSED,
  NOTHING_DISMISSED,
  SELECT_ALL,
  selectDraft,
  selectedCount,
  TOO_MANY_SELECTED,
} from "../../lib/suiteWords";
import { useRowSelection } from "../../lib/useRowSelection";
import { NOT_SERVED } from "./NewSuiteDialog";
import { CaseDetail, useOpenCases } from "./SuiteCaseDetail";
import { Origins } from "./SuiteCaseForm";

const HEADERS = [
  { label: <span className="sr-only">Select</span>, width: "40px" },
  { label: "Prompt" },
  { label: "Kind", width: "150px" },
  { label: "Drafted", width: "170px" },
  { label: <span className="sr-only">Actions</span>, width: "190px" },
];

export function SuiteDrafts({
  suite,
  drafts,
  onAdd,
  onDismissed,
}: {
  suite: string;
  /** The suite's pending drafts that are not among the unpublished changes. */
  drafts: SuiteDraft[];
  /** The draft becomes an unpublished added case. */
  onAdd: (draft: SuiteDraft) => void;
  /** The server no longer holds these drafts as pending. */
  onDismissed: (caseIds: string[]) => void;
}) {
  const scope = useSuitesScope();
  const heading = useId();
  const [busy, setBusy] = useState(false);
  // Why the last dismissal dismissed nothing, or may not have.
  const [failure, setFailure] = useState<string | null>(null);
  const [open, toggleOpen] = useOpenCases();
  const ids = drafts.map((d) => d.case_id);
  const selection = useRowSelection(ids);
  const ticked = ids.filter((id) => selection.selected.has(id));

  const dismiss = async (caseIds: string[]) => {
    const ok = await confirmAction({
      title: dismissTitle(caseIds.length),
      message: DISMISS_WARNING,
      confirmLabel: "Dismiss",
      danger: true,
    });
    if (!ok) return;
    setFailure(null);
    setBusy(true);
    try {
      const { dismissed } = await dismissDrafts(scope, suite, caseIds);
      // A draft the server skipped was added or dismissed elsewhere: it is no longer
      // pending either, so every draft named leaves the list.
      if (dismissed === caseIds.length) toast(draftsDismissed(dismissed));
      else toast(draftsPartlyDismissed(dismissed, caseIds.length), "info");
      onDismissed(caseIds);
      // The control that was pressed leaves with its rows.
      document.getElementById(heading)?.focus();
    } catch (e) {
      const line = isOpAbsent(e) ? NOT_SERVED : errorLine(e);
      // A dismissal whose answer was lost may have been recorded: its line already says
      // so, and the page claims nothing more.
      setFailure(writeWarning(e) ? line : `${line} ${NOTHING_DISMISSED}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-labelledby={heading}>
      <SectionHeading id={heading} level={2} label="Draft cases" count={drafts.length} focusable />
      {drafts.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">Agents file cases here for a maintainer to take.</p>
      ) : (
        <>
          <div className="mb-2 flex min-h-8 flex-wrap items-center gap-x-3 gap-y-1">
            <Checkbox
              label={SELECT_ALL}
              checked={selection.allSelected ? true : ticked.length > 0 ? "indeterminate" : false}
              onCheckedChange={selection.toggleAll}
            />
            <span role="status" className="text-sm tabular text-text-muted">
              {ticked.length > 0 ? selectedCount(ticked.length) : ""}
            </span>
            {ticked.length > 0 && (
              <Unavailable reason={ticked.length > MAX_DISMISSED ? TOO_MANY_SELECTED : null}>
                <Button type="danger" htmlType="button" disabled={busy} onClick={() => void dismiss(ticked)}>
                  {DISMISS_SELECTED}
                </Button>
              </Unavailable>
            )}
          </div>
          {failure !== null && <Alert role="alert" state="danger" className="mb-2" text={failure} />}
          <Table
            aria-label="Draft cases"
            size="sm"
            headers={HEADERS}
            rows={drafts.map((draft) => {
              const isOpen = open.has(draft.case_id);
              const panel = `${heading}${draft.case_id}`;
              return {
                id: draft.case_id,
                isActive: selection.selected.has(draft.case_id),
                items: [
                  {
                    // The checkbox is a 44 px target under a touch pointer (styles.css).
                    className: "row-check-cell",
                    label: (
                      <Checkbox
                        checked={selection.selected.has(draft.case_id)}
                        aria-label={selectDraft(draft.case_id)}
                        onClick={(e) => selection.toggle(draft.case_id, e.shiftKey)}
                      />
                    ),
                  },
                  {
                    label: (
                      <div className="min-w-0 space-y-1">
                        <p className={`m-0 whitespace-pre-wrap wrap-anywhere ${isOpen ? "" : "line-clamp-2"}`}>
                          {draft.case.prompt}
                        </p>
                        <Origins origin={draft.case.origin} />
                        <Button
                          type="empty"
                          htmlType="button"
                          iconLeft={isOpen ? "chevron-down" : "chevron-right"}
                          aria-expanded={isOpen}
                          aria-controls={isOpen ? panel : undefined}
                          aria-label={detailsOf(draft.case_id)}
                          onClick={() => toggleOpen(draft.case_id)}
                        >
                          {DETAILS}
                        </Button>
                        {isOpen && <CaseDetail id={panel} suiteCase={draft.case} />}
                      </div>
                    ),
                    overflowMode: "wrap" as const,
                  },
                  { label: kindLabel(draft.case.kind) },
                  {
                    label: (
                      <div className="min-w-0">
                        <ListTime time={draft.drafted_at} quiet />
                        {draft.drafted_by && (
                          <div className="flex min-w-0">
                            <NameBadge name={draft.drafted_by} quiet />
                          </div>
                        )}
                      </div>
                    ),
                    overflowMode: "wrap" as const,
                  },
                  {
                    label: (
                      <div className="flex items-center justify-end gap-1">
                        <Button
                          type="secondary"
                          htmlType="button"
                          aria-label={`Add to suite: ${draft.case_id}`}
                          onClick={() => onAdd(draft)}
                        >
                          Add to suite
                        </Button>
                        <RowMenu
                          name={draft.case_id}
                          items={[
                            {
                              label: "Dismiss…",
                              danger: true,
                              disabled: busy,
                              onSelect: () => void dismiss([draft.case_id]),
                            },
                          ]}
                        />
                      </div>
                    ),
                  },
                ],
              };
            })}
          />
        </>
      )}
    </section>
  );
}
