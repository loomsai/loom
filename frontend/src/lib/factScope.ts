// Where a memory applies, as the cards, the inspector and the Memories filter show it.
import type { FactScope, FactScopeFields } from "../api";

type ScopedRow = FactScopeFields & { tags?: string[] };

/** A row's scope: the server's `fact_scope`, else its tags as the server reads them (a
 *  session tag before a branch tag, a branch tag before a person tag), for a row from a
 *  server a release behind. Tags match case-sensitively, as on the server. */
export function factScopeOf(row: ScopedRow): FactScope {
  if (row.fact_scope) return row.fact_scope;
  const tags = row.tags ?? [];
  if (tags.includes("scope:session")) return "session";
  if (tags.includes("scope:branch")) return "branch";
  if (tags.includes("scope:person")) return "person";
  return "everywhere";
}

/** The badge of a scoped row (`session only`, `branch feat/x only`, `applies to you`), ""
 *  for a row that applies everywhere; `session ended` and `branch feat/x merged` for one
 *  the list says has ended. A person row's words are the server's label without its
 *  parentheses: only the server can tell whose the row is. */
export function scopeBadge(row: ScopedRow): string {
  switch (factScopeOf(row)) {
    case "session":
      return row.fact_scope_ended ? "session ended" : "session only";
    case "branch": {
      const branch = row.fact_branch || (row.tags ?? []).find((t) => t.startsWith("branch:"))?.slice(7);
      if (row.fact_scope_ended) return branch ? `branch ${branch} merged` : "branch merged";
      return branch ? `branch ${branch} only` : "one branch only";
    }
    case "person":
      return row.fact_scope_label?.replace(/^\((.*)\)$/, "$1") || "applies to one person";
    default:
      return "";
  }
}

/** How an undo's toast names the scope a memory went back to. */
export function scopeWords(scope: string, row: ScopedRow): string {
  if (scope === "session") return "session only";
  if (scope === "branch") return scopeBadge({ ...row, fact_scope: "branch", fact_scope_ended: false });
  return "one person";
}
