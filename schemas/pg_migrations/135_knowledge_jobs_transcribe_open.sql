-- loom:online-index loom.knowledge_jobs_transcribe_open ON loom.knowledge_jobs (org, namespace, source_uri, created_at, ingestion_id) WHERE (state = 'pending' OR state = 'processing') AND ((row->>'format') = 'audio' OR (row->>'format') = 'video') AND ((row->>'transcript_sha256') = '' OR (row->>'transcript_sha256') IS NULL)
CREATE INDEX CONCURRENTLY knowledge_jobs_transcribe_open ON loom.knowledge_jobs
USING btree (org COLLATE "C", namespace COLLATE "C", source_uri COLLATE "C", created_at, ingestion_id COLLATE "C")
WHERE (state = 'pending' OR state = 'processing') AND ((row->>'format') = 'audio' OR (row->>'format') = 'video') AND ((row->>'transcript_sha256') = '' OR (row->>'transcript_sha256') IS NULL);
