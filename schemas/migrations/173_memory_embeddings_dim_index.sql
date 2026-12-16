-- A minmax index on embedding_dim in memory_embeddings.
--
-- The embedding worker finds its stubs, the rows still waiting for a vector,
-- with `PREWHERE embedding_dim = 0` over the whole table on every pass. The
-- index lets that read skip each granule whose rows all carry a vector, which
-- is nearly all of them. Below ClickHouse 26.8 Loom turns the query condition
-- cache off, so without the index every pass reads the column of every part.
-- From 26.8 the cache skips those granules on a repeated pass over a part, and
-- the index covers the parts the cache has not seen: the first pass after a
-- restart, and each part written or merged since the last pass.
--
-- The table is partitioned by month and an old month's parts rarely merge
-- again, so the MATERIALIZE builds the index for the parts the table already
-- has. It reads embedding_dim and writes the index file; it rewrites no
-- column. A build that outlasts LOOM_MIGRATE_MUTATION_WAIT_S fails the boot,
-- and the next boot waits on the same mutation (docs/operations/upgrades.md).
ALTER TABLE loom.memory_embeddings
    ADD INDEX IF NOT EXISTS embedding_dim_minmax embedding_dim TYPE minmax GRANULARITY 1;
ALTER TABLE loom.memory_embeddings MATERIALIZE INDEX embedding_dim_minmax;
