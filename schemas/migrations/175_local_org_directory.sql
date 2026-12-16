-- The org directory and org admins of a deployment with no router: LOOM_CELL unset, under
-- the ClickHouse authority (`server/auth/local_orgs.py`, `server/core/org_admins.py`;
-- docs/architecture/cells.md, "Owner claims"). A cell's are Postgres's loom.orgs and
-- loom.org_admins. Each row is written at its next version under the org's lease.
CREATE TABLE IF NOT EXISTS loom.org_directory
(
    org String,
    display_name String,
    origin LowCardinality(String),
    -- hex; the owner claim's hash is '' when no claim is live
    request_hash String,
    owner_claim_sha256 String,
    owner_claim_expires_at Nullable(DateTime64(3)),
    owner_claim_version UInt32,
    claimed_at Nullable(DateTime64(3)),
    created_at DateTime64(3),
    updated_at DateTime64(3),
    version UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY org
SETTINGS non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.org_admins
(
    org String,
    subject String,
    granted_at DateTime64(3),
    revoked_at Nullable(DateTime64(3)),
    version UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, subject)
SETTINGS non_replicated_deduplication_window = 1000;
