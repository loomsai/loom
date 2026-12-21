-- A repository's Markdown documents written into a collection
-- (`REPO_DOCUMENTS_COLLECTION_MIGRATION` in server/code/domain/index/repo_documents.py).
-- Such a document scopes no repository, and its parse records `scope_via` 'placed'.
-- Appending an enum value is a metadata change. code.repo.set_documents stores a
-- collection, link rules (`link_strip_prefix`, `link_extension`, `link_index_names`), path
-- facets (`path_tag_segments`) or the `{doc_path}` placeholder only once every live process
-- runs this version (`machines.fleet_at`): an older build's `parse` drops those fields, its
-- `link` leaves `{doc_path}` unfilled, and it reads no 'placed' parse.
ALTER TABLE loom.document_parses
    MODIFY COLUMN `scope_via` Enum8('none' = 0, 'trunk' = 1, 'tag' = 2, 'frontmatter' = 3, 'default' = 4, 'placed' = 5) DEFAULT 'none';
