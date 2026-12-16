-- The two texts a confirmed disagreement between two definitions was recorded on
-- (docs/features/memory/conflicts-and-refusal.md, `conflicts.resolve`).
--
-- loom.conflict_allowlist.confirmed_sha256_a, confirmed_sha256_b: the served content hash
-- of the definition under `memory_key_a` and of the one under `memory_key_b`, as they read
-- when an administrator confirmed that the two disagree. Such a row holds '' in
-- `content_sha256_a` and `content_sha256_b`, exempts no write and is listed as no
-- exception. '' on every other pair. A build that predates the columns names no value for
-- them, so a pair it writes holds '' and confirms nothing.
ALTER TABLE loom.conflict_allowlist
    ADD COLUMN IF NOT EXISTS `confirmed_sha256_a` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `confirmed_sha256_b` String DEFAULT '';
