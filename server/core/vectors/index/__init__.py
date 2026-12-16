"""One HNSW index engine for any source table: a side table that holds a copy of each
source row's vector under a `vector_similarity` index, its state table, and the build
that fills, verifies and drops it. A plane names its tables in an `IndexSpec` and
passes its source's statements and its own steps to the build."""
