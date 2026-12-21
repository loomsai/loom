-- The deployment's model provider configurations under the Postgres authority
-- (server/insights/store/pg_provider_configuration.py): one row per config_id with its
-- sealed envelope and rebuild progress, copied once from the ClickHouse table of the same
-- name, which then stays as it was. A write applies only above the stored row's version,
-- as ReplacingMergeTree(version) keeps the higher one, and bumps the deployment's
-- `providers` generation in its transaction; every process reads the rows again only once
-- that generation moved. No content: ciphertext, ids, states and rebuild cursors.
CREATE TABLE IF NOT EXISTS loom.provider_configuration (
    config_id uuid PRIMARY KEY,
    parent_id uuid NOT NULL,
    state text NOT NULL,
    envelope text NOT NULL,
    progress text NOT NULL DEFAULT '{}',
    error_code text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL,
    version bigint NOT NULL
);
