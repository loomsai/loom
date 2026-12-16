-- A link a recheck pass covered, or that a writer inserted under the repository's lease at
-- its checked head. Rows stored before this are 0 and are covered by the next pass.
ALTER TABLE loom.memory_code_links ADD COLUMN IF NOT EXISTS covered UInt8 DEFAULT 0;
