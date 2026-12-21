// A suite case's kind in words: the one table the Regression suites page, its case form
// and the Suite checks of a proposal's review read. With them, the suite words drawn
// outside that page: under the notice of a hold, in the Suite checks panel and in a
// collection's menu in the Library. It is apart from the case form, so a review does not
// load the form. Rollup may merge a module this small into the boot chunk, where no view
// module may run, so it is not under views/.
import type { SuiteCaseKind, SuitePinKind } from "../api/suites";

/** A case's kind in words, in the order the counts are read. */
export const KINDS: ReadonlyArray<[SuiteCaseKind, string]> = [
  ["expect", "Expected answer"],
  ["decline", "Should decline"],
  ["must_not_state", "Must not state"],
];
/** A kind this build does not hold shows under the server's name for it. */
export const kindLabel = (kind: string) => KINDS.find(([k]) => k === kind)?.[1] ?? kind;

/** What a pin names, in words; a kind this build does not hold shows under the server's
 *  name for it. */
const PIN_KINDS: Record<SuitePinKind, string> = {
  document_revision: "Document",
  memory_version: "Memory key",
  commit: "Indexed file",
};
export const pinKindLabel = (kind: string) => PIN_KINDS[kind as SuitePinKind] ?? kind;
/** The mark of a case whose pinned evidence changed since its revision was published. */
export const DRIFTED = "Drifted";
/** The row action that stages a publish of a drifted case's pins at the current evidence. */
export const PIN_CURRENT = "Pin current evidence";
/** The mark of a case whose pins the unpublished changes pin again. */
export const REPINNED = "Re-pinned";
/** The Publish dialog's group of the cases whose pins are pinned again. */
export const EVIDENCE_REPINNED = "Evidence re-pinned";
/** After the server's words when a re-pinned item is gone (`pin_not_found`), which a
 *  re-pin cannot clear. */
export const PIN_GONE =
  "A pinned item that is gone cannot be pinned again: remove the case, or remove its pin in the suite file and publish it with `loom suites publish`.";
/** A case's list of pins. */
export const EVIDENCE = "Evidence";
/** A case with no pin, then the link to the page section that says how to add one. */
export const NO_EVIDENCE =
  "No evidence pinned. Add `pins` to this case in the suite file and publish it with `loom suites publish`; see";
export const EVIDENCE_DOCS = "Regression suites, What a suite holds";

/** The control under a hold's notice that opens the held text's cases. */
export const SHOW_CASES = "Show the cases";
/** Its name: the suite, or in a list of files the file's address. */
export const showCasesOf = (name: string) => `Show the cases of ${name}`;
export const NO_RESULTS_FOR_HASH = "No results are recorded for this hash yet.";
export const RESULTS_UNREAD = "The results could not be read.";
export const CASES_NOT_SERVED =
  "This server is a release behind and cannot show the cases yet. Try again after the upgrade.";
export const NO_SUITE_COVERS_DOCUMENT = "No regression suite covers this document.";

/** The keys of a result set's config that have a word, in the order they are read. A key
 *  without one shows under the runner's name for it. */
export const CONFIG_WORDS: ReadonlyArray<[string, string]> = [
  ["model", "Model"],
  ["grader", "Grader"],
  ["trials", "Trials"],
  ["candidate_read", "Candidate read"],
];

/** The item of a shared collection's menu that opens its suites. */
export const REGRESSION_SUITES = "Regression suites";
