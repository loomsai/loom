-- Who wrote each turn of a map: `person`, `bot` (an integration, app or webhook account) or
-- `agent`, aligned with `turn_speaker`. A row a build without the column wrote holds [], and a
-- reader serves '' (unknown) for every turn of a row whose array does not match its turns; the
-- next write of the document fills it. An author kind, no content and no identifier: the
-- table's erasure steps cover it with the row. The sort key and the engine are unchanged.
ALTER TABLE loom.discussion_turns
    ADD COLUMN IF NOT EXISTS `turn_author_kind` Array(LowCardinality(String)) DEFAULT []
    AFTER `turn_permalink`;
