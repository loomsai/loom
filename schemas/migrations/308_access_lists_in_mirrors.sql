-- A document with an access list is stored only in a mirror, where each reader's own
-- access decides; in an ordinary namespace every reader would read it. The constraint
-- applies to every insert; the precheck no_ordinary_access_lists
-- (server/core/schema/prechecks.py) refuses the run while a live head breaks it.
ALTER TABLE loom.documents
    ADD CONSTRAINT IF NOT EXISTS access_list_in_mirror_only
    CHECK access_json = '' OR match(namespace, '^acl-[0-9a-f]{24}$');
