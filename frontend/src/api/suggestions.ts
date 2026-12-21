// The Review queue's Suggestions tab: the kinds and links Loom suggested from coding
// sessions' captures, listed and decided by a person. The types hold the fields of
// `server/memory/api/models_suggestions.py` the tab reads. Only the tab imports this module,
// so it loads with the tab's chunk; the page's count is `api/suggestionCount.ts`.
import { post, type RequestOpts } from "../api";

type Scope = { org: string; namespace: string };

/** One pending suggestion, as `memory.suggestions` lists it. */
export interface Suggestion {
  /** The id `memory.suggestion_decide` takes. */
  id: string;
  /** The hash of the suggestion as stored, which an accept sends back as `approved_sha256`. */
  content_sha256: string;
  type: "kind" | "link";
  /** The memory a coding session wrote, which the suggestion is listed under. */
  memory_key: string;
  /** The start of its text; "" for a high-sensitivity memory, whose text is withheld. */
  memory_excerpt?: string;
  suggested_kind?: string;
  suggested_status?: string;
  relation?: string;
  /** `out` when the link runs from `memory_key`, `in` when it runs into it. */
  direction?: "out" | "in" | null;
  /** The memory at the link's other end. */
  target_key?: string;
  /** The start of its text; "" for a high-sensitivity memory. */
  target_excerpt?: string;
  target_status?: string;
  /** Why the other end was set aside; "" when it is not. */
  target_set_aside?: string;
  /** Why the model suggested it; "" when either end is a high-sensitivity memory. */
  reason: string;
  said_by: "user" | "assistant" | "mixed";
  /** The person who said what it rests on; "" when the assistant alone did. */
  said_by_person?: string;
  /** The workstream the capture was on; "" for none. */
  workstream?: string;
  /** The ids of the kind suggestions an accept of this link needs in the same call. */
  needs_kind?: string[];
}

/** One page of `memory.suggestions`, newest first. */
export interface SuggestionsPage {
  suggestions?: Suggestion[];
  next_cursor?: string;
  /** The suggestions this page read past that name a memory the caller cannot read, or one
   *  that changed or left since the suggestion was made. */
  hidden?: number;
  /** Why no new suggestions are being made (`cost_cap`, `off`); null while they are. */
  paused_reason?: string | null;
}

/** One id's answer from `memory.suggestion_decide`. */
export interface SuggestionDecided {
  id: string;
  decided: boolean;
  /** The suggestion's state after the call; "" when no suggestion the caller can see has
   *  the id. */
  state?: string;
  /** Why the id was left as it is; "" when decided. */
  code?: string;
}

/** The most ids one `memory.suggestion_decide` takes. */
export const DECIDE_MAX = 50;

/** Each relation's words, as the coding plugins and `memory.chain` print them. */
export const RELATION_WORDS: Record<string, string> = {
  depends_on: "rests on",
  derived_from: "comes from",
  supports: "supports",
  refutes: "refutes",
  tests: "tests",
  supersedes: "replaces",
};

/** POST /v1/memory.suggestions: a page of the pending suggestions in the caller's read
 *  scope, from the caller's own sessions only with `mine`, after `cursor` when it is set,
 *  read with sequential consistency with `fresh`, as a read after a decision asks. */
export function listSuggestions(
  scope: Scope,
  page: { mine: boolean; limit: number; cursor?: string; fresh?: boolean },
  opts: RequestOpts = {},
): Promise<SuggestionsPage> {
  return post<SuggestionsPage>(
    "/v1/memory.suggestions",
    {
      org: scope.org,
      namespace: scope.namespace,
      mine: page.mine,
      limit: page.limit,
      ...(page.cursor ? { cursor: page.cursor } : {}),
      ...(page.fresh ? { fresh: true } : {}),
    },
    opts.signal,
  );
}

/** POST /v1/memory.suggestion_decide: accept or reject at most `DECIDE_MAX` suggestions,
 *  each bound to the hash the reviewer read. */
export async function decideSuggestions(
  scope: Scope,
  items: Pick<Suggestion, "id" | "content_sha256">[],
  decision: "accept" | "reject",
): Promise<SuggestionDecided[]> {
  const r = await post<{ results?: SuggestionDecided[] }>("/v1/memory.suggestion_decide", {
    org: scope.org,
    namespace: scope.namespace,
    ids: items.map((s) => s.id),
    decision,
    approved_sha256: Object.fromEntries(items.map((s) => [s.id, s.content_sha256])),
  });
  return r.results ?? [];
}
