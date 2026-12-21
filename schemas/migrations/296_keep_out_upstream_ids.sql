-- What a keep-out entry can hold beside the person's emails, member ids and names, every
-- column a hash (`person_hash`), never a clear identifier:
--   uid_sha256    the person's upstream author ids, `<kind>:<id>` (a login and a numeric
--                 id are two entries), matched with each participant's `uid:` speaker key;
--   added_sha256  the address hashes of synced documents an erasure erased whole: a later
--                 version at one of them is kept out while its title or text holds a form;
--   form_sha256   the hashes of every form of the person a text is searched for (an email,
--                 a login, a mention, a name run of up to five words);
--   unit_sha256   the address hashes of the person's items in a namespace the erasure's
--                 preview did not search;
--   limited       1: the entry applies only at its added and unit addresses.
-- This release reads them and writes none, so a build that ignores them never meets an
-- entry holding one. The version also gates `erasure_keep_out_max_entries` above the
-- previous build's 10,000 (`KEEP_OUT_UIDS_MIGRATION` in server/erasure/domain/keep_out.py).
-- The sort key and the engine are unchanged.
ALTER TABLE loom.speaker_suppressions
    ADD COLUMN IF NOT EXISTS `uid_sha256` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `added_sha256` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `form_sha256` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `unit_sha256` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `limited` UInt8 DEFAULT 0;
