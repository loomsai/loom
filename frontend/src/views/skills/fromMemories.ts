// A skill draft started from memories: which of the memories a start names it uses, what
// it says of the ones it leaves out, and the text the server builds from the ones it keeps.
// The server writes the text (`skill.check` with `from_memories`); nothing here does.
import { draftSkillFromMemories, type SkillDraftResponse, type SkillEvidence } from "../../api";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";

/** How many entries a draft may cite, so how many memories a start uses. */
export const DRAFT_MEMORIES_MAX = 50;

/** A memory a start may use, as the read that named it answered it. `id` is its
 *  `memory_id` where that read answered one. */
export interface Candidate {
  key: string;
  userId?: string;
  sensitivity?: string;
  id?: string;
}

/** How many memories a start left out, by the first rule that applied to each. */
export interface LeftOut {
  user: number;
  high: number;
  shared: number;
  past: number;
}

/**
 * The memories a start uses, in the order given, and the count of the ones it leaves out.
 * Each takes the first rule that applies: filed under a user (a skill's text is erased with
 * its namespace only, so that user's erasure would not reach a copy), labelled high, under
 * a key already used (the server names a memory by its key, so a key two writers hold is
 * used once), past the 50 a draft may cite. `unlisted` is how many memories the read did
 * not return: they are past the 50.
 */
export function chosen<C extends Candidate>(candidates: readonly C[], unlisted = 0): { kept: C[]; leftOut: LeftOut } {
  const kept: C[] = [];
  const used = new Set<string>();
  const leftOut: LeftOut = { user: 0, high: 0, shared: 0, past: unlisted };
  for (const candidate of candidates) {
    if (candidate.userId && candidate.userId !== "-") leftOut.user += 1;
    else if (candidate.sensitivity === "high") leftOut.high += 1;
    else if (used.has(candidate.key)) leftOut.shared += 1;
    else if (kept.length >= DRAFT_MEMORIES_MAX) leftOut.past += 1;
    else {
      kept.push(candidate);
      used.add(candidate.key);
    }
  }
  return { kept, leftOut };
}

/** One sentence on the memories left out, with only the counts above zero; "" for none. */
export function leftOutSentence({ user, high, shared, past }: LeftOut): string {
  const total = user + high + shared + past;
  if (total === 0) return "";
  const part = (n: number, what: string) => (n > 0 ? [`${fmtInt(n)} ${n === 1 ? "is" : "are"} ${what}`] : []);
  const parts = [
    ...part(user, "filed under a user"),
    ...part(high, "labelled high"),
    ...part(shared, "under a key already used"),
    ...part(past, `past the ${DRAFT_MEMORIES_MAX} a draft may cite`),
  ];
  return `${fmtInt(total)} ${total === 1 ? "memory was" : "memories were"} left out: ${parts.join(", ")}.`;
}

/** What the editor of a new skill opens with: the text, the memories it copies as the
 *  draft's evidence, each with its key, and the sentence on the ones left out. */
export interface SkillSeed {
  text: string;
  entries: (SkillEvidence & { memoryKey: string })[];
  leftOut: string;
}

/** Why a start opened no editor. `failed` is false when every memory was left out. */
export interface Stopped {
  stopped: string;
  failed: boolean;
}

const failed = (stopped: string): Stopped => ({ stopped, failed: true });

/** "<what> could not be read, so no draft was started." and the failure's line. */
export const unread = (what: string, error?: unknown): Stopped =>
  failed(
    `${what} could not be read, so no draft was started.${error === undefined ? "" : ` ${errorLine(error, { read: true })}`}`,
  );

/**
 * The seed of a draft of `id.namespace` built from its memories `candidates`, or why none
 * was built. One request: the server reads each kept memory as the caller reads it and
 * answers the text and the id of each row it copied. It builds nothing when it refuses a
 * memory, and a server one release behind builds nothing at all.
 */
export async function draftSeed(
  id: { org: string; namespace: string },
  candidates: readonly Candidate[],
  unlisted: number,
  signal: AbortSignal,
): Promise<{ seed: SkillSeed } | Stopped> {
  const { kept, leftOut } = chosen(candidates, unlisted);
  const said = leftOutSentence(leftOut);
  if (kept.length === 0) return { stopped: `${said} Nothing is left to start from.`.trim(), failed: false };
  let answer: SkillDraftResponse;
  try {
    const memories = kept.map((c) => ({ namespace: id.namespace, key: c.key }));
    answer = await draftSkillFromMemories(id, memories, { signal });
  } catch (e) {
    return failed(`The draft could not be built, so no draft was started. ${errorLine(e, { read: true })}`);
  }
  if ((answer.ignored_args ?? []).includes("from_memories"))
    return failed("This server does not render drafts yet, so no draft was started.");
  if (!answer.draft)
    return failed(`No draft was started: ${(answer.refusals ?? []).map((r) => r.message).join("; ")}.`);
  const evidence = answer.evidence ?? [];
  if (evidence.length !== kept.length)
    return failed("The server did not name the draft's evidence, so no draft was started.");
  // The server reads a key's newest row, whoever wrote it: where the start named one row,
  // a draft of another writer's is not the draft that was asked for.
  const other = kept.find((c, i) => c.id !== undefined && evidence[i].id !== c.id);
  if (other)
    return failed(
      `${other.key} is held by more than one writer and the draft would copy another row, so no draft was started.`,
    );
  return {
    seed: {
      text: answer.draft,
      entries: kept.map((c, i) => ({ ...evidence[i], memoryKey: c.key })),
      leftOut: said,
    },
  };
}
