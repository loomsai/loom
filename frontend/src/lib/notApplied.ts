/** FR-81 in the dashboard: a server a release behind serves a call without the fields it does
 *  not know and names them in `ignored_args`, so a filter widens (`stale: true` lists
 *  everything) and a setting answers 200 having done nothing. A field this release adds
 *  that an answer names there, or that a 422 refuses (a value the older server's enum lacks,
 *  as `order: "stale_since"`), is reported as not applied, never shown as a result. */
import { docsText } from "./docsText";
import { ApiError } from "./errors";
import { isRecord } from "./guards";

/** The fields of `sent` the answer names as ignored, in the order sent. */
export function notApplied(answer: { ignored_args?: string[] | null }, sent: readonly string[]): string[] {
  const ignored = new Set(answer.ignored_args ?? []);
  return sent.filter((field) => ignored.has(field));
}

/** The field of `fields` a validation 422 names, or null for any other failure. */
export function refusedField(e: unknown, fields: readonly string[]): string | null {
  if (!(e instanceof ApiError) || e.status !== 422) return null;
  const errors = Array.isArray(e.detail.errors) ? e.detail.errors : [];
  for (const err of errors) {
    const loc = isRecord(err) && Array.isArray(err.loc) ? err.loc : [];
    const field = fields.find((f) => loc.includes(f));
    if (field) return field;
  }
  return null;
}

/** The line a list shows in place of its rows when `field` was not applied. */
export const notSupportedLine = (field: string) => docsText("ui.not_supported", { field });
