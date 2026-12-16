-- The branch a merged PR was opened from (GitHub's and Forgejo's `head.ref`): a memory
-- that calls work on that branch unfinished is out of date once the PR merges
-- (loom.memory_event_refs). A build that predates the column writes '' when it rewrites
-- a row, and that PR matches no branch until its next rewrite. Rows mirrored before the
-- column hold '' too and nothing refetches them (`walk_window` skips PRs the ledger
-- holds), so a branch whose PR merged before the upgrade marks no memory. Plain String:
-- nearly every PR has its own branch, too many values for LowCardinality.
ALTER TABLE loom.code_pr_history
    ADD COLUMN IF NOT EXISTS `head_ref` String DEFAULT '';
