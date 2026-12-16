-- A document's source link and its date, as columns
-- (docs/features/knowledge.md, docs/architecture/clickhouse.md).
--
-- loom.documents.source_link: the `source_link` key of `metadata`; '' for none.
-- loom.documents.dated_at, loom.chunks.dated_at: the `source_modified_at` key of the
-- document's metadata as a UTC time when it reads as one from 1970-01-01 up to
-- 2100-01-01, else the row's `ingested_at`. A value that is no time, or one outside
-- that range, reads as the write time and never fails an insert.
--
-- The values are stored once, in the metadata. The columns are MATERIALIZED: no writer
-- names them, so a build that predates them inserts as before and ClickHouse computes
-- them. A part written before this migration computes them on read until a merge
-- writes them.
ALTER TABLE loom.chunks
    ADD COLUMN IF NOT EXISTS `dated_at` DateTime MATERIALIZED if(
        parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 0, 'UTC') IS NULL
        OR parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 0, 'UTC') < toDateTime64('1970-01-01 00:00:00', 0, 'UTC')
        OR parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 0, 'UTC') >= toDateTime64('2100-01-01 00:00:00', 0, 'UTC'),
        ingested_at,
        toDateTime(parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 0, 'UTC')));

ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS `source_link` String MATERIALIZED JSONExtractString(metadata, 'source_link'),
    ADD COLUMN IF NOT EXISTS `dated_at` DateTime MATERIALIZED if(
        parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 0, 'UTC') IS NULL
        OR parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 0, 'UTC') < toDateTime64('1970-01-01 00:00:00', 0, 'UTC')
        OR parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 0, 'UTC') >= toDateTime64('2100-01-01 00:00:00', 0, 'UTC'),
        ingested_at,
        toDateTime(parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 0, 'UTC')));
