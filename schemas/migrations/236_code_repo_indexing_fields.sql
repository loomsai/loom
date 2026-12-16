-- The fields of an entry that decide how its namespace is indexed beyond its path rules, so
-- a branch added from an index is indexed the way that index is (compiler tiers it runs,
-- the files it takes in, the namespaces its calls resolve into, where its pull requests
-- are read). A row written before this file, and an add that names none, reads the defaults
-- a row has always had: no further tier, no TypeScript project, no contrib path, no
-- dependency, the default ignore file (a NULL `ignore_file`) and the host's own pull request
-- source (an empty `forge`). Additive: a running pod of the previous build reads the table
-- by column name, writes a new row without the columns and copies an existing row whole,
-- so it keeps working and keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `forge` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `depends_on` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `scip_extra_producers` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `scip_ts_projects` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `include_contrib` UInt8 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `include_contrib_paths` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `ignore_file` Nullable(String) DEFAULT NULL;
