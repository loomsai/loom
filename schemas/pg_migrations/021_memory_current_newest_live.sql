-- loom:online-index loom.memory_current_newest_live ON loom.memory_current (org, namespace, memory_key, (row->>'updated_at'), seq, user_id, session_id) WHERE (row->>'tombstoned_at') IS NULL
CREATE INDEX CONCURRENTLY memory_current_newest_live ON loom.memory_current
USING btree (org COLLATE "C", namespace COLLATE "C", memory_key COLLATE "C", (row->>'updated_at') COLLATE "C", seq, user_id COLLATE "C", session_id COLLATE "C")
WHERE (row->>'tombstoned_at') IS NULL;
