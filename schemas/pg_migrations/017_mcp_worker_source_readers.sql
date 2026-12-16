CREATE SEQUENCE IF NOT EXISTS loom.mcp_worker_source_reader_generations AS bigint;

CREATE TABLE IF NOT EXISTS loom.mcp_worker_source_readers (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL DEFAULT '-' CHECK (user_id = '-'),
    subject text COLLATE "C" NOT NULL CHECK (length(subject) BETWEEN 1 AND 255 AND subject <> '-'),
    agent text COLLATE "C" NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    actor text NOT NULL,
    source_class text NOT NULL,
    source_id uuid NOT NULL CHECK (source_id <> '00000000-0000-0000-0000-000000000000'),
    selection_generation bigint NOT NULL CHECK (selection_generation > 0),
    connection_id uuid NOT NULL CHECK (connection_id <> '00000000-0000-0000-0000-000000000000'),
    connection_generation bigint NOT NULL CHECK (connection_generation > 0),
    link_generation bigint NOT NULL CHECK (link_generation > 0),
    active boolean NOT NULL,
    -- Owner deletion keeps a link written at or after a reactivation cutoff.
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (org, namespace, source_id, subject)
);

CREATE INDEX IF NOT EXISTS mcp_worker_source_readers_by_subject
    ON loom.mcp_worker_source_readers (subject, org, namespace);
