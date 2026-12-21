/**
 * The words of a background worker's row on Health: its state, why it is off, and what its
 * last pass counted. Pure: no I/O, no React.
 */

const plural = (n: number, one: string, many: string) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

/** The state `degraded` on a row whose failure streak and last pass say nothing of it. */
export const DEGRADED = "Degraded";
/** A row that is on and carries no state. */
export const STATE_UNKNOWN = "State unknown";
export const STATE_UNKNOWN_TIP =
  "The server answered no state for this worker. A server one release behind answers none.";
/** In the toolbar: how many rows that are on carry no state this build knows. */
export const stateUnknownFor = (n: number) => `State unknown for ${plural(n, "worker", "workers")}`;

/** After a failure's class, on a row the server sent without the error's text. */
export const ERROR_TEXT_IN_LOG = "the error's text is in the server log";

/** A worker the process that answers does not run, because of the mode it runs in. */
export const NOT_RUN_IN_THIS_MODE = "Not run in this mode";

export const showDisabled = (n: number) => `Show ${plural(n, "disabled worker", "disabled workers")}`;
export const HIDE_DISABLED = "Hide disabled workers";
export const EVERY_WORKER_DISABLED = "Every worker is disabled.";

export const DETAILS = "Details";
export const LAST_PASS = "Last pass";
export const ITEMS = "Items";
export const ROWS_WRITTEN = "Rows written";
export const MODEL_CALLS = "Model calls";
export const SPEND = "Spend";
export const PARTIAL_FAILURES = "Partial failures";
/** A pass's detail that is no JSON object, shown as sent. */
export const DETAIL = "Detail";
/** Over a worker's counts on a row whose last pass is not read from the store. */
export const NEWEST_STORED_PASS = "The newest stored pass:";

/** How many items a pass finished, of how many it planned when it stated a plan. */
export function itemsWords(done: number, planned: number | undefined): string {
  return planned !== undefined && planned > 0
    ? `${done.toLocaleString()} of ${planned.toLocaleString()}`
    : done.toLocaleString();
}

export const spendWords = (usd: number) => `$${usd.toFixed(4)}`;

/** One key of a pass's outcome: its words, and the words of its values that have some. */
interface OutcomeKey {
  label: string;
  values?: Map<string, string>;
}

// Maps, in the order the rows are drawn, so a worker or a key that names an object member
// has no words.
const OUTCOME_KEYS = new Map<string, Map<string, OutcomeKey>>([
  [
    "knowledge_retired_purge",
    new Map<string, OutcomeKey>([
      ["read", { label: "Versions read" }],
      ["purged", { label: "Versions purged" }],
      ["kept", { label: "Versions kept" }],
      ["postings_kept", { label: "Postings left for later" }],
      ["deletes", { label: "Delete lists sent" }],
      [
        "stopped",
        {
          label: "Stopped early at",
          values: new Map([
            ["mutation", "an unfinished mutation"],
            ["deletes", "its delete limit"],
            ["budget", "its time budget"],
          ]),
        },
      ],
      ["swept", { label: "Reached the end" }],
      ["tombstones", { label: "Old tombstones purged" }],
    ]),
  ],
  [
    "graph_relink",
    new Map<string, OutcomeKey>([
      ["sweeps", { label: "Sweeps finished" }],
      ["keyed", { label: "Sweeps that keyed links" }],
      ["swept", { label: "Finished a sweep" }],
    ]),
  ],
]);

/** The longest JSON text of a nested outcome value. */
const NESTED_SHOWN = 200;

/** An outcome value as text; undefined for a value that gives no row. */
function valueText(value: unknown, words: Map<string, string> | undefined): string | undefined {
  if (value === null || value === undefined || value === "") return undefined;
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") return value.toLocaleString();
  if (typeof value === "string") return words?.get(value) ?? value;
  return JSON.stringify(value).slice(0, NESTED_SHOWN);
}

/**
 * The rows of a pass's outcome: the keys `worker` has words for first, in their order, then
 * the rest by key with no label (drawn as the key). A key in `skip`, a null and an empty
 * text give no row.
 */
export function outcomeRows(
  worker: string,
  outcome: Record<string, unknown>,
  skip: ReadonlySet<string>,
): { key: string; label: string | undefined; text: string }[] {
  const known = OUTCOME_KEYS.get(worker);
  const keys = Object.keys(outcome).filter((key) => !skip.has(key));
  const worded = [...(known?.keys() ?? [])].filter((key) => keys.includes(key));
  const rest = keys.filter((key) => !known?.has(key)).sort();
  return [...worded, ...rest].flatMap((key) => {
    const words = known?.get(key);
    const text = valueText(outcome[key], words?.values);
    return text === undefined ? [] : [{ key, label: words?.label, text }];
  });
}

/** How far behind something trails, rounded as the workers' interval is. */
export function lagWords(seconds: number): string {
  if (seconds < 60) return "under a minute";
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} hr`;
  return `${Math.round(seconds / 86400)} d`;
}

/** One sentence over a worker's counts: the keys it reads, and its words for their values
 *  (null when the values leave it unsaid). */
interface CountSentence {
  keys: string[];
  say: (count: Record<string, number>) => string | null;
}

const COUNT_SENTENCES = new Map<string, CountSentence[]>([
  [
    "audit_verifier",
    [
      {
        keys: ["lag_seconds", "pending_windows"],
        say: (c) =>
          `The tamper check trails by ${lagWords(c.lag_seconds)}; ${plural(c.pending_windows, "window waits", "windows wait")}.`,
      },
      {
        keys: ["windows_closed"],
        say: (c) => `${plural(c.windows_closed, "window", "windows")} closed in the last pass.`,
      },
    ],
  ],
  [
    "oauth_signin_state_sweep",
    [
      {
        keys: ["expired_seen", "reads", "batches_deleted"],
        say: (c) =>
          `Read ${plural(c.expired_seen, "expired sign-in key", "expired sign-in keys")} in ${plural(c.reads, "read", "reads")} and deleted ${plural(c.batches_deleted, "batch", "batches")}.`,
      },
      {
        keys: ["batches_voided"],
        say: (c) =>
          c.batches_voided > 0
            ? `${plural(c.batches_voided, "batch", "batches")} changed while the pass ran and ${c.batches_voided === 1 ? "waits" : "wait"} for a later one.`
            : null,
      },
      {
        keys: ["stopped_short"],
        say: (c) => (c.stopped_short > 0 ? "The pass stopped early and may have left expired keys." : null),
      },
    ],
  ],
]);

/**
 * A worker's counts in words: the sentences `worker` has for them, then every key no
 * sentence took as a pair, by key. A sentence applies when the counts hold each key it
 * reads, and takes those keys also when their values leave it unsaid.
 */
export function countLines(
  worker: string,
  counts: Record<string, number>,
): { sentences: string[]; pairs: [string, number][] } {
  const taken = new Set<string>();
  const sentences: string[] = [];
  for (const sentence of COUNT_SENTENCES.get(worker) ?? []) {
    if (!sentence.keys.every((key) => Object.hasOwn(counts, key))) continue;
    for (const key of sentence.keys) taken.add(key);
    const said = sentence.say(counts);
    if (said !== null) sentences.push(said);
  }
  const pairs = Object.keys(counts)
    .filter((key) => !taken.has(key))
    .sort()
    .map((key): [string, number] => [key, counts[key]]);
  return { sentences, pairs };
}
