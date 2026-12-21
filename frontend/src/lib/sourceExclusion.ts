/**
 * One change of a source's exclusion list, as the source's details and the Library's row
 * menu send it: the call, the toast that says what the server did, and a refusal in words;
 * and the document rule's dry run that decides what Exclude from its source… offers.
 * It imports the error wording, so only a lazy chunk that already holds it imports this.
 */
import { excludeFromSource, setSourceRules, type SetRulesResult } from "../api/knowledgeSources";
import { toast, toastErrorLine } from "../components/Toast";
import { ApiError, writeWarning } from "./errors";
import { humanizeError } from "./errorWords";
import {
  EXCLUSION_REFUSALS,
  excludedToast,
  isRequesterInvalid,
  letInToast,
  NOTHING_CHANGED,
  NOTHING_EXCLUDED,
  REMOVAL_WORDS,
  type RemovalAsk,
} from "./knowledgeSources";
import { holdErrorCopy, openHoldAction } from "./legalHolds";
import { notApplied } from "./notApplied";
import { isOpAbsentNotMissing } from "./opAbsent";
import { documentRule, rulesErrorLine } from "./sourceRules";

/** Excluding a document, or letting an excluded one back in. */
export type ExclusionAction = "exclude" | "let-in";

/** Why the server refused a change it made no write for, by its code and its
 *  `detail.reason`, never by its message; the server's own words for any other refusal. */
function refusalCause(err: unknown, source: string, action: ExclusionAction): string {
  const code = err instanceof ApiError ? err.code : "";
  const reason = err instanceof ApiError && code === "VALIDATION_FAILED" ? err.detail.reason : undefined;
  // A path the server does not serve answers 404 with no code of its own; a 404 that
  // carries one is the server's answer about the source or the namespace.
  if (isOpAbsentNotMissing(err) && code !== "SOURCE_NOT_FOUND") return EXCLUSION_REFUSALS.behind[action];
  if (action === "exclude" && (code === "SOURCE_NOT_FOUND" || reason === "not_a_copy"))
    return EXCLUSION_REFUSALS.notACopy(source);
  if (action === "exclude" && reason === "list_full") return EXCLUSION_REFUSALS.listFull;
  if (isRequesterInvalid(err)) return REMOVAL_WORDS.requesterInvalid;
  if (code === "SOURCE_MANAGED_BY_REGISTRANT") return EXCLUSION_REFUSALS.registrant(source);
  return humanizeError(err);
}

/** A failed change of an exclusion list in words. A failure that may have landed (a lost
 *  connection, a timeout, an answer that could not be read, a 5xx the server did not mark
 *  safe to resend: the op writes the list before it retires the copy) keeps its own
 *  warning and claims nothing. Any other refusal came before a write: its cause, then
 *  that nothing was excluded or changed. */
export function exclusionErrorWords(err: unknown, source: string, action: ExclusionAction): string {
  if (writeWarning(err)) return humanizeError(err);
  const tail = action === "exclude" ? NOTHING_EXCLUDED : NOTHING_CHANGED;
  return [refusalCause(err, source, action), tail].join(" ");
}

/** Sends one change and toasts its outcome: true when the server took it. It asks
 *  nothing: the caller confirms first. `id`: the place the source lives in. */
export async function sendExclusion(
  id: { org: string; namespace: string },
  source: string,
  doc: { source_uri: string; title: string },
  action: ExclusionAction,
  asked: RemovalAsk | null = null,
): Promise<boolean> {
  try {
    const out = await excludeFromSource(
      id,
      source,
      action === "exclude" ? { add: [doc.source_uri] } : { remove: [doc.source_uri] },
      asked,
    );
    const unrecorded = notApplied(out, ["reason", "requester"]).length > 0;
    toast(action === "exclude" ? excludedToast(doc.title, unrecorded) : letInToast(source, doc.title), "ok");
    return true;
  } catch (e) {
    // An excluded copy is deleted: one under legal hold refuses the call, which writes nothing.
    const held = holdErrorCopy(e, "edit");
    if (held) toast(held.text, "error", { action: openHoldAction(held, id.namespace) });
    else toastErrorLine(exclusionErrorWords(e, source, action), e);
    return false;
  }
}

/** What ExcludeDialog opens on: the document rule's dry run, or the words of its refusal. */
export interface DocumentRuleProbe {
  probe: SetRulesResult | null;
  probeError: string;
}

/** Refusals that mean the source takes no rule from this caller, so the restorable
 *  exclusion is all there is: a source whose copies live elsewhere (`not_governable`), a
 *  kind that takes no rule yet (`kind_not_ready`), a server without the op, and a caller
 *  the server finds is no admin (`knowledge.source.exclude` is a writer's op). */
function takesNoRule(e: unknown): boolean {
  if (isOpAbsentNotMissing(e)) return true;
  if (!(e instanceof ApiError)) return false;
  const reason = e.detail.reason;
  return (
    e.code === "AUTH_INSUFFICIENT" ||
    (e.code === "BAD_CONFIG" && (reason === "not_governable" || reason === "kind_not_ready"))
  );
}

/** The dry run of the rule that deletes `doc` for good, which Exclude from its source…
 *  sends for a namespace admin before ExcludeDialog: it says what deleting the copy
 *  removes, whether a legal hold covers it, and a Zoom transcript's meeting series. Null
 *  when the source takes no rule (`takesNoRule`); any other refusal opens the dialog with
 *  its words, where Delete for good now is then unavailable. Writes nothing. */
export async function probeDocumentRule(
  id: { org: string; namespace: string },
  source: string,
  doc: { source_uri: string; title: string },
): Promise<DocumentRuleProbe | null> {
  try {
    return { probe: await setSourceRules(id, source, { add: [documentRule(doc)], dry_run: true }), probeError: "" };
  } catch (e) {
    return takesNoRule(e) ? null : { probe: null, probeError: rulesErrorLine(e) };
  }
}
