-- Why a document was removed for good and who asked: on an exclusion rule (a `document`
-- rule's), and on the change row a source removal with its documents writes (cause
-- `source_removed`). `reason` is one of privacy, legal, quality or other; `requester` is an
-- email address or a Loom principal, identity data a user erasure blanks
-- (source_rules.blank_requester). A rule with a requester, a change of cause
-- `source_removed` and a removal record of that cause are written only once every live
-- process runs this version (`PRIVACY_REMOVAL_MIGRATION` in
-- server/knowledge/domain/removals.py): an older build rewrites a rule row without the
-- columns, reads the cause as an unreadable change, and does not count it as a privacy
-- removal.
ALTER TABLE loom.knowledge_source_rules
    ADD COLUMN IF NOT EXISTS reason String DEFAULT '',
    ADD COLUMN IF NOT EXISTS requester String DEFAULT '';
ALTER TABLE loom.knowledge_source_changes
    ADD COLUMN IF NOT EXISTS reason String DEFAULT '',
    ADD COLUMN IF NOT EXISTS requester String DEFAULT '';
