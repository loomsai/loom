-- Under the Postgres authority, the knowledge reports
-- (docs/architecture/knowledge-reports.md; server/knowledge/store/pg_reports.py): one row
-- per report, its head, changed in place by an update conditional on the version it read.
-- Text columns sort as ClickHouse compares bytes (COLLATE "C"). The reporter's and the
-- maintainers' words (`problem`, `suggested_correction`, `reason`, `resolution_revision`)
-- hold json.dumps of their text, so a NUL a report's words may hold round-trips; `search`
-- and `resolution_action` are the ASCII JSON text the writer stores, unwrapped and never
-- jsonb. `person_keys` holds '<org>/<name>' for each name the user erasure reads
-- (`reporter`, `user_id`, `assignee`, `reason_by`, `written_by`, lower-cased, '' and '-'
-- left out), written with those columns on every write. `copied_at` is set by the first
-- boot's copy of a ClickHouse row, by no writer. Every update changes `updated_at`, which
-- the queue indexes hold, so no update is HOT: fillfactor 90 keeps a row's new version on
-- its page, and a small scale factor renews the visibility map of the open rows the
-- index-only reads walk.
CREATE TABLE IF NOT EXISTS loom.knowledge_reports (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    agent text COLLATE "C" NOT NULL DEFAULT '-',
    user_id text COLLATE "C" NOT NULL DEFAULT '-',
    session_id text COLLATE "C" NOT NULL DEFAULT '-',
    report_id text COLLATE "C" NOT NULL,
    version bigint NOT NULL CHECK (version >= 0),
    kind text COLLATE "C" NOT NULL
        CHECK (kind IN ('missing', 'incorrect', 'outdated', 'remove')),
    state text COLLATE "C" NOT NULL
        CHECK (state IN ('open', 'taken', 'needs_evidence', 'resolved', 'dismissed')),
    target_kind text COLLATE "C" NOT NULL DEFAULT ''
        CHECK (target_kind IN ('', 'memory', 'document')),
    target_key text COLLATE "C" NOT NULL DEFAULT '',
    target_version bigint NOT NULL DEFAULT 0 CHECK (target_version >= 0),
    target_sha256 text COLLATE "C" NOT NULL DEFAULT '',
    target_copy text COLLATE "C" NOT NULL DEFAULT '',
    problem text NOT NULL,
    suggested_correction text NOT NULL DEFAULT '""',
    run_id text COLLATE "C" NOT NULL DEFAULT '',
    evidence text[] COLLATE "C" NOT NULL DEFAULT '{}',
    related text[] COLLATE "C" NOT NULL DEFAULT '{}',
    reporter text COLLATE "C" NOT NULL,
    assignee text COLLATE "C" NOT NULL DEFAULT '',
    reason text NOT NULL DEFAULT '""',
    reason_by text COLLATE "C" NOT NULL DEFAULT '',
    resolution_revision text NOT NULL DEFAULT '""',
    resolution_kind text COLLATE "C" NOT NULL DEFAULT '',
    resolution_key text COLLATE "C" NOT NULL DEFAULT '',
    resolution_agent text COLLATE "C" NOT NULL DEFAULT '',
    search text NOT NULL DEFAULT '',
    resolution_action text NOT NULL DEFAULT '',
    remove_what text COLLATE "C" NOT NULL DEFAULT ''
        CHECK (remove_what IN ('', 'item', 'my_words')),
    actor text COLLATE "C" NOT NULL DEFAULT '',
    written_by text COLLATE "C" NOT NULL DEFAULT '',
    source_class text COLLATE "C" NOT NULL DEFAULT '',
    created_at timestamptz(3) NOT NULL,
    updated_at timestamptz(3) NOT NULL,
    person_keys text[] COLLATE "C" NOT NULL DEFAULT '{}',
    copied_at timestamptz,
    PRIMARY KEY (org, namespace, report_id)
) WITH (
    fillfactor = 90,
    autovacuum_vacuum_scale_factor = 0.02,
    autovacuum_vacuum_insert_scale_factor = 0.02,
    autovacuum_analyze_scale_factor = 0.02
);
-- The queue, newest change first.
CREATE INDEX IF NOT EXISTS knowledge_reports_queue
    ON loom.knowledge_reports (org, namespace, updated_at DESC, report_id);
-- A reporter's reports, newest change first: every list a non-admin reads.
CREATE INDEX IF NOT EXISTS knowledge_reports_by_reporter
    ON loom.knowledge_reports (org, namespace, reporter, updated_at DESC, report_id);
-- An assignee's reports, newest change first.
CREATE INDEX IF NOT EXISTS knowledge_reports_by_assignee
    ON loom.knowledge_reports (org, namespace, assignee, updated_at DESC, report_id)
    WHERE assignee <> '';
-- The reports at one address, newest filed first, with the copy each is about.
CREATE INDEX IF NOT EXISTS knowledge_reports_by_target
    ON loom.knowledge_reports (org, namespace, target_kind, target_key, created_at DESC, report_id)
    INCLUDE (target_copy);
-- The targeted reports, newest filed first: the fold by target.
CREATE INDEX IF NOT EXISTS knowledge_reports_targeted
    ON loom.knowledge_reports (org, namespace, created_at DESC, report_id)
    WHERE target_kind <> '';
-- A reporter's targeted reports, newest filed first: a non-admin's fold.
CREATE INDEX IF NOT EXISTS knowledge_reports_reporter_targeted
    ON loom.knowledge_reports (org, namespace, reporter, created_at DESC, report_id)
    WHERE target_kind <> '';
-- The open reports, oldest filed first, with what the counts and the worklist filter on, so
-- those reads fetch no heap row.
CREATE INDEX IF NOT EXISTS knowledge_reports_open
    ON loom.knowledge_reports (org, namespace, created_at, report_id)
    INCLUDE (kind, target_kind, state)
    WHERE state IN ('open', 'taken', 'needs_evidence');
-- The open reports, newest change first: the dashboard's starting queue.
CREATE INDEX IF NOT EXISTS knowledge_reports_open_queue
    ON loom.knowledge_reports (org, namespace, updated_at DESC, report_id)
    WHERE state IN ('open', 'taken', 'needs_evidence');
-- The open targeted reports, newest filed first, with their kind.
CREATE INDEX IF NOT EXISTS knowledge_reports_open_targeted
    ON loom.knowledge_reports (org, namespace, created_at DESC, report_id)
    INCLUDE (kind)
    WHERE state IN ('open', 'taken', 'needs_evidence') AND target_kind <> '';
-- The removal requests an admin or an erasure holds taken, in id order.
CREATE INDEX IF NOT EXISTS knowledge_reports_taken_removals
    ON loom.knowledge_reports (org, namespace, report_id)
    WHERE kind = 'remove' AND state = 'taken';
-- A user erasure's rows: those whose `person_keys` hold one of the user's spellings. A GIN
-- index cannot lead with `org`, so each key carries it.
CREATE INDEX IF NOT EXISTS knowledge_reports_person_keys
    ON loom.knowledge_reports USING gin (person_keys);
