-- loom.knowledge_source_cards gains a card's examples: a JSON list of at most five questions
-- the source answers, each with the facet tags it filters by and the fields it relies on
-- (docs/features/knowledge.md, Card examples and field checks). The catalogue leg runs each
-- one as a plain reader of the namespace and flags the card when one finds nothing. Admin
-- text, no memory content. The table is rmt_carry-registered, so an older build's card write
-- keeps the column.
ALTER TABLE loom.knowledge_source_cards
    ADD COLUMN IF NOT EXISTS `examples` String DEFAULT '[]';
