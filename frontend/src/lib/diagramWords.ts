// Plain words for why a code.diagram reply may be incomplete and for its tier. The keys are
// REPLY_CAUSES and REPLY_TIERS (server/code/domain/diagram.py), held equal by
// tests/unit/test_agent_use_words.py: a code the server adds without words here fails there.
// Each key starts its own line at two spaces ("key: …"), which that test reads; its value may wrap below it.

/** Every cause a code.diagram reply may carry, in words a reviewer reads; the code stays in the tip. */
export const DIAGRAM_CAUSE_WORDS: Record<string, string> = {
  unresolved_calls: "some calls could not be bound to a definition",
  ambiguous_calls: "some calls match more than one definition",
  dispatch_seeds_missing: "calls through an interface or base class may be missing",
  treesitter_only_files: "some calls matched by name only",
  external_calls: "calls into code outside the index are not drawn",
  ctor_edges_absent: "constructor calls are not recorded",
  scip_stale_files: "compiler data is older than some files",
  truncated: "cut to fit",
  contract_match: "edges between repositories come from matched contracts",
  cross_repo_not_searched: "other repositories of a group were not searched",
  unmapped_changes: "some changed lines are outside any symbol",
  new_side_unread: "the pull request's new code could not be read",
  new_side_failed: "reading the pull request's new code failed",
  placement_pending: "some changed lines are not placed yet",
  calls_only: "only call edges are drawn",
  module_edges_skipped: "too many files for call edges",
  module_edges_capped: "call edges cut at the cap",
  touched_symbols_capped: "more changed symbols than one diagram draws; the rest are not drawn",
  drifted_since_merge: "files changed since the merge are not placed",
  diff_cut: "the diff was too long to read whole; some changed files are not drawn",
  deployment_unknown: "gateways and rewrites are not seen",
};

/** A code.diagram reply's `tier` in words. */
export const TIER_WORDS: Record<string, string> = {
  scip: "compiler-checked",
  treesitter: "parser",
  mixed: "compiler-checked and parser",
  contract: "matched contracts",
};
