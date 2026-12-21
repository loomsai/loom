-- How each document removal or retirement was decided (server/knowledge/domain/removals.py
-- MECHANISMS): `mechanism` names the decision (a listing, the item's own lookup, a feed's
-- report, a scope change, retention, a rule, ...); for a listing, `listing_count` and
-- `listing_digest` give its size and the sha256 over its sorted item ids; `profile_digest`
-- is the reader profile the source runs under, '' for none. A record a build before this
-- one wrote reads '' and 0: a hold's release finishes it with its cause's mechanism
-- (MECHANISM_OF_CAUSE). Counts and hashes only, never a title or text.
ALTER TABLE loom.document_removals
    ADD COLUMN IF NOT EXISTS `mechanism` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `listing_count` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `listing_digest` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `profile_digest` String DEFAULT '';
