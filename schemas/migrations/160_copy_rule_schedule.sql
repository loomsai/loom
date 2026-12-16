-- A copy rule's schedule and its owner's consent to it
-- (docs/architecture/copy-rules.md#schedule).
--
-- loom.memory_copy_rules.schedule_hours: how often the rule may run unattended, in
-- hours; 0 for no schedule. schedule_revision: the rule's revision the owner previewed
-- and consented to; a schedule is live only while the rule is at that revision.
-- schedule_consented_at: when that consent was stored. Every stored rule reads no
-- schedule. A build one release behind writes a rule's row without the three columns,
-- which stores their defaults and so ends the schedule.
ALTER TABLE loom.memory_copy_rules
    ADD COLUMN IF NOT EXISTS `schedule_hours` UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `schedule_revision` UInt32 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `schedule_consented_at` Nullable(DateTime64(3)) DEFAULT NULL;
