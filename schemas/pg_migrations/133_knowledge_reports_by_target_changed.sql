-- The reports at one address, newest change first: the list at an address
-- (`pg_reports.list_reports`). Built in the file's transaction: the table is new in this
-- release, and the upgrade's boot copies its reports in after the migrations, so the file
-- runs on an empty table.
CREATE INDEX IF NOT EXISTS knowledge_reports_by_target_changed
    ON loom.knowledge_reports (org, namespace, target_kind, target_key, updated_at DESC, report_id);
