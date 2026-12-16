-- A namespace's skills (server/identity/app/skill_save.py, `skill.save`): a
-- skill folder, a SKILL.md and the text files beside it, kept as numbered
-- revisions.
--
-- One row per act on a skill, never a state. `save` stores a revision with its
-- text; `publish` and `reject` decide one; `archive` stops the skill being
-- served; `delete` voids a revision, or with an empty hash every revision up
-- to its number. server/identity/domain/skill_state.py folds the rows of one
-- name into what is served, which revision is the open draft and which
-- numbers come next. No row is updated or written twice, and a build that
-- predates this table never reads it.
CREATE TABLE IF NOT EXISTS loom.skills
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `name` String,
    -- The order of acts on one skill.
    `seq` UInt32,
    -- save | publish | reject | archive | delete. A string: a later act is a
    -- value, and a build that does not know it serves nothing.
    `act` LowCardinality(String),
    -- The revision saved, decided or deleted, and its hash; the hash is empty
    -- on a delete of the whole skill.
    `revision` UInt32,
    `content_sha256` String,
    -- Frontmatter values, on save rows; a publish row copies them.
    `description` String,
    `listed` UInt8 DEFAULT 1,
    -- SKILL.md, and the files beside it as path -> text; save rows only.
    `content` String CODEC(ZSTD(3)),
    `files` Map(String, String) CODEC(ZSTD(3)),
    -- The operation and tool names the save's check took from the text, and
    -- the principals a reviewer may not be; save rows only.
    `op_names` Array(String),
    `contributors` Array(String),
    `note` String,
    -- JSON: where the files come from.
    `origin` String CODEC(ZSTD(3)),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    -- The build that wrote the row.
    `build_commit` LowCardinality(String),
    -- Order is `seq`; nothing reads a finer time.
    `at` DateTime
)
ENGINE = MergeTree
ORDER BY (org, namespace, name, seq)
SETTINGS non_replicated_deduplication_window = 1000;
