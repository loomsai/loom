/** The document check as one knowledge.inspect answer says it, code by code. */
import { DOCUMENT_CHECK_CODES, type DocumentCheckCode, type DocumentFinding, type KnowledgeInspection } from "../api";
import { docsText } from "./docsText";

/** One code: its finding with the `skipped` lines the rule wrote under it, or why it did not
 *  run. A rule the report skipped, or that the server does not run, is never clean. */
export type CheckOutcome =
  | { code: DocumentCheckCode; finding: DocumentFinding; notes: string[] }
  | { code: DocumentCheckCode; finding: null; reason: string };

export const checkLabel = (code: DocumentCheckCode) => docsText(`ui.checks.label.${code}`);

/** Every document-check code of `report`, in report order. */
export function checkOutcomes(report: KnowledgeInspection): CheckOutcome[] {
  const run = new Set(report.coverage.rules_run);
  const skipped = new Set(report.coverage.rules_skipped);
  const findings = new Map(report.findings.map((f) => [f.code, f]));
  return DOCUMENT_CHECK_CODES.map((code) => {
    const lines = report.skipped.filter((s) => s.startsWith(`${code}: `)).map((s) => s.slice(code.length + 2));
    const finding = findings.get(code);
    if (finding && run.has(code) && !skipped.has(code)) return { code, finding, notes: lines };
    // A skipped rule, and one that does not apply to the report, says why in `skipped`.
    return { code, finding: null, reason: lines[0] ?? docsText("ui.checks.not_served") };
  });
}

/** The places the report counts, and the codes it did not run. */
export function checkTotals(outcomes: readonly CheckOutcome[]): { found: number; notRun: number } {
  let found = 0;
  let notRun = 0;
  for (const o of outcomes) {
    if (o.finding) found += o.finding.count;
    else notRun += 1;
  }
  return { found, notRun };
}
