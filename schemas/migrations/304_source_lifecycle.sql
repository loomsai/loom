-- An archived source or namespace: the date it is archived from and what replaces it.
-- Archiving stops no sync; a search labels the archived hits and, on request, ranks them
-- lower or leaves them out (docs/features/knowledge.md, Archived sources).

-- A source card's archive date and the sources that replace it ('name' in the card's
-- namespace, or 'namespace/name'). The card table carries columns a build does not know
-- through its writes (rmt_carry), so an older build's card write keeps them.
ALTER TABLE loom.knowledge_source_cards ADD COLUMN IF NOT EXISTS `archived_on` Nullable(Date);
ALTER TABLE loom.knowledge_source_cards ADD COLUMN IF NOT EXISTS `preferred_sources` Array(String) DEFAULT [];

-- A namespace's archive date, the namespaces that replace it and the factor a down-ranked
-- hit of it is multiplied by (NULL: the deployment's setting). An older build's
-- namespace.register writes the registry row without them, which resets them, so they are
-- written only once every live replica runs this migration
-- (namespace_lifecycle.LIFECYCLE_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `archived_on` Nullable(Date);
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `preferred_namespaces` Array(String) DEFAULT [];
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `archived_down_rank_factor` Nullable(Float32);
