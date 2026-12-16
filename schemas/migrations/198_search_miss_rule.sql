-- The rule a miss was recorded under (docs/architecture/knowledge-gaps.md). 1: written
-- by a build in which a request that read a per-reader mirror records no miss, so the
-- row does not depend on what a mirror held for its asker. 0: a row from a build that
-- does not state the rule. The curator counts only rows that read 1 in a namespace
-- with a mirrored source.
ALTER TABLE loom.search_misses
    ADD COLUMN IF NOT EXISTS `recorded_rule` UInt8 DEFAULT 0;
