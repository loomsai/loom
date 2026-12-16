-- Whether new shared content in the namespace waits for independent review
-- (docs/features/memory/writing.md): '' is off, the value of a row that never set it, and
-- 'independent' refuses new shared content from a writer who is not a person. Any other
-- value reads as on. It holds a rule's name, never content.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `review_policy` LowCardinality(String) DEFAULT '';
