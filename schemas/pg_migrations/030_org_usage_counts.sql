-- Each org's live memory heads and live knowledge sources under the Postgres authority
-- (`server/core/usage_counts.py`): a commit that changes how many an org holds adds its net
-- change to one of 16 shard rows in its own transaction, so the org's count is sum(n) over
-- its rows of the unit. `counted_at`, on shard 0 only, is when the `org_usage_recount`
-- worker last counted the org: until then its limit is not checked.
CREATE TABLE IF NOT EXISTS loom.org_usage_counts (
    org text COLLATE "C" NOT NULL,
    unit text COLLATE "C" NOT NULL CHECK (unit IN ('memories', 'documents')),
    shard smallint NOT NULL,
    n bigint NOT NULL,
    counted_at timestamptz,
    PRIMARY KEY (org, unit, shard)
);
-- The pairs the recount takes next, oldest count first: every pair has a shard-0 row, which
-- its first commit writes. n is not indexed, so a commit's update of it stays a HOT update.
CREATE INDEX IF NOT EXISTS org_usage_counts_due
    ON loom.org_usage_counts (counted_at NULLS FIRST, org, unit) WHERE shard = 0;
