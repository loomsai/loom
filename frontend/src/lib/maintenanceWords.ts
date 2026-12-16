/**
 * The words of the maintenance work a person reads: a namespace's consolidation runs
 * (Health), its extraction batches (Health, Namespace) and the merge preview (Review
 * queue, Duplicates). Pure: no I/O, no React.
 */

// A map, so a status that happens to name an object member has no label.
const RUN_STATUS = new Map([
  ["written", "Written"],
  ["failed", "Failed"],
  ["skipped", "Skipped"],
]);

/** A consolidation run's status on its badge; one this build has no word for is shown as sent. */
export function runStatusLabel(status: string): string {
  return RUN_STATUS.get(status) ?? status;
}

export const RUNS_TABLE = "Consolidation runs";

export const DETAILS = "Details";
export const WHY = "Why";
/** The memories of a run that merged them. */
export const MERGED_MEMORIES = "Merged memories";
/** The memories of a run that failed or was skipped: they are as they were. */
export const NOT_MERGED = "Not merged";
export const WROTE = "Wrote";
export const MODEL = "Model";

/** Under a list cut at its first keys: how many it leaves out. */
export const andMore = (n: number) => `and ${n} more`;

export const OPEN_MEMORY = "Open memory";
export const openMemoryNamed = (key: string) => `Open memory ${key}`;
/** Said when the read by id finds no row in the header's namespace: the memory was deleted,
 *  or what the id names now is elsewhere. The line names neither as the cause. */
export const UNOPENED = "This memory can no longer be opened.";
/** `reason` is the failed read in words, a sentence of its own. */
export const couldNotOpen = (reason: string) => `Couldn't open this memory: ${reason}`;

export const NO_RUNS_TITLE = "No consolidation has run in this namespace";
export const NO_RUNS_DESCRIPTION = "A run is written when someone merges duplicates.";

/** Under a list that holds as many runs as one read answers: older ones may exist. */
export const newestRuns = (n: number) => `Showing the newest ${n} runs.`;

/**
 * An extraction batch's status on its badge. `attempts` counts the attempts that ended in
 * an error, so it is named only where it is the attempt the status describes: on a failed
 * batch and on one waiting to be tried again.
 */
export function batchStatus(status: string, attempts: number): string {
  return (status === "failed" || status === "pending") && attempts > 0 ? `${status} · attempt ${attempts}` : status;
}

export const USER = "User";
/** The User field left empty: the preview reads the agent's memories that belong to no user. */
export const NO_USER = "No user";

/** What a merge preview reads and costs: `read` memories at most, none younger than
 *  `hours`, of the agent alone when `user` is empty. */
export function previewNote(read: number, hours: number, user: string): string {
  const whose = user ? `belong to ${user}` : "belong to no user";
  const age = hours === 1 ? "hour" : `${hours} hours`;
  return `Previewing reads the newest ${read} memories of the agent that ${whose}. Memories written in the last ${age} are left out. Each cluster found costs one model call. Nothing is written.`;
}
