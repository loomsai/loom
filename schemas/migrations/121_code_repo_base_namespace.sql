-- The namespace a loom.code_repos row's branch was added from on the Repositories page
-- (code.repo.add_branch); '' for a repository added whole, an operator entry's access
-- row and a row written before this file. The branch copies the vectors of identical
-- chunks from that namespace (RepoConfig.embed_reuse_from). Additive: a running pod of
-- the previous build reads the table by column name, writes a new row without the column
-- and copies an existing row whole, so it keeps working and keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `base_namespace` LowCardinality(String) DEFAULT '';
