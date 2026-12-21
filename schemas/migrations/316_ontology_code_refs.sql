-- One row per code ref of an accepted ontology entry (docs/architecture/team-vocabulary.md).
-- The follow columns have the names, types and meanings of loom.memory_code_links, so the
-- anchor-follow engine follows it as it follows memory links and document anchors. Keyed
-- by the repository's trunk code namespace and the code's place, the engine's reads
-- ("which refs are on these paths") are point ranges; a per-entry or per-namespace read
-- finds its keys without FINAL through the namespace bloom index, then reads them under
-- FINAL by key. Rows move in the key when the code moves: the old place is tombstoned at
-- a higher version. Every write is made under the repository's lease
-- ontology-refs:{org}:{code_namespace}.
-- Holds admin-declared code refs, their follow state, copies of the referenced code's
-- declaration heads and member lines (*_signature, members_*), and an admin's
-- confirmation note; no memory content. The erasure of a code namespace (a repository's
-- retirement, or a namespace erasure) deletes the rows anchored in it (saga step
-- ontology_code_refs.purge, census keyed on code_namespace). No build before this one
-- reads or writes it; a register writes code refs once every live replica runs this file
-- (CODE_REFS_MIGRATION).
CREATE TABLE IF NOT EXISTS loom.ontology_code_refs
(
    `org` LowCardinality(String),
    -- the repository's trunk code namespace
    `code_namespace` LowCardinality(String),
    -- where the code is now
    `path` String,
    -- the symbol's qualified name now; '' for a file ref
    `qualified_name` String,
    `namespace` LowCardinality(String),
    -- the entry: entity_type | relation_verb | attribute, and its name
    `kind` LowCardinality(String),
    `name` String,
    -- first 16 hex of sha256 of `declared`: the ref's identity within its entry
    `ref_key` String,
    -- the declared ref, id form '<repo_id>:<path>[#<symbol>]', as the entry stores it
    `declared` String,
    `repo_id` String,
    -- identity tuple; an admin declaration has no agent, user or session
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- the subject whose register declared it
    `actor` String DEFAULT '',
    -- the index's kind at anchoring: class, table, function, ...; '' for a file ref
    `symbol_kind` LowCardinality(String) DEFAULT '',
    `def_kind` Enum8('' = 0, 'leaf' = 1, 'container' = 2, 'file' = 3) DEFAULT '',
    -- follow columns, as loom.memory_code_links
    `body_hash` String DEFAULT '',
    `checked_hash` String DEFAULT '',
    `start_line` UInt32 DEFAULT 0,
    `end_line` UInt32 DEFAULT 0,
    `state` Enum8('fresh' = 1, 'moved' = 2, 'changed' = 3, 'missing' = 4, 'pending' = 5, 'unresolved' = 6),
    `checked_commit` String DEFAULT '',
    `checked_path` String DEFAULT '',
    `anchored_commit` String DEFAULT '',
    `anchored_path` String DEFAULT '',
    `anchored_hash` String DEFAULT '',
    `anchored_name` String DEFAULT '',
    `baseline_commit` String DEFAULT '',
    `baseline_path` String DEFAULT '',
    `baseline_name` String DEFAULT '',
    `changed_since` String DEFAULT '',
    `former` Array(Tuple(
        path String,
        name String,
        hash String,
        baseline_commit String,
        baseline_path String,
        baseline_name String)) DEFAULT [],
    `carried` UInt8 DEFAULT 0,
    `covered` UInt8 DEFAULT 0,
    `fingerprint_version` LowCardinality(String) DEFAULT '',
    -- the version of code.domain.symbol_prints' rules: which prints the row holds
    -- (members_sig among them from version 1) and how a path without a tree-sitter
    -- grammar is printed; 0 for a row never printed
    `prints_version` UInt16 DEFAULT 0,
    `checked_at` DateTime64(3) DEFAULT now64(3),
    -- prints at the baseline and at the last check: Definition.sig_hash, doc_blind_hash,
    -- own_hash where the path's language has a grammar, else code.domain.symbol_prints
    `sig_hash` String DEFAULT '',
    `checked_sig_hash` String DEFAULT '',
    `doc_blind_hash` String DEFAULT '',
    `checked_doc_blind_hash` String DEFAULT '',
    `own_hash` String DEFAULT '',
    `checked_own_hash` String DEFAULT '',
    -- a container's direct members, each its bare name and head (the tokens before its
    -- body, all of them for a field), fingerprinted in source order: Definition.members_sig
    -- where the path's language has a grammar, else code.domain.symbol_prints; '' for a leaf
    `members_sig_hash` String DEFAULT '',
    `checked_members_sig_hash` String DEFAULT '',
    -- a Changed row's kind of change: its head; a container's or a model's members; a SQL
    -- table's or view's columns
    `change_kind` Enum8('' = 0, 'signature' = 1, 'members' = 2, 'columns' = 3) DEFAULT '',
    -- what readers are told; written by every writer from the follow state
    `shown_state` Enum8('pending' = 1, 'current' = 2, 'renamed' = 3, 'changed' = 4, 'missing' = 5, 'unresolved' = 6),
    -- when `shown_state` took its value; carried while it keeps it
    `state_since` DateTime64(3) DEFAULT now64(3),
    -- the commit of the newest material change since the baseline; '' while current
    `last_change_commit` String DEFAULT '',
    -- the index's declaration head (code_symbols.signature, at most 500 characters)
    `baseline_signature` String DEFAULT '',
    `checked_signature` String DEFAULT '',
    -- a container's direct members, or a data leaf's columns or fields (the line naming
    -- each, at most 30 of 120 characters), at the baseline and at the last material check:
    -- what a reviewer reads when they changed and the head did not; emptied whenever the
    -- baseline's content moves (a quiet change, a confirm)
    `members_before` Array(String) DEFAULT [],
    `members_now` Array(String) DEFAULT [],
    -- the last "Still accurate": who, when, and their optional note (at most 300 characters)
    `confirmed_by` String DEFAULT '',
    `confirmed_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `confirmed_note` String DEFAULT '',
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    -- 1 on a tombstone written because the entry stopped being accepted (retired, set
    -- pending, rejected) while it still stores the ref: the row as it was, which comes back
    -- with its baseline, state and confirmation when the entry is accepted again
    `kept_for_restore` UInt8 DEFAULT 0,
    `version` UInt64,
    INDEX idx_onto_refs_ns namespace TYPE bloom_filter GRANULARITY 1,
    INDEX idx_onto_refs_former former.path TYPE bloom_filter GRANULARITY 1,
    INDEX idx_onto_refs_anchored anchored_path TYPE bloom_filter GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, code_namespace, path, qualified_name, namespace, kind, name, ref_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
