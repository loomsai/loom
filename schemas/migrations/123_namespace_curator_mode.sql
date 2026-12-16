-- Whether the curator's scheduled pass reads the namespace (docs/architecture/curator.md):
-- 'off' or 'findings', set by a namespace admin with namespace.register. '' is a row that
-- never set it and reads as off. It holds a mode's name, never content.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `curator_mode` LowCardinality(String) DEFAULT '';
