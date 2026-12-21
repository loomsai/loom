/** FR-81 in the dashboard: a server a release behind serves a call without the fields it does
 *  not know and names them in `ignored_args`, so a filter widens (`stale: true` lists
 *  everything) and a setting answers 200 having done nothing. A field this release adds
 *  that an answer names there, or that a 422 refuses (a value the older server's enum lacks,
 *  as `order: "stale_since"`), is reported as not applied, never shown as a result. */
import { docsText } from "./docsText";
import { ApiError } from "./errors";
import { andList } from "./format";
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

/** How a control words a write the server answered without applying some of its fields. */
export interface AppliedOpts {
  /** A governance control: the line shows as a failure and the confirm step stays open. */
  governance?: boolean;
  /** The words the control shows for each sent field ("recording_links" → "recording links").
   *  A field without an entry shows its name with spaces for underscores, never the raw name. */
  labels?: Readonly<Record<string, string>>;
  /** The next step: one line for every field, or one per field (the lines of the missed
   *  fields, each once, in sent order). Default: "Try again after the upgrade.", or none
   *  with `stored`. */
  then?: string | Readonly<Partial<Record<string, string>>>;
  /** Set when the server stored the write without the fields (an add that made the source):
   *  the line starts "Added without …" or "Saved without …", and its next step is `then`
   *  alone, never the default retry. */
  stored?: "Added" | "Saved";
}

/** "Not applied by this server: a and b. Try again after the upgrade."; with `stored`,
 *  "Added without a and b. <then>", which ends at the fields when none has a next step. */
export function notAppliedLine(fields: readonly string[], opts: AppliedOpts = {}): string {
  const words = andList(fields.map((f) => opts.labels?.[f] ?? f.replace(/^entries\[\]\./, "").replaceAll("_", " ")));
  const { then: per, stored } = opts;
  const then = typeof per === "string" ? per : [...new Set(fields.flatMap((f) => per?.[f] ?? []))].join(" ");
  return stored
    ? docsText("ui.not_applied.stored", { verb: stored, fields: words, then }).trimEnd()
    : docsText("ui.not_applied", { fields: words, then: then || docsText("ui.not_applied.then") });
}

/** A write the server answered without applying `fields` (wire names). Its message is the
 *  line the control shows, and its name stays "Error", so `humanizeError`, which shows a
 *  plain Error's own words, shows the line unchanged. `governance`: the control shows it as
 *  a failure. */
export class NotAppliedError extends Error {
  readonly governance: boolean;
  constructor(
    readonly op: string,
    readonly fields: readonly string[],
    opts: AppliedOpts = {},
  ) {
    super(notAppliedLine(fields, opts));
    this.governance = opts.governance === true;
  }
}

/** `answer` when every field of `sent` (the fields the request carried) was applied; else
 *  throws a NotAppliedError for the fields the answer names in `ignored_args`. */
export function requireApplied<T extends { ignored_args?: string[] | null }>(
  op: string,
  answer: T,
  sent: readonly string[],
  opts: AppliedOpts = {},
): T {
  const missed = notApplied(answer, sent);
  if (missed.length) throw new NotAppliedError(op, missed, opts);
  return answer;
}
