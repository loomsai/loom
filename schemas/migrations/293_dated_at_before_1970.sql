-- `dated_at` (142_document_source_columns.sql) reads a source date before 1970 as the
-- row's `ingested_at`. Its range check parses at millisecond precision: at second
-- precision ClickHouse 26.8 parses such a date as 1970-01-01 00:00:00, which the check
-- passes. A changed expression is a metadata change: a row stored before it keeps its
-- value until `MATERIALIZE COLUMN dated_at` rewrites it.
ALTER TABLE loom.chunks
    MODIFY COLUMN `dated_at` DateTime MATERIALIZED if(
        parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 3, 'UTC') IS NULL
        OR parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 3, 'UTC') < toDateTime64('1970-01-01 00:00:00', 3, 'UTC')
        OR parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 3, 'UTC') >= toDateTime64('2100-01-01 00:00:00', 3, 'UTC'),
        ingested_at,
        toDateTime(parseDateTime64BestEffortOrNull(JSONExtractString(doc_metadata, 'source_modified_at'), 3, 'UTC')));

ALTER TABLE loom.documents
    MODIFY COLUMN `dated_at` DateTime MATERIALIZED if(
        parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 3, 'UTC') IS NULL
        OR parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 3, 'UTC') < toDateTime64('1970-01-01 00:00:00', 3, 'UTC')
        OR parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 3, 'UTC') >= toDateTime64('2100-01-01 00:00:00', 3, 'UTC'),
        ingested_at,
        toDateTime(parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_modified_at'), 3, 'UTC')));
