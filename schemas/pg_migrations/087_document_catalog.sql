-- Under the Postgres authority, the catalog of document originals and who uploaded them
-- (server/knowledge/store/pg_blobs.py). The bytes stay where they were: an object in the
-- bucket, or with no bucket a row of the ClickHouse table loom.document_blobs.
--
-- document_catalog: one row per original, its `location` '' when the bytes are a
-- ClickHouse row. `written_at` is the row's version, restamped by a re-upload; a move to
-- the bucket switches `location` only while `written_at` is the one it read. A restamp
-- changes no indexed column, so the table keeps room for it on the page.
CREATE TABLE IF NOT EXISTS loom.document_catalog (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    sha256 text COLLATE "C" NOT NULL,
    size bigint NOT NULL,
    location text COLLATE "C" NOT NULL DEFAULT '',
    written_at timestamptz(3) NOT NULL,
    PRIMARY KEY (org, namespace, sha256)
) WITH (fillfactor = 90);

-- document_uploaders: one row per end user and object they uploaded ('' for bytes held in
-- ClickHouse). Another upload of the same object restamps `created_at`, so a row's age is
-- its newest upload's, which the sweep and another user's erasure read.
CREATE TABLE IF NOT EXISTS loom.document_uploaders (
    org text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    sha256 text COLLATE "C" NOT NULL,
    location text COLLATE "C" NOT NULL DEFAULT '',
    created_at timestamptz(3) NOT NULL DEFAULT now(),
    PRIMARY KEY (org, user_id, namespace, sha256, location)
);
-- The uploads of an original: the sweep's forget and another user's erasure.
CREATE INDEX IF NOT EXISTS document_uploaders_by_original
    ON loom.document_uploaders (org, namespace, sha256);
