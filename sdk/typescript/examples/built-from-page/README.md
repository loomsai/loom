# Built-from page

A summary page that records the documents it was built from. The example adds two
source documents, asks `knowledge.synthesize` for a summary and stores it with
`derived_from`: each source and the revision the summary read, from `cited_chunks` (a
chunk that predates revisions reads 0, so that source's revision comes from
`knowledge.get`). `expected_revision: 0` stores the page only when nothing is live at its
address. It then revises one source, prints the page's `derived_from` states, and
rebuilds the page over the revision it read, naming the new source revision, which
clears the mark. It deletes every document it wrote before it exits.

With `@clickhouse/loom` installed, against a Loom with a model provider:

```bash
LOOM_BASE_URL=https://loom.example LOOM_API_KEY=… LOOM_ORG=acme node index.mjs
```

It registers a throwaway namespace (`ts-example-*`) unless `LOOM_NAMESPACE` names one.
Without a model provider, `knowledge.synthesize` abstains and the example stops with an
error. No live result is attached to this example. See
[living documents](https://loom.clickhouse.com/docs/features/living-documents/) for the
states a source can be in and how a page is confirmed instead of rebuilt.
