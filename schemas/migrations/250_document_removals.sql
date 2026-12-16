-- Removal records: a document removed for privacy (retention, store deletion, an exclusion
-- rule, a channel change, an opt-out, an erasure), a candidate a pending change counts,
-- or a removal a legal hold deferred (docs/architecture/decision-lineage.md, "Purge").
-- Address, hash, cause, item time and type, hold numbers: no title and no text. Finished
-- rows are deleted by key 120 days after changed_at, past the 89-day restore window, by
-- the knowledge_document_purge worker; no TTL, which could bring an older version of a
-- key back as the FINAL winner. One open record (candidate or deferred) per address and
-- cause. No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.document_removals
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- sha256 of source_uri (removal_audit.address_sha256)
    `address_sha256` FixedString(64),
    -- removals.removal_id_for(change or pass, address); 'hold:<cause>' for a restorable
    -- deferral (removals.deferral_id); kept when an open record becomes removed
    `removal_id` String,
    `source_uri` String,
    -- the head's doc_id when recorded
    `doc_id` UUID,
    -- privacy | restorable
    `kind` LowCardinality(String),
    `cause` LowCardinality(String),
    -- candidate | deferred | removed | purged | cancelled
    `state` LowCardinality(String),
    `source_name` LowCardinality(String) DEFAULT '',
    `item_type` LowCardinality(String),
    `item_time` Nullable(DateTime64(3, 'UTC')),
    `hold_ids` Array(UInt32) DEFAULT [],
    `change_id` String DEFAULT '',
    `rule_id` String DEFAULT '',
    `pass_id` String DEFAULT '',
    `deletes_at` Nullable(DateTime64(3, 'UTC')),
    `actor` String DEFAULT '',
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `changed_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64,
    INDEX state_set state TYPE set(8) GRANULARITY 4,
    INDEX changed_minmax changed_at TYPE minmax GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, address_sha256, removal_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
