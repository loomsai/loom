-- Relation fields of `relation_verb` entries (docs/architecture/links.md#relation-registry);
-- writes of them wait for every live replica to run this file (RELATION_REGISTRY_MIGRATION);
-- memory verbs ignore them. The table holds no memory content (census NO_MEMORY_CONTENT).
ALTER TABLE loom.namespace_ontology
    -- the relation's name as read from the other end: '' for none, its own name if symmetric
    ADD COLUMN IF NOT EXISTS `inverse` String DEFAULT '',
    -- the canonical direction as endpoint types: '' (as stated) or '<from type>-><to type>'
    ADD COLUMN IF NOT EXISTS `direction` String DEFAULT '',
    -- '' (the source's trust policy decides) | strong | lead
    ADD COLUMN IF NOT EXISTS `authority_class` LowCardinality(String) DEFAULT '',
    -- endpoint types allowed at each end (item, item:<kind>, entity, entity:<kind>); [] = any
    ADD COLUMN IF NOT EXISTS `from_types` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `to_types` Array(String) DEFAULT [],
    -- JSON: [{"name", "type", "enum"?, "required"?}], at most knowledge_relation_attributes_max
    ADD COLUMN IF NOT EXISTS `attributes` String DEFAULT '[]',
    -- upstream spellings stored under this name
    ADD COLUMN IF NOT EXISTS `aliases` Array(String) DEFAULT [];
