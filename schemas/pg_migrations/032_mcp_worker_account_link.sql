-- The deadline, in unix seconds, of a person's link in flight: a finish writes the
-- account's row inactive with it before the worker is sent the code, the link clears it
-- as it activates the row, and a pass undoes a row whose deadline has passed
-- (`server/knowledge/workers/worker_account_links.py`,
-- docs/architecture/mcp-source-worker-boundary.md). A row with the deadline set is never
-- active.
--
-- The index holds only the rows of links in flight, for the pass's read. It is built in
-- this file's transaction, which a large table forbids
-- (docs/development/migrations.md, "Postgres migrations"): the first release that
-- carries this table carries this file, so the table is small wherever this file runs.
ALTER TABLE loom.mcp_worker_accounts
    ADD COLUMN IF NOT EXISTS link_until bigint CHECK (link_until IS NULL OR NOT active);

CREATE INDEX IF NOT EXISTS mcp_worker_accounts_linking
    ON loom.mcp_worker_accounts (link_until) WHERE link_until IS NOT NULL;
