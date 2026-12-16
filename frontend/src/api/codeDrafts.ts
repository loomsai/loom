// The `code.draft_targets` and `code.draft_doc` clients, imported from here rather than
// through the `api.ts` barrel: only Explore's Docs covering calls them, so they load with
// that page and not at boot.
import { post } from "../api";

/** waiting: a draft waits for review; none: no draft waits; unknown: not read (drafts are
 *  listed to the repository's maintainers only, or the read failed). */
export type DraftTargetState = "none" | "waiting" | "unknown";

/** A scope Explore offers to draft: the viewed file's directory, or the module above it. */
export interface DraftTarget {
  /** From the repository root; "" is the root. */
  path: string;
  kind: "directory" | "module";
  files: number;
  source_uri: string;
  state: DraftTargetState;
  draft_id: string;
  review_url: string;
  /** The CLI command that drafts it into the trunk. */
  command: string;
}

export interface CodeDraftTargets {
  /** owner/name */
  repo: string;
  /** The trunk code namespace, where the dashboard drafts. */
  namespace: string;
  /** Whether the caller may draft into the trunk: a maintainer of the repository. */
  may_draft: boolean;
  targets: DraftTarget[];
  degraded: string[];
}

export type DraftOutcome = "draft" | "unchanged" | "skipped" | "edited_since_draft";

/** One document a `code.draft_doc` call considered. */
export interface DraftDocRow {
  source_uri: string;
  path: string;
  outcome: DraftOutcome;
  skip_reason: "" | "rejected";
  /** Who rejected the last draft, when and why, with skip_reason `rejected`. */
  rejected: { by: string; at: string; note: string } | null;
  draft_id: string;
  review_url: string;
  command: string;
  note: string;
}

export interface CodeDraftDoc {
  namespace: string;
  repo: string;
  documents: DraftDocRow[];
  stopped: "" | "author_drafts_max" | "namespace_drafts_max";
  degraded: string[];
}

/** POST /v1/code.draft_targets: the scopes to draft for the file at `path` of `repo` (any
 *  of its code namespaces), their file counts and, for a maintainer, a waiting draft. */
export function codeDraftTargets(
  org: string,
  repo: string,
  path: string,
  signal?: AbortSignal,
): Promise<CodeDraftTargets> {
  return post<CodeDraftTargets>("/v1/code.draft_targets", { org, repo, path }, signal);
}

/** The bound of a draft call: above the op's 120 s call budget, since a purpose model may
 *  write in it, where the 60 s default would cut it. */
export const DRAFT_CALL_MS = 150_000;

/** POST /v1/code.draft_doc into the repository's trunk (no namespace): one path, never a
 *  tree. `signal` cancels it; past DRAFT_CALL_MS it rejects with a `TimeoutError`, never
 *  read as a cancel. */
export function codeDraftDoc(
  org: string,
  body: { repo: string; path: string; again?: boolean; replace_edits?: boolean },
  signal: AbortSignal,
): Promise<CodeDraftDoc> {
  return post<CodeDraftDoc>(
    "/v1/code.draft_doc",
    { org, ...body },
    AbortSignal.any([signal, AbortSignal.timeout(DRAFT_CALL_MS)]),
  );
}
