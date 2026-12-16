-- loom.blob_uploads.location: the object an upload stores (the `s3://` location its
-- loom.document_blobs row names), written before the object. A user's erasure keeps
-- every object another user's record locates, so that user's upload of the same bytes,
-- in flight while the erasure runs, keeps its original. '' for an upload whose bytes are
-- a ClickHouse row, and for every record written before this migration or by a build
-- that predates the column: such a record keeps nothing.
ALTER TABLE loom.blob_uploads
    ADD COLUMN IF NOT EXISTS `location` String DEFAULT '';
