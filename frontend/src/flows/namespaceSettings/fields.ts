// The settings a namespace and a collection both take, as their General and Governance
// tabs show them, and the one save both subjects go through: `namespace.register` for a
// namespace, `collection.settings_set` for a collection.
// `tests/unit/test_collection_settings_census.py` holds this list to the server's fields.
import {
  getNamespace,
  reregisterNamespace,
  setCollectionSettings,
  type NamespaceInfo,
  type OptOutEntry,
  type SharedSettingsFields,
} from "../../api";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { isRecord } from "../../lib/guards";
import { requireApplied } from "../../lib/notApplied";
import { isOpAbsent } from "../../lib/opAbsent";
import { preferredEntries } from "../../lib/sourceArchive";
import type { SettingsSubject, SettingsTab } from "./tabs";

/** How a row is set: a date or a list of names edited in place and sent by the tab's
 *  Save, or a list of people changed through its own dry run and confirm. */
export type ControlKind = "date" | "namespaces" | "emails";

export interface SettingField {
  /** The field the subject's read-back (`namespace.get`) carries. */
  name: keyof NamespaceInfo & string;
  tab: SettingsTab;
  /** A change the server did not apply is a failure, and its confirm stays open. */
  governance: boolean;
  label: string;
  control: ControlKind;
}

/** The rows of the General and Governance tabs, in the order they show. */
export const SETTING_FIELDS: readonly SettingField[] = [
  {
    name: "archived_on",
    tab: "general",
    governance: false,
    label: "Archived since",
    control: "date",
  },
  {
    name: "preferred_namespaces",
    tab: "general",
    governance: false,
    label: "Use instead",
    control: "namespaces",
  },
  {
    name: "attribution_opt_out",
    tab: "governance",
    governance: true,
    label: "Attribution opt-out",
    control: "emails",
  },
];

/** The values a save sends: each a row's field, the opt-out list as its additions and
 *  removals. */
export type SettingValues = Omit<SharedSettingsFields, "dry_run" | "preview_sha256">;

const SENT_AS: Readonly<Record<string, readonly (keyof SettingValues)[]>> = {
  attribution_opt_out: ["attribution_opt_out_add", "attribution_opt_out_remove"],
};

/** The row a sent field changes; a field no row sends is a programming error. */
function rowOf(sent: string): SettingField {
  const row = SETTING_FIELDS.find((f) => (SENT_AS[f.name] ?? [f.name]).includes(sent as keyof SettingValues));
  if (!row) throw new Error(`${sent} is not a settings field`);
  return row;
}

// The words a not-applied line names a request option by.
const OPTION_WORDS: Readonly<Record<string, string>> = { dry_run: "the dry run", preview_sha256: "the confirm" };

/** Runs a save under its dialog's lock, which keeps the dialog's other controls from
 *  saving until it ends. */
export type Hold = <T>(run: () => Promise<T>) => Promise<T>;

/** A dry run's counts, in the answer's order, and the hash that confirms them. */
export interface Preview {
  hash: string;
  counts: { key: string; n: number }[];
}

/**
 * Sends `values` for `subject`: a namespace through `namespace.register`, re-read first so
 * the settings that call carries are current; a collection through
 * `collection.settings_set`. `dryRun` asks for the preview; `previewSha256` confirms the
 * dry run that answered it. Answers the dry run's preview, null for a change it applied. A
 * field the server named in `ignored_args` throws a NotAppliedError in the row's words, a
 * failure for a governance row.
 */
export async function saveFields(
  subject: SettingsSubject,
  values: SettingValues,
  opts: { dryRun?: boolean; previewSha256?: string } = {},
): Promise<Preview | null> {
  const fields = Object.keys(values);
  const rows = fields.map(rowOf);
  const body: SharedSettingsFields = {
    ...values,
    ...(opts.dryRun && { dry_run: true }),
    ...(opts.previewSha256 && { preview_sha256: opts.previewSha256 }),
  };
  const applied = {
    governance: rows.some((f) => f.governance),
    labels: { ...OPTION_WORDS, ...Object.fromEntries(fields.map((f, i) => [f, rows[i]!.label])) },
  };
  let answer: object;
  if (subject.kind === "namespace") {
    const info = await getNamespace(subject);
    if (!info) throw new Error(`Namespace ${subject.namespace} was not found.`);
    const registered = await reregisterNamespace(subject, info, body);
    answer = requireApplied("namespace.register", registered, Object.keys(body), applied);
  } else {
    const set = await setCollectionSettings(subject.org, subject.address, body);
    answer = requireApplied("collection.settings_set", set, Object.keys(body), applied);
  }
  return previewCounts(answer);
}

/** The dry run an answer holds: the first `*_preview` object with a hash, its integer
 *  counts in answer order. Null when it holds none, as for the answer of a confirmed
 *  change, whose hash is "". */
export function previewCounts(answer: object): Preview | null {
  for (const [key, value] of Object.entries(answer)) {
    if (!key.endsWith("_preview") || !isRecord(value)) continue;
    const hash = value["preview_sha256"];
    if (typeof hash !== "string" || !hash) continue;
    const counts = Object.entries(value).flatMap(([k, n]) =>
      typeof n === "number" && Number.isInteger(n) ? [{ key: k, n }] : [],
    );
    return { hash, counts };
  }
  return null;
}

/** The words of each count a dry run answers; a count without an entry shows its key. */
export const PREVIEW_WORDS: Readonly<Record<string, string>> = {
  meeting_maps: "stored meeting maps are rewritten",
  held: "stored meeting maps a legal hold keeps, rewritten once it is released",
  added: "people added to the list",
  removed: "people taken off the list",
};

export const countWords = (key: string): string => PREVIEW_WORDS[key] ?? key.replaceAll("_", " ");

/** A confirm refused because the subject changed since its dry run: the counts are stale. */
export function previewChanged(e: unknown): boolean {
  return (
    e instanceof ApiError &&
    e.status === 409 &&
    e.code === "PRECONDITION_FAILED" &&
    e.detail["reason"] === "preview_changed"
  );
}

export const previewChangedLine = (subject: SettingsSubject): string =>
  `The ${subject.kind} changed since the dry run. Run it again.`;

/** A save the server stored whose subject could not be read again: the rows still show
 *  the settings read before it. */
export const rereadFailedLine = (e: unknown): string =>
  `Saved; couldn't read the settings again: ${errorLine(e, { read: true })}`;

export const COLLECTION_SETTINGS_ABSENT = "This server does not serve collection settings yet.";

/** A refused save in words: an older server without `collection.settings_set` says so. */
export function refusalWords(e: unknown, subject: SettingsSubject): string {
  return subject.kind === "collection" && isOpAbsent(e) ? COLLECTION_SETTINGS_ABSENT : errorLine(e);
}

/** A text row's stored value as its control holds it: a date, or names separated by commas. */
export function storedText(field: SettingField, info: NamespaceInfo | null): string {
  const value: unknown = info?.[field.name];
  if (field.control === "date") return typeof value === "string" ? value : "";
  return Array.isArray(value) ? value.join(", ") : "";
}

/** What a text row's control sends for `text`: an emptied date clears it, and a list is
 *  its names as typed, each once. */
export function sentValue(field: SettingField, text: string): SettingValues {
  return { [field.name]: field.control === "date" ? text || null : preferredEntries(text) } as SettingValues;
}

/** Whether a row's control holds a value a tab's Save sends: a date or a list of names.
 *  The other rows change through their own dry run and confirm. */
export const isTextRow = (field: SettingField): boolean => field.control === "date" || field.control === "namespaces";

/** Whether `list` still holds every entry of `before`, a repeated one as often: a removal
 *  that took no one off leaves it so, whatever was added since. An entry is its hint and
 *  when it was added, since one add can list two people with the same hint. */
export function holdsEvery(list: readonly OptOutEntry[], before: readonly OptOutEntry[]): boolean {
  const key = (e: OptOutEntry) => `${e.hint}\n${e.added_at}`;
  const left = new Map<string, number>();
  for (const e of list) left.set(key(e), (left.get(key(e)) ?? 0) + 1);
  return before.every((e) => {
    const n = left.get(key(e)) ?? 0;
    left.set(key(e), n - 1);
    return n > 0;
  });
}

/** The most people one change adds or removes, as the server takes them
 *  (`MAX_CHANGES`, which `tests/unit/test_collection_settings_census.py` holds this to). */
export const MAX_OPT_OUT_CHANGES = 50;

/** The most namespaces a replacement list names, as the server takes them
 *  (`PREFERRED_MAX`, which `tests/unit/test_collection_settings_census.py` holds this to). */
export const MAX_PREFERRED_NAMESPACES = 8;
