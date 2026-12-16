-- A document's own switch for automatic anchors (knowledge.update_metadata auto_anchors):
-- 1 turns them off. Every write carries it from the row it replaces; a build that predates
-- the column keeps it through server/core/rmt_carry.py.
ALTER TABLE loom.documents ADD COLUMN IF NOT EXISTS `auto_anchors_off` UInt8 DEFAULT 0;
