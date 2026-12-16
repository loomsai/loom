-- loom.operator_edges.declared_at: when an edge was first declared, to the microsecond;
-- re-affirms, re-points and moves keep it. NULL for edges an older build wrote: the
-- upstream rule then reads created_at. Its number is the kinds gate (KINDS_MIGRATION): a
-- build that runs it carries reserved kind tags through every write.
ALTER TABLE loom.operator_edges
    ADD COLUMN IF NOT EXISTS `declared_at` Nullable(DateTime64(6)) DEFAULT NULL;
