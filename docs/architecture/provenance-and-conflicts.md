# Provenance, assumption invalidation, and conflicts

ClickHouse Loom tracks why a memory or decision exists, flags dependents when an upstream premise changes with or without a code change, answers past-time queries with explicit coverage bounds, evaluates code-link freshness per Git branch, and coordinates overlapping agent work. This page maps those guarantees, their explicit scope boundaries, their source entry points, and the tests that verify each one.

## Invalidated assumptions

When a decision or memory links to an upstream premise through a `depends_on` or `derived_from` edge (for example via `decision.record` with `depends_on`), Loom watches that upstream key. Changes to the upstream premise trigger invalidation even when no repository file changes.

- **Trigger events.** Revising, superseding, deleting, expiring, refuting through an experiment, or setting aside an upstream key attaches an `upstream_changes` note to its direct dependents.
- **Read surfaces.** `upstream_changes` notes appear on `memory.get`, `memory.search`, `context.pack`, `memory.stack`, and `memory.for_file`. Flagged rows are demoted in search ranking and grouped under `upstream_changed` in `namespace.worklist`.
- **Settlement and reinstatement.** Revising the dependent, relinking it, verifying it with `still_holds`, or retiring it with `memory.set_aside` settles the note. If a set-aside premise returns, Loom raises a `reinstated` note on its dependents.
- **Supersession and unlinked contradictions.** Explicit replacements use `decision.record` with `supersedes`. For memories without explicit dependency edges, the background `conflict_resolver` worker detects direct semantic contradictions, and link suggestions propose `depends_on` and `refutes` edges from captured sessions.

Source entry points: `server/memory/app/upstream.py`, `server/memory/app/upstream_settle.py`, `server/memory/app/upstream_worklist.py`, `server/memory/app/conflict_resolver.py`, and `server/memory/workers/conflict_resolver.py`.

## Transitive decision dependencies

Multi-hop reasoning is separated into on-demand graph traversal and bounded automatic flagging.

- **On-demand traversal.** `memory.chain` walks dependency chains starting from a `memory_key` with `direction` set to `why`, `impact`, or `both` and `depth` from `1` to `4` (default `3`). Each node reports its lifecycle state (`refuted`, `set aside`, `undecided`), assessments, and pending link suggestions.
- **Document retirement cascade.** Deleting or moving a source knowledge document cascades retirement to unpinned decisions mined solely from that document.
- **1-hop automatic boundary.** Automatic `upstream_changes` flagging is intentionally 1-hop only. In a chain `plan -> decision -> assumption`, changing `assumption` flags `decision` and does not flag `plan` until `decision` itself is revised or set aside.

Source entry points: `server/memory/app/chain.py` and `server/memory/app/decision_lineage.py`. See [decision lineage](decision-lineage.md) for how mined edges are stored in `loom.decision_sources`.

## Historical provenance

Loom keeps an append-only version mirror alongside live heads so callers can inspect both what the server knew and when a fact held in the world.

- **Bi-temporal reads.** `memory.get`, `memory.history`, and `memory.search` accept `known_as_of` (record time) and `as_of` (world or valid time). Past-time responses include explicit `verdict` and `coverage` blocks so retention boundaries and compaction gaps are reported honestly instead of being silently omitted.
- **Decision provenance and lineage.** Decisions carry server-verified transport provenance (`answered_via` and `run_id`). Decisions mined from knowledge documents or pull requests record the source document revision, section, and exact verified quotes in `loom.decision_sources`, paired with an ordered review log (confirm, correct, withdraw, reopen).
- **Tamper-evident audit chain.** Audit rows are hash-chained and can be verified offline with `dev/verify_audit_chain.py`.

Source entry points: `server/memory/app/provenance.py`, `server/memory/domain/decision_provenance.py`, `server/memory/app/digest_chain.py`, and `dev/verify_audit_chain.py`. See [history and provenance](../features/memory/history-and-provenance.md), [past-time reads](../features/memory/past-time-reads.md), and [audit](../features/observability/audit.md).

## Divergent Git histories

Code intelligence and code-link freshness track each indexed branch independently.

- **Branch-scoped freshness.** Indexed branches live in `repo@branch` namespaces backed by one shared bare clone. If a symbol is renamed or removed on trunk, trunk marks the linked memory moved or gone while a release or feature branch that still defines the old symbol keeps its memory fresh.
- **Cross-branch and commit-pinned reads.** `code.branch.diff` compares two indexed branches tip-to-tip at file-blob and symbol level. Commit-pinned reads use `at_commit`.
- **Rebase and force-push fallback.** `server/code/app/anchor_follow.py` checks `is_ancestor` before diffing a commit range. When history is rewritten or a range is unreadable, it falls back to a full link recheck rather than relying on a broken range diff.
- **Scope boundary.** Memories and decisions are namespace-scoped, not forked or merged per Git branch. Merging branch A into branch B re-evaluates code-link freshness against the new head, but Loom does not run an automated merge-time reconsideration pass over non-code decisions made on separate branches.

Source entry points: `server/code/app/anchor_follow.py` and `server/code/app/anchor_reads.py`. See [code freshness](../features/code-index/freshness.md) and [history and pull requests](../features/code-index/history-and-prs.md).

## Multi-agent overlap and conflict handling

Loom coordinates concurrent agents at the task, run-intent, and memory layers while leaving local execution and merge enforcement to the host environment.

- **Hard task leases.** `task.pull` and `task.claim` use fenced compare-and-swap leases (a guarded Postgres `UPDATE` or a ClickHouse Keeper fence) so two agents pulling from the same inbox cannot claim the same work item.
- **Live advisory overlap warnings.** Active runs publish touched files, symbols, and 1-hop caller radius via `run.intent` and inspect peers via `run.active`. Writes follow a write-then-read pattern so concurrent writers observe each other. Loom classifies `same_symbol`, `same_path`, `radius (calls)`, `radius (called_by)`, and `trunk_changes` since `base_commit`. This signal is advisory rather than a file lock; two agents working in disjoint files with no shared symbol or 1-hop caller overlap are not flagged.
- **Optimistic concurrency on memory.** `memory.set` and `memory.update` accept `if_match_sha256` and return `409 PRECONDITION_FAILED` when a writer submits a stale digest.
- **Write-time semantic conflicts.** Memory writes compare against active peers in the same namespace and type. Conflicting rows are stored with `status='conflicted'` and `conflict_with` links. Writes that contradict pinned facts fail with `409 PINNED_CONFLICT`. Resolution runs through `conflicts.resolve` or reversible `auto_supersede`.
- **Definition disputes.** Conflicting `definition` rows remain side by side and surface in `memory.definitions.disputes`.
- **Scope boundary.** Loom is the context plane, not a local execution sandbox, worktree manager, or merge arbiter. Local filesystem and shell boundaries, Git worktree custody, automated code-merge arbitration, and branch-protection merge gates belong to the coding harness, Git, and CI. Once a winning change merges, Loom records the superseding decision and rechecks code links against the new head.

Source entry points: `server/tasks/app/run_intent.py`, `server/memory/app/conflicts.py`, `server/memory/app/conflicts_ops.py`, and `server/memory/app/definition_disputes.py`. See [run coordination](run-coordination.md), [conflicts and refusal](../features/memory/conflicts-and-refusal.md), and [runs](../features/runs.md).

## Verification and test map

Every behaviour on this page is covered by unit or integration tests in the repository.

- **Invalidated assumptions and upstream notes:** `tests/integration/test_upstream_notes.py`, `tests/integration/test_upstream_worklist.py`, `tests/unit/test_upstream_state_changes.py`, `tests/integration/test_decision_supersedes_live.py`, `tests/integration/test_link_suggestions.py`, `tests/integration/test_conflict_resolver_ch.py`.
- **Transitive decision dependencies and cascades:** `tests/integration/test_decision_depends_on.py`, `tests/integration/test_memory_chain.py`, `tests/integration/test_decision_cascade.py`, `tests/integration/test_upstream_notes.py`.
- **Bi-temporal reads, decision provenance, and audit chain:** `tests/integration/test_past_time_get.py`, `tests/integration/test_past_time_search.py`, `tests/integration/test_past_time_scenarios.py`, `tests/integration/test_decision_provenance.py`, `tests/integration/test_decision_lineage.py`, `tests/integration/test_decision_origin.py`, `tests/integration/test_decision_review.py`, `tests/integration/test_verify_audit_chain.py`.
- **Divergent Git histories and branch freshness:** `tests/integration/test_memory_code_links.py`, `tests/unit/test_memory_code_links.py`, `tests/unit/test_code_release_branches.py`, `tests/integration/test_code_branch_diff.py`, `tests/unit/test_code_at_commit.py`.
- **Multi-agent leases, overlap warnings, CAS, and conflicts:** `tests/integration/test_tasks_pg.py`, `tests/integration/test_run_intent.py`, `tests/integration/test_plugin_overlap.py`, `tests/integration/test_memory_precondition.py`, `tests/integration/test_memory_conflicts.py`, `tests/integration/test_definition_disputes.py`.

## Related

- [Conflicts and refusal](../features/memory/conflicts-and-refusal.md)
- [History and provenance](../features/memory/history-and-provenance.md)
- [Past-time reads](../features/memory/past-time-reads.md)
- [Link and kind suggestions](../features/memory/link-suggestions.md)
- [Tasks and decisions](../features/tasks-and-decisions.md)
- [Decision lineage](decision-lineage.md)
- [Run coordination](run-coordination.md)
