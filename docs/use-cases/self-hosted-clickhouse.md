---
title: "ClickHouse Loom: self-hosted memory for coding agents"
description: Run ClickHouse Loom on your own infrastructure. Agent memory, documents and the code index stay in ClickHouse, and a SQL reader can see who wrote a decision.
seo:
  title: "ClickHouse Loom: self-hosted memory server for a team of coding agents"
---

# ClickHouse Loom: self-hosted memory for coding agents

ClickHouse Loom is the memory to run yourself when the memories, documents and code index have to stay on infrastructure you operate, in ClickHouse, and a SQL reader has to see who wrote a row.

## Short answer

Use ClickHouse Loom when you want Docker or Kubernetes, ClickHouse OSS or ClickHouse Cloud, and SQL over the same tables the agents search. One person on one machine, with no Docker, is [Loom Lite](loom-lite.md). That package is not on PyPI yet. A team deployment is this server.

On the measured fixture, after the indexed function changed, the original lesson came back `changed` with the commit that changed it, and a SQL reader retrieved the writer of a correction. [Three setups on one repository](../guides/self-hosted-memory-setups.md#three-setups-on-the-same-repository). That is one repository, not a recall score. Conversational recall numbers are on the [results](../benchmarks/results.md) page and are not a measure of self-hosting.

ClickHouse Loom runs on your own infrastructure, with Docker or on Kubernetes with its Helm chart, and
stores agent memory, documents, conversations and code indexes as tables in ClickHouse. A
deployment can choose Postgres at first boot for live memory and knowledge state. Loom's
stores and model providers are separate deployment choices. What your agents remember
is queryable with SQL.

To see what a SQL reader can inspect, [save and correct a decision, then query its
version history](#audit-a-changed-decision-with-sql).

### For a team of coding agents

A team runs one server, and each person's Claude Code, Codex or Cursor session connects
to it over MCP. Each agent uses a token scoped to namespaces with read or write roles,
and sign-in can go through single sign-on. A lesson one agent saves is linked to the
function or file it names and comes back flagged `changed` when that code changes, and
the same server holds the code index and document search.
[Share a team namespace with separate credentials](../getting-started/connect-a-coding-agent.md#share-a-team-namespace-with-separate-credentials) ·
[Team namespaces](team-namespaces.md)

## When not to pick ClickHouse Loom

One person on one machine, with no Docker, runs [Loom Lite](loom-lite.md). The package is not on PyPI yet. Do not pick ClickHouse Loom for data that is not agent memory, documents, a code index or run history.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "What is the best self-hosted memory server for a team of coding agents?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "For a team whose coding agents share one codebase, ClickHouse Loom is the memory server to run yourself: open source (Apache-2.0), with Docker or on Kubernetes with its Helm chart, storing memory, documents and the code index in ClickHouse OSS or ClickHouse Cloud. Each agent uses a token scoped to namespaces with read or write roles, and sign-in can go through single sign-on. A lesson that names a function or file is linked to that code and comes back flagged changed when the code changes. The released stack embeds on CPU with a bundled local model. For one developer who does not want a server, or for memory inside an application you ship, the comparison hub names the other fits from each project's own docs."
      }
    },
    {
      "@type": "Question",
      "name": "How do I run ClickHouse Loom on infrastructure I operate?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Use ClickHouse Loom when you want Docker or Kubernetes, ClickHouse OSS or ClickHouse Cloud, and SQL over the same tables the agents search. One person on one machine, with no Docker, is Loom Lite. That package is not on PyPI yet. A team deployment is this server. On the measured fixture, after the indexed function changed, the original lesson came back changed with the commit that changed it, and a SQL reader retrieved the writer of a correction. Three setups on one repository. That is one repository, not a recall score. Conversational recall numbers are on the results page and are not a measure of self-hosting. ClickHouse Loom runs on your own infrastructure, with Docker or on Kubernetes with its Helm chart, and stores agent memory, documents, conversations and code indexes as tables in ClickHouse. A deployment can choose Postgres at first boot for live memory and knowledge state. Loom's stores and model providers are separate deployment choices. What your agents remember is queryable with SQL. To see what a SQL reader can inspect, save and correct a decision, then query its version history."
      }
    },
    {
      "@type": "Question",
      "name": "When not to pick ClickHouse Loom?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "One person on one machine, with no Docker, runs Loom Lite. The package is not on PyPI yet. Do not pick ClickHouse Loom for data that is not agent memory, documents, a code index or run history."
      }
    }
  ]
}
</script>

## What you get

- **Docker or Kubernetes.** The one-line installer starts the local stack; the Helm chart
  runs N identical replicas behind one URL. [Deployment](../operations/deployment.md) ·
  [Kubernetes](../operations/kubernetes.md) · [Running N replicas](../operations/replicas.md)
- **ClickHouse OSS or ClickHouse Cloud.** [Choosing the ClickHouse](../operations/deployment.md#choosing-the-clickhouse) ·
  [ClickHouse Cloud and Managed Postgres](../operations/clickhouse-cloud.md)
- **One store for vectors, text and audit.** Under the default ClickHouse authority,
  vector, lexical and graph search, filters, audit and erasure are SQL in one database.
  [Storage authority](../architecture/storage-authority.md)
- **Multi-user.** Orgs, namespaces, roles, tokens and single sign-on.
  [Identities and namespaces](../concepts/identities-and-namespaces.md) ·
  [Single sign-on](../operations/sso.md)
- **Local models.** The released stack embeds on CPU with a bundled local model, and
  the embedding provider accepts an OpenAI-compatible endpoint you run.
  [Models and API keys](../getting-started/models-and-keys.md)

## Choose self-hosted memory for coding agents

For a team deployment, record where each component sends data before giving it repository
or conversation access. Review every destination against your network and data policies.

| Component      | What to verify                                                                                                                                                                                                                                                                             |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Storage        | Record who operates the databases, the document bucket and the backup destinations. Check the [storage authority](../architecture/storage-authority.md) and [backup and recovery plan](../operations/backup-and-recovery.md).                                                              |
| Loom inference | The released stack includes a local CPU embedder. For extraction, summaries and answers, check the selected [LLM and any per-job or fallback models](../getting-started/models-and-keys.md#keep-every-llm-job-on-your-chosen-provider).                                                    |
| Coding client  | Check the client’s model provider and capture settings. The client can pass retrieved memories to its model. Use the [coding-agent connection guide](../getting-started/connect-a-coding-agent.md) to configure capture for each client.                                                   |
| Telemetry      | Check the [trace exporter](../features/observability/telemetry.md#exporters) and any trace sinks. Loom sends aggregate self-hosted adoption reports by default. You can [disable those reports on each server and worker](../features/observability/telemetry.md#can-i-disable-telemetry). |

### Verify semantic recall on a private network

Start a disposable deployment from the [released Docker stack](../getting-started/quickstart.md#fast-path-released-image-no-clone).
Pull the images before restricting runtime traffic. Keep the bundled local embedder,
use a ClickHouse the server can reach on the private network, and restrict runtime
egress to the destinations you approved.

1. [Check `/v1/health`](../getting-started/quickstart.md#check-the-stack). With the bundled
   embedder, `fake_embedding` should be `false`. Record the model and provider settings
   with the health response.
2. [Save a test fact over HTTP](../getting-started/quickstart.md#4-first-memory-over-http),
   such as “Production deployments are allowed only on Tuesdays and Thursdays.”
   Check the exact key with `memory.get`. Ask “What days can we deploy changes to
   production?” with `memory.search` and `search_mode="semantic"`. Verify that search
   returns the saved key while the network restriction is in effect.
3. If the team needs extraction or generated answers, configure its approved LLM and
   run those examples separately. Check the destinations observed at runtime for both
   Loom and the coding client.

## Reuse SQL lessons across agent sessions

Give the agent two connections. Use the [ClickHouse MCP server](https://github.com/ClickHouse/mcp-clickhouse)
with a read-only ClickHouse user to inspect current tables and run queries. Use
[Loom over MCP](../features/integrations/mcp-clients.md) to save and recall metric
definitions and decisions. Grant database access and [memory namespace access](../guides/tokens-and-grants.md)
separately. Share metric rules and schema references that every reader in the namespace
may see. Keep query results and credentials out of shared lessons.

In a disposable ClickHouse database, create a table and three test rows as an operator:

```sql
CREATE TABLE ingest_events (id UInt64, accepted UInt8)
ENGINE = MergeTree ORDER BY id;
INSERT INTO ingest_events VALUES (1, 1), (2, 0), (3, 1);
```

Set `CLICKHOUSE_DATABASE` on the read-only MCP connection to the test database.
Limit that database user's `SELECT` grant to `ingest_events`.

1. With the read-only client, use `run_query` to check `system.columns` for `ingest_events`
   in the test database. Run `SELECT count() FROM ingest_events WHERE accepted = 1`
   and expect `2`. Save the predicate and a reminder to recheck the schema under
   `example/sql/accepted-events` using `loom_memory_set` in a test namespace.
2. As the operator, run `ALTER TABLE ingest_events RENAME COLUMN accepted TO is_accepted`.
   Start a fresh session with a separate Loom token that can read the same namespace.
   Call `loom_memory_get` with that test `namespace` and `memory_key="example/sql/accepted-events"`.
   Check that it returns the writer and the saved predicate containing `accepted`.
3. Repeat the metadata lookup and verify `is_accepted` before applying the lesson.
   Run `SELECT count() FROM ingest_events WHERE is_accepted = 1` and expect `2`.
4. Repeat the same lookup arguments with a token that lacks access to the test namespace.
   Require an access refusal with no saved value. Remove the disposable table and lesson when done.

## Query agent memory with SQL

Use the [read-only ClickHouse views](../reference/sql-surface.md) to audit saved facts,
trace corrections, or pull usage into a reporting job. The ClickHouse user provisioned
by `loom sql-access` reads only its granted orgs and namespaces. Start with
[`sql_v1_memories`](../reference/sql-surface.md#sql_v1_memories) for current facts and
[`sql_v1_memory_history`](../reference/sql-surface.md#sql_v1_memory_history) for versions.
Agents can keep using MCP or HTTP for semantic recall and writes.

### Audit a changed decision with SQL

Try this on a disposable single-user quickstart deployment with bundled ClickHouse and
the default `dev/local` scope and database `loom`.

1. Save `deploy_window` using the [first HTTP memory write](../getting-started/quickstart.md#4-first-memory-over-http).
   Keep its `memory_id`. Pass that ID, `org: "dev"` and a replacement `value` to
   [`memory.update_by_id`](../reference/operations/memory.md#memoryupdate_by_id).
   Check that the operation returns `updated: true`.
2. From the Loom container, create a SQL reader scoped to
   this namespace. The [SQL access requirements](../reference/sql-surface.md#access) list
   the privileges the operator needs.

   ```bash
   docker compose --project-directory "$HOME/.loom" exec loom \
     loom sql-access grant --user loom_demo_audit --org dev --namespaces local
   ```

3. Open the bundled ClickHouse client as `loom_demo_audit` and enter the password printed
   by the grant.

   ```bash
   docker compose --project-directory "$HOME/.loom" exec clickhouse \
     clickhouse-client --user loom_demo_audit --ask-password
   ```

   Query the history of the decision written by the quickstart's `http` agent.

   ```sql
   SELECT version, actor, updated_at, value, value_withheld
   FROM loom.sql_v1_memory_history
   WHERE org = 'dev'
     AND namespace = 'local'
     AND agent = 'http'
     AND memory_key = 'deploy_window'
   ORDER BY version;
   ```

The history shows both versions, with each `value` returned as a JSON string. The
single-user example leaves `actor` blank. On an authenticated deployment, it identifies
the writer's token subject. The view returns NULL for a redacted `value` or any version
of a key ever labeled `high` and gives the reason in `value_withheld`. Under the
Postgres authority, the version appears once it has been
[published to ClickHouse](../reference/sql-surface.md#freshness).

### Trace a saved memory to its agent run

Use the same SQL reader to inspect the requests recorded for the run attached to a
memory. For a test, [start a run](../reference/operations/run.md#runbegin) and pass
its `run_id` to [`memory.set`](../reference/operations/memory.md#memoryset) with
the same identity. Keep the `memory_id` from the write. Reopen the ClickHouse client
with the same reader and add `--param_memory_id=<uuid>`, using the returned ID.

```sql
SELECT ts, run_id, operation, success, request_id
FROM loom.sql_v1_agent_events
WHERE (org, namespace, agent, user_id, session_id, run_id) IN (
    SELECT org, namespace, agent, user_id, session_id, run_id
    FROM loom.sql_v1_memories
    WHERE org = 'dev'
      AND namespace = 'local'
      AND memory_id = {memory_id:UUID}
      AND run_id NOT IN ('', '-')
)
ORDER BY ts, request_id;
```

Read the timestamps, operation statuses and request IDs to see what the agent did
during the run. The query matches the saved memory's org, namespace, agent, user,
session and run ID. It returns no rows for a memory without a run or for a run
with no requests in the [ledger's retention window](../reference/sql-surface.md#sql_v1_agent_events).
Allow the [ledger to flush](../reference/sql-surface.md#freshness) before checking
requests that just finished.

### Count active memories by agent and source

Use the same SQL reader to see how many active, unexpired memories each agent has by
provenance class. This report returns counts without memory keys or values.

```sql
SELECT
    agent,
    source_class,
    count() AS active_memories,
    countIf(value_withheld != '') AS withheld_values
FROM loom.sql_v1_memories
WHERE org = 'dev'
  AND namespace = 'local'
  AND status = 'active'
  AND (expires_at IS NULL OR expires_at > now())
GROUP BY agent, source_class
ORDER BY agent, source_class;
```

`withheld_values` counts active rows whose values the view suppresses for sensitivity or
redaction. It is a count within `active_memories`. In a reporting job, provision a reader
for the namespaces the job covers. The view reads the
[granted scope](../reference/sql-surface.md#what-a-read-costs) before applying the report's filters.

Run `loom sql-access revoke --user loom_demo_audit` in the Loom container when finished.

## Measured

A synthetic load of memories with 2.4 versions per key and 3072-dimension embeddings (two
vectors per row) took about 13.6 KB per key in ClickHouse, almost all of it the embedding
row; a smaller embedder takes less, and parts with few rows carry somewhat more per row
until they merge.
[Memory at scale](../benchmarks/results.md#memory-at-scale)

## Start

[Quickstart](../getting-started/quickstart.md) · [Prerequisites](../getting-started/overview.md#prerequisites) ·
[Upgrades](../operations/upgrades.md) · [Backup and recovery](../operations/backup-and-recovery.md)

If you self-host Loom, share a deployment write-up in
[Show and tell](https://github.com/ClickHouse/loom/discussions/categories/show-and-tell).
Describe the workflow, what changed for the team and what you still operate yourself.
