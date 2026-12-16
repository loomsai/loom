# Document vector search method

The vector leg of [`knowledge.search`](knowledge.md#searching) ranks a namespace's
chunks by one of two methods, and an administrator of the namespace chooses which:

| Method        | What it does                                                                                     | Recall      | Cost                                                                             |
| ------------- | ------------------------------------------------------------------------------------------------ | ----------- | -------------------------------------------------------------------------------- |
| `brute_force` | Brute force (full scan): compares the query with every chunk of the namespace.                   | highest     | time grows with the namespace; no storage beyond the documents                   |
| `hnsw`        | HNSW index: takes candidates from a graph index, then ranks them by their distance to the query. | approximate | stores the vectors a second time, uses ClickHouse memory and takes time to build |

`brute_force` is the default, and a namespace that never set a method uses it. `hnsw`
is faster on a large namespace and can miss a near chunk the scan finds. A filtered
search is ranked by brute force under either method, and so is a request that sends
`brute_force: true` ([how the vector leg was ranked](knowledge.md#how-the-vector-leg-was-ranked)).
No other method can be set: any other word is refused as an invalid value.

The operations are
[`knowledge.vector_search_status`](../reference/operations/knowledge.md#knowledgevector_search_status),
for a viewer of the namespace, and
[`knowledge.vector_search_set`](../reference/operations/knowledge.md#knowledgevector_search_set),
for an administrator of it. Both are experimental. In the dashboard, the namespace's
**Settings** dialog reads and sets the method in its
[**Document vector search** block](dashboard.md#the-pages).

## When to choose `hnsw`

Stay on brute force unless all of these hold: the namespace holds more chunks than
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`; its documents change rarely; most searches
carry no tag, date, class, format or source filter; ClickHouse's vector index cache
holds the graph and the disk holds the vectors twice. A namespace whose documents are
rewritten often is not a place for the index: each rewrite leaves a dead row, and the
index is built again from nothing when they pass 20% of it.

## Read the trade before choosing

`knowledge.vector_search_status` answers the method, the state of the index and what
an index of this namespace costs. `loom knowledge vector-search status` prints the
same:

```bash
loom knowledge vector-search status --namespace docs
```

```text
Method: brute_force (Brute force (full scan))
State: off
The benchmark has no row at this vector width. Each build checks recall on the namespace's own chunks before a search uses the index.
An HNSW index of this namespace's 1,200,000 chunks: about 7.5 GiB more storage, 754.2 MiB of ClickHouse index cache, about 29 min to build.
hnsw may be set.
```

| Field              | Holds                                                                                                                                                                                                    |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `method`           | `brute_force` or `hnsw`: what was chosen.                                                                                                                                                                |
| `state`            | `off` (no index), `building`, `ready` or `failed`.                                                                                                                                                       |
| `serving`          | Whether a search of the namespace that sets only its query reads the index now. The search's own plan decides it, for the rows that search asks its vector leg for, so the status and that search agree. |
| `reason`, `detail` | Why not, for a namespace whose method is `hnsw`: a word from the table below and one sentence.                                                                                                           |
| `chunks_live`      | The namespace's live chunks under the serving embedding model.                                                                                                                                           |
| `chunks_indexed`   | The rows the index holds.                                                                                                                                                                                |
| `dead_share`       | The share of index rows whose chunk is no longer live. The index is built again when it passes 20%.                                                                                                      |
| `parts`            | The parts the index is in. ClickHouse's merges reduce them.                                                                                                                                              |
| `checked_recall`   | The recall@10 the build measured on this namespace's own chunks against the exact ranking, before a search read the index.                                                                               |
| `built_at`         | When the index first was ready.                                                                                                                                                                          |
| `verified_at`      | When the index build last verified the index. A search reads an index verified in the last ten minutes.                                                                                                  |
| `index_bytes`      | The index's bytes on disk.                                                                                                                                                                               |
| `memory_bytes`     | The bytes of its graph, which ClickHouse loads into its vector index cache.                                                                                                                              |
| `estimate`         | For an index of `chunks_live` chunks: `storage_bytes`, `memory_bytes` and `build_seconds`.                                                                                                               |
| `reference`        | The benchmark row nearest the namespace's size at the deployment's vector width: recall@10 and p95 of both methods for the default search. Null when it has no row.                                      |
| `eligible`         | Whether `hnsw` may be set now.                                                                                                                                                                           |
| `refusal`          | The sentence a set to `hnsw` would be refused with; empty when `eligible`.                                                                                                                               |

Recall is shown beside time: `reference` carries both methods' recall and both
methods' p95, on synthetic vectors, and the command prints them in one sentence. At a
vector width the benchmark has no row for, `reference` is null and the index is still
offered: every build checks its recall on the namespace's own chunks and does not
serve below the floor, and the status then answers the measured `checked_recall`.

The estimate is arithmetic on the live chunk count. The index table stores each vector
again at two bytes a dimension, and the graph holds it once more, at one bit a
dimension from 3,072 dimensions and one byte a dimension below, with about 200 bytes
of links, 275 once loaded. Those link sizes, and the build rate of about 6,000 chunks a second copied and
770 a second built into a graph, were read from `system.parts` and the statement times
of 10,000 synthetic vectors merged into one part. A build's time grows with the merges
ClickHouse runs before the parts settle, so `build_seconds` is a floor.

| `reason`              | A search that sets only its query is ranked by brute force because                                                                                                                                                                               |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `building`            | the index is being built, or built again after a change of the embedding model or a worn index                                                                                                                                                   |
| `merging`             | the index is in too many parts, or holds rows outside a graph; ClickHouse's merges fix both                                                                                                                                                      |
| `page_size`           | the deployment's default reranker takes a head of 42 hits or more (`LOOM_KNOWLEDGE_SEARCH_RERANK_TOP`), which asks for more candidates than an index read returns                                                                                |
| `filtered`            | a source assigned to the namespace has not been verified within the withhold bound (`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`), or the namespace's sources could not be read, so the search leaves copies out and scans the namespace |
| `unverified`          | nothing vouched for the index in the last ten minutes                                                                                                                                                                                            |
| `erasure`             | an erasure reset the index, which is built again from an empty partition                                                                                                                                                                         |
| `fleet_upgrading`     | a server below this release is still live, so no index is verified until it is gone                                                                                                                                                              |
| `recall_check_failed` | the build measured recall below the floor on the namespace's own chunks and does not serve                                                                                                                                                       |
| `cache_too_small`     | the graphs of the ready indexes do not fit ClickHouse's vector index cache                                                                                                                                                                       |
| `disabled`            | the index is turned off for the deployment                                                                                                                                                                                                       |

## Set the method

```bash
loom knowledge vector-search set hnsw --namespace docs           # dry run: prints the trade
loom knowledge vector-search set hnsw --namespace docs --apply
```

```python
out = await agent.client.knowledge.vector_search_set({"namespace": "docs", "method": "hnsw"})
```

```bash
curl -s localhost:7777/v1/knowledge.vector_search_set -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'content-type: application/json' \
  -d '{"org": "acme", "namespace": "docs", "method": "hnsw", "dry_run": true}'
```

The command changes nothing without `--apply`, and `dry_run: true` does the same over
the API: both answer the status, with the estimate, the reference figures and the
refusal a real call would get. The answer of a set carries the status fields and
`changed`. Setting the method the namespace holds changes nothing, except `hnsw` on a
`failed` build, which starts the build again. The call is audited.

`hnsw` is refused, with `PRECONDITION_FAILED` (`reason: "not_eligible"`) and one
sentence, while the deployment cannot serve an index of the namespace:

| Refused while                                                                                          | Until                                                                   |
| ------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------- |
| the index is turned off for the deployment                                                             | an operator raises `LOOM_KNOWLEDGE_VECTOR_INDEX_MAX_NAMESPACES_PER_ORG` |
| a server below this release is live                                                                    | the rolling upgrade is over and no such server is live                  |
| a ClickHouse replica runs a release older than 26.4, the oldest Loom runs on, or its release is unread | ClickHouse is upgraded                                                  |
| the namespace is an access mirror or a code store                                                      | never: Loom keeps those for its own rows                                |
| the namespace has fewer live chunks than `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`                      | it grows; below the minimum the scan is as fast                         |
| chunks expire by a retention on the deployment or the namespace                                        | the retention is removed                                                |
| the org already has as many indexed namespaces as it may                                               | one of them is set to `brute_force`                                     |
| ClickHouse's vector index cache has no room for the graph                                              | an operator raises `vector_similarity_index_cache_size`                 |

A fact that cannot be read refuses `hnsw`. `brute_force` is never refused.

After a set to `hnsw` the index build copies the namespace's chunks into the index,
lets ClickHouse merge them into graphs, checks recall and verifies the index. Searches
are ranked by brute force until then, and the status answers `building`. After a set
to `brute_force`, searches stop reading the index within about 30 seconds and the build
drops the index's storage about 90 seconds later; the documents are untouched.
[The index build](../architecture/clickhouse.md#the-index-row-is-written-first) has the
statements.

## Settings

Both are live settings ([configuration](../reference/configuration.md)).

| Setting                                              | Default  | Meaning                                                                                       |
| ---------------------------------------------------- | -------- | --------------------------------------------------------------------------------------------- |
| `LOOM_KNOWLEDGE_VECTOR_INDEX_MAX_NAMESPACES_PER_ORG` | `4`      | The namespaces of one org that may have an index. `0` turns the index off for the deployment. |
| `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`             | `200000` | The live chunks a namespace needs before `hnsw` may be set.                                   |

With the first at `0`, no server writes an index row or reads an index, `hnsw` is
refused, and the index build drops every index's storage about 90 seconds after it
reads the setting. The chosen methods stay: with the setting above `0` again each
index is built from nothing. What ClickHouse must be given for the index is in
[deployment](../operations/deployment.md#document-vector-index).
