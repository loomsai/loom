-- The Markdown links of a document's text that name a Loom document, one element per link
-- in text order, at most 500 (server/knowledge/domain/md_links.py): the document check
-- reports the broken ones without reading the text. `raw` is the target as written, cut at
-- 2,048 characters; `target_namespace` is the namespace a knowledge: link names, '' for a
-- relative link, which points into the namespace the document is in; `alt_uri` a second
-- address that also satisfies the link, '' for none. Document text, erased with the
-- row. `md_links_cut` is 1 when the text holds more links than the 500 kept: the check
-- names those documents as not checked past them. A build before this one writes no links
-- and an older parse_version: readers trust both columns from parse version 4 on.
ALTER TABLE loom.document_parses
    ADD COLUMN IF NOT EXISTS `md_links` Array(Tuple(
        section_key String,
        line UInt32,
        raw String,
        target_namespace String,
        target_uri String,
        alt_uri String)) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `md_links_cut` UInt8 DEFAULT 0;
