-- loom.person_aliases: the extra addresses of a person under the ClickHouse authority
-- (server/auth/alias_rows.py). One row per (org, person, address), rewritten at a higher
-- version by every change. `person` is the person's login handle and `address` an email,
-- both in lower case, so a read by either uses the stored value. `origin` says who entered
-- it: `admin` (an org admin) or `directory`. `state`: `pending` until the person proves the
-- address by signing in with it at the identity provider, admitting nothing; `verified`
-- once proved, when the address is one of the person's verified spellings; `removed`, kept
-- so a later lookup still finds an address that was a person's. A person's rows are deleted
-- by a user erasure. Under the Postgres authority the rows live in Postgres
-- (schemas/pg_migrations/136_person_aliases.sql), the first boot copies these there, and
-- no build reads this table again. Written only once every live process runs this
-- migration (`alias_rows.ALIASES_MIGRATION`): an older build admits by no alias.
CREATE TABLE IF NOT EXISTS loom.person_aliases
(
    `org` LowCardinality(String),
    `person` String,
    `address` String,
    `origin` LowCardinality(String),
    `state` LowCardinality(String),
    `entered_by` String,
    `proved_at` Nullable(DateTime64(3, 'UTC')),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, person, address)
SETTINGS non_replicated_deduplication_window = 1000;
