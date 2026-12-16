-- Whether agents' text writes to a namespace's published documents are held as drafts for a
-- person (docs/features/living-documents.md#agent-drafts): 'off' (the default) or
-- 'agent_drafts'; who set it, when, and through which client (dashboard, cli, http). No
-- document text. A build that predates the columns ignores them and keeps them through
-- server/core/rmt_carry.py; the policy is turned on only once every replica runs this
-- migration.
ALTER TABLE loom.document_rules
    ADD COLUMN IF NOT EXISTS `document_review` Enum8('off' = 0, 'agent_drafts' = 1) DEFAULT 'off',
    ADD COLUMN IF NOT EXISTS `review_set_by` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `review_set_at` Nullable(DateTime64(3)) DEFAULT NULL,
    ADD COLUMN IF NOT EXISTS `review_channel` LowCardinality(String) DEFAULT '';
