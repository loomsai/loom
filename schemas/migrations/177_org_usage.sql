-- Each org's live memories and live knowledge sources as the `org_usage_measure` worker
-- last counted them, with the ClickHouse authority (`server/core/org_quota.py`). A pass
-- writes a row for each org whose counts changed and one row with org '' that marks the
-- pass: an org with no newer row of its own was counted then at the counts its row holds.
CREATE TABLE IF NOT EXISTS loom.org_usage
(
    org String,
    memories UInt64,
    documents UInt64,
    measured_at DateTime64(3),
    version UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY org
SETTINGS non_replicated_deduplication_window = 1000;
