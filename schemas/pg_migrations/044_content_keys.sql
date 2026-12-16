-- One random 32-byte key per memory in its namespace: a memory row stored sealed holds its
-- content as AES-256-GCM ciphertext under it (docs/architecture/storage-authority.md,
-- "Content keys"). An erasure deletes a memory's key with its last row, in the transaction
-- that deletes the rows. The key stays in its partition's dead row until the partition is
-- rewritten, and in the base backups and WAL archived before then: the ciphertext left in
-- freed pages, the WAL and base backups is unreadable once that rewrite has run and those
-- backups and WAL have expired. No build writes a key or a sealed row yet: the readers and
-- the erasure ship first.
--
-- By namespace: a namespace restored from another's snapshot keeps the memory ids, and its
-- rows are sealed under keys of its own. Hash-partitioned by org, so an org's keys, and
-- the dead rows its erasures leave, sit in one partition.
CREATE TABLE IF NOT EXISTS loom.content_keys (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    key_id uuid NOT NULL,
    key bytea NOT NULL CHECK (octet_length(key) = 32),
    PRIMARY KEY (org, namespace, key_id)
) PARTITION BY HASH (org);

DO $$
BEGIN
    FOR i IN 0..63 LOOP
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS loom.%I PARTITION OF loom.content_keys '
            'FOR VALUES WITH (MODULUS 64, REMAINDER %s)',
            'content_keys_' || i, i
        );
    END LOOP;
END
$$;
