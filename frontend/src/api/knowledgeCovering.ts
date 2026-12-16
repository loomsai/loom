// The `knowledge.covering` client, imported from here rather than through the `api.ts`
// barrel: only Explore's Docs covering calls it, so it loads with that page and not at boot.
import { post } from "../api";
import type { Identity } from "../api";
import type { MarkOut, TextOwner } from "./knowledge";

/** The most rows one `knowledge.covering` call answers. */
export const COVERING_MAX = 50;

/** One section that describes the file or symbol, by its nearest anchor. */
export interface CoveringRow {
  namespace: string;
  source_uri: string;
  title: string;
  /** Where the document's text is changed; `repository` names the file at its code host. */
  text_owner: TextOwner;
  /** How lines name the section, as served. */
  location: string;
  section: string;
  section_path: string[];
  anchor: {
    declared: string;
    channel: "frontmatter" | "inline" | "automatic";
    kind: "symbol" | "file" | "glob";
    path: string;
    name: string;
  };
  /** The section's open mark, or null; its `note` is printed as served. */
  mark: Pick<MarkOut, "mark_id" | "trust" | "cause" | "note"> | null;
  /** Whether coding sessions' file hooks offer this row, and why not. */
  in_hook: boolean;
  not_in_hook: "" | "not_taken_up" | "host_loaded" | "glob_without_prefix";
}

export interface KnowledgeCovering {
  repo: string;
  code_namespace: string;
  /** Nearest first: symbol anchors, file anchors, then globs. */
  rows: CoveringRow[];
  /** Readable covering sections before the limit. */
  total: number;
  /** The repository's check state; `note` is its one line, printed as served. */
  checked: { state: string; reason: string; note: string };
}

/** POST /v1/knowledge.covering: the document sections that describe one file (`path`, from
 *  the repository root) or one symbol of `repo`. `id` is the caller's own namespace, so
 *  `in_hook` reads as their coding sessions' hook would. */
export async function knowledgeCovering(
  id: Pick<Identity, "org" | "namespace">,
  query: { path: string } | { symbol: string },
  opts: { repo: string; namespaces?: string[]; limit?: number },
  signal?: AbortSignal,
): Promise<KnowledgeCovering> {
  return post<KnowledgeCovering>(
    "/v1/knowledge.covering",
    {
      org: id.org,
      namespace: id.namespace,
      ...query,
      repo: opts.repo,
      ...(opts.namespaces?.length ? { namespaces: opts.namespaces } : {}),
      ...(opts.limit ? { limit: opts.limit } : {}),
    },
    signal,
  );
}
