CREATE TABLE IF NOT EXISTS loom.mcp_worker_enrollment_challenges (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    agent text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL DEFAULT '-' CHECK (user_id = '-'),
    subject text COLLATE "C" NOT NULL CHECK (length(subject) BETWEEN 1 AND 255 AND subject <> '-'),
    session_id text COLLATE "C" NOT NULL,
    actor text NOT NULL,
    source_class text NOT NULL,
    worker_id uuid NOT NULL CHECK (worker_id <> '00000000-0000-0000-0000-000000000000'),
    profile_digest text COLLATE "C" NOT NULL CHECK (profile_digest ~ '^[0-9a-f]{64}$'),
    connection_id uuid NOT NULL CHECK (connection_id <> '00000000-0000-0000-0000-000000000000'),
    generation bigint NOT NULL CHECK (generation > 0),
    nonce uuid NOT NULL CHECK (nonce <> '00000000-0000-0000-0000-000000000000'),
    issued_at bigint NOT NULL CHECK (issued_at >= 0),
    expires_at bigint NOT NULL CHECK (expires_at - issued_at BETWEEN 1 AND 120),
    consumed boolean NOT NULL DEFAULT false,
    PRIMARY KEY (org, nonce)
);

CREATE INDEX IF NOT EXISTS mcp_worker_enrollment_challenges_active_connection
    ON loom.mcp_worker_enrollment_challenges (org, connection_id, expires_at) WHERE NOT consumed;

-- Owner erasure reads a sign-in subject's rows in every namespace, and SCIM deletion
-- in every org.
CREATE INDEX IF NOT EXISTS mcp_worker_enrollment_challenges_by_subject
    ON loom.mcp_worker_enrollment_challenges (subject, org, namespace);

-- Namespace erasure and the in-use check read a collection's rows.
CREATE INDEX IF NOT EXISTS mcp_worker_enrollment_challenges_by_namespace
    ON loom.mcp_worker_enrollment_challenges (org, namespace);

CREATE TABLE IF NOT EXISTS loom.mcp_worker_accounts (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    agent text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL DEFAULT '-' CHECK (user_id = '-'),
    subject text COLLATE "C" NOT NULL CHECK (length(subject) BETWEEN 1 AND 255 AND subject <> '-'),
    session_id text COLLATE "C" NOT NULL,
    actor text NOT NULL,
    source_class text NOT NULL,
    worker_id uuid NOT NULL CHECK (worker_id <> '00000000-0000-0000-0000-000000000000'),
    profile_digest text COLLATE "C" NOT NULL CHECK (profile_digest ~ '^[0-9a-f]{64}$'),
    connection_id uuid NOT NULL CHECK (connection_id <> '00000000-0000-0000-0000-000000000000'),
    generation bigint NOT NULL CHECK (generation > 0),
    resource_space text COLLATE "C" CHECK (resource_space ~ '^[0-9a-f]{64}$'),
    active boolean NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (org, connection_id)
);

CREATE INDEX IF NOT EXISTS mcp_worker_accounts_by_subject
    ON loom.mcp_worker_accounts (subject, org, namespace);

CREATE INDEX IF NOT EXISTS mcp_worker_accounts_by_namespace
    ON loom.mcp_worker_accounts (org, namespace);
