-- The client a read named: the request's named consumer (the token's `consumer` claim,
-- else the request's `consumer`). Empty: the request named none. A row stored without
-- the column reads as empty, and a count of served reads takes it.
ALTER TABLE loom.read_receipts ADD COLUMN IF NOT EXISTS `consumer` LowCardinality(String) DEFAULT '';
