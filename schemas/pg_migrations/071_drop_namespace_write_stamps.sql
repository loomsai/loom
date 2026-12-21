-- No build reads or writes a namespace's write stamp: the publication lanes judge a send
-- with no outcome by the landings of their own process
-- (`server/memory/app/pg_delivery.py`). The table holds no content.
DROP TABLE IF EXISTS loom.namespace_write_stamps;
