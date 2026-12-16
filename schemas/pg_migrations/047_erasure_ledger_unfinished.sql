-- loom:online-index loom.erasure_ledger_unfinished ON loom.erasure_ledger (org, completed_at)
CREATE INDEX CONCURRENTLY erasure_ledger_unfinished ON loom.erasure_ledger
USING btree (org COLLATE "C", completed_at);
