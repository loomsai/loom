-- An audio or video job's transcript and its media facts. transcript_sha256: the stored
-- transcript (the transcript upload form) the transcriber returned; '' until it did. The
-- ingest queue never offers an audio or video job with it empty, and the transcribe queue
-- offers only those. media: JSON of domain.media.MediaJob (the decoded seconds, what
-- transcribed it and what the transcript lacks, the bound a too_long or too_large end met);
-- '' for every other job.
ALTER TABLE loom.knowledge_ingestions
    ADD COLUMN IF NOT EXISTS transcript_sha256 String DEFAULT '' AFTER artifact_sha256,
    ADD COLUMN IF NOT EXISTS media String DEFAULT '' AFTER transcript_sha256;
