/**
 * One change of a source's exclusion list, as the source's details and the Library's row
 * menu send it: the call, the toast that says what the server did, and a refusal in words.
 * It imports the error wording, so only a lazy chunk that already holds it imports this.
 */
import { excludeFromSource } from "../api/knowledgeSources";
import { toast, toastErrorLine } from "../components/Toast";
import { ApiError, writeWarning } from "./errors";
import { humanizeError } from "./errorWords";
import { EXCLUSION_REFUSALS, excludedToast, letInToast, NOTHING_CHANGED, NOTHING_EXCLUDED } from "./knowledgeSources";
import { holdErrorCopy, openHoldAction } from "./legalHolds";
import { isOpAbsentNotMissing } from "./opAbsent";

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
): Promise<boolean> {
  try {
    await excludeFromSource(
      id,
      source,
      action === "exclude" ? { add: [doc.source_uri] } : { remove: [doc.source_uri] },
    );
    toast(action === "exclude" ? excludedToast(doc.title) : letInToast(source, doc.title), "ok");
    return true;
  } catch (e) {
    // An excluded copy is deleted: one under legal hold refuses the call, which writes nothing.
    const held = holdErrorCopy(e, "edit");
    if (held) toast(held.text, "error", { action: openHoldAction(held, id.namespace) });
    else toastErrorLine(exclusionErrorWords(e, source, action), e);
    return false;
  }
}
