-- The two texts an allowed pair of definitions was decided on
-- (docs/features/memory/conflicts-and-refusal.md, `conflicts.resolve`).
--
-- loom.conflict_allowlist.content_sha256_a, content_sha256_b: the served content hash of
-- the definition under `memory_key_a` and of the one under `memory_key_b`, as they read
-- when an administrator recorded that both apply. '' on a pair allowed while resolving a
-- conflict, which is bound to no text. A build that predates the columns names no value
-- for them, so a pair it writes holds '' and allows no definition dispute.
ALTER TABLE loom.conflict_allowlist
    ADD COLUMN IF NOT EXISTS `content_sha256_a` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `content_sha256_b` String DEFAULT '';
