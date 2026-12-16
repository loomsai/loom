-- The globs a loom.code_repos row indexes but never describes or embeds
-- (`embed_exclude` of the entry), so a branch added from an index takes the rules of the
-- index it was added from: a branch of a repository indexes the same paths and embeds
-- the same chunks, whether that index is an operator entry or a row. [] for every row
-- written before this file and for an add that names none. Additive: a running pod of
-- the previous build reads the table by column name, writes a new row without the column
-- and copies an existing row whole, so it keeps working and keeps a value a newer pod
-- wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `embed_exclude` Array(String) DEFAULT [];
