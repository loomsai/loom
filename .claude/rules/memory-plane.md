---
paths:
  - "server/memory/**"
  - "server/knowledge/**"
  - "server/erasure/**"
  - "server/identity/app/namespace_snapshot.py"
  - "server/identity/app/namespace_rollback.py"
  - "server/observability/audit.py"
---

# Memory plane

The design, its invariants and the code paths are in [memory architecture](../../docs/architecture/memory-architecture.md); read the section for the op you change.

## Writes

- A new version row of `loom.memory` or `loom.shared` (set, tombstone, restore, touch, `update_by_id`, `bulk_set`, promote, demote) goes through `build_memory_version_row` / `build_embedding_row` in `server/memory/store/rows.py`. Both tables are `ReplacingMergeTree(version)` read with `FINAL`, so a column the new row omits reads as zero for everyone.
- A new column reaches those builders and every projection that feeds them in the same change; a new `loom.memory` column also goes into `loom.memory_versions` and `memory_versions_mv` (`migrations` rule). History, redact and rollback read `loom.memory_versions`, never the merged rows.
- A read of `loom.memory_versions` that returns content (`memory.history`, a point read with a time field) goes through `server/memory/app/past_time.py`: the head check, the erasure fence, the retention window and the refusal probe decide what is served, and a key they drop answers as one that never existed.
- Every write that creates or changes memory leaves its hash-only audit row (`memory.set` and `memory.bulk_set` alike); under Postgres the commit adds a `memory.revision` row per revision.
- `memory.set` and `memory.bulk_set` both run conflict surfacing, the blacklist and the pinned-peer check (a close pinned peer never refuses a `KEY_IDENTIFIED_TYPES` row, and a `JUDGED_ALONE_TYPES` row is judged against no peer) before the insert; a new write path that skips any of them is a bug ([conflicts and refusal](../../docs/features/memory/conflicts-and-refusal.md)).
- `memory.set` / `memory.update_by_id` honour `if_match_sha256`; the current hash rides `memory.get` / `memory.get_by_id`.
- `namespace.snapshot` / `restore` carry `version`, `content_sha256` and the attestation columns; a restore never strips `verified_by`.
- Working memory (`working_memory.*`) is not embedded or ranked; a durable fact goes through `memory.set`.
- A change to `server/memory/domain/extraction_prompts.py`, `server/memory/domain/durable_facts.py`, `server/memory/app/durability_verifier.py` or `server/memory/app/extract/` pastes a `make bench-capture-precision` report (before and after) in its PR body; the run spends provider money, so ask the owner first (`loom-bench`).

## Ranking

- Change a similarity gate or rank weight only with a paired benchmark (`loom-bench`). With adaptive thresholds on (the default), the gates come from the embedder's own distribution at boot (`server/memory/app/embedder_calibration.py`); the scalar settings are the fallback.
- `memory.search_trace` scores the vector leg alone (no fusion, assembly or reranker); to explain a served rank, read `memory.search` with `explain=true`, whose `score_components` carry each component and a reranker's moves.

## Deletion and erasure

- No TTL, retention sweep or cleanup removes durable memory (`loom.memory`, `loom.shared`, `loom.memory_versions`) its writer did not ask to remove, except the memory retention window, off by default, that the operator (`retention_memory_days`) or a namespace's administrator (`retention_days`) sets: it removes a key from `loom.memory` and its versions from `loom.memory_versions` (`server/storage/retention_overrides.py`). The decision cascade is the extractor contracting its own rows when their document left every read: it retires (no content refusal) or, for a privacy removal, purges the extractor's unfrozen decisions, and keeps every row a person stood behind (`docs/architecture/decision-lineage.md`). A cache, queue or trace that copies content may expire.
- A table that can hold memory content gets an erasure saga step and a `Substrate(...)` row in `server/erasure/store/census.py::_CENSUS`; a step with no census row goes in `STEP_ONLY_TABLES`, a table with no memory content in `NO_MEMORY_CONTENT`, each with its reason.
- The saga fails closed: a backend that cannot confirm a deletion records `failed`, and the final residue census fails the saga on any row in scope, a tombstoned one too ([erasure saga](../../docs/architecture/memory-architecture.md#erasure-saga)).
