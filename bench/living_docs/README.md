# Living documents release replay

Before a release of living documents, these harnesses measure what a mark is worth and
what the read paths do with it:

| Figure                                                                             | Target                                                                     | Harness                                              |
| ---------------------------------------------------------------------------------- | -------------------------------------------------------------------------- | ---------------------------------------------------- |
| Flag precision: marks that are real drift, overall and per channel and change kind | At least 70 %                                                              | `living_docs_replay.py`, then `living_docs_label.py` |
| Marks per merged pull request, by channel (mean, p50, p95)                         | Reported; a repository past 1.0 at p95 is named with its top noise reasons | `living_docs_replay.py`                              |
| Changes the quiet rules advanced without a mark that were real drift               | Reported per rule                                                          | `living_docs_replay.py`, then `living_docs_label.py` |
| Stale sections among the top 3 knowledge hits, marks served against marks ignored  | 30 % fewer                                                                 | `living_docs_search_replay.py`                       |
| Hidden-text marks a reader of the original can see                                 | At most 0.5 %, and none on scans                                           | `living_docs_hidden.py`                              |
| Hook document tokens per session                                                   | p50 at most 600, p95 at most 2,000                                         | `living_docs_joins.py`                               |
| Sessions in anchored repositories that receive a covering section                  | At least 50 %                                                              | `living_docs_joins.py`                               |
| Handed sections later read, written or confirmed in the session                    | At least 20 %                                                              | `living_docs_joins.py`                               |
| Sessions where a stale hit is followed by a code read, a write or a confirm        | At least 30 %                                                              | `living_docs_joins.py`                               |

The replay calls no model provider when its env file names the fake embedder and LLM, but
it indexes for hours, so it runs only on request. The labelling is a person's work. The
files of a run (marks, labels, corpus, ledger, state) stay out of commits; its three score
files are committed as [benchmark results](../../docs/benchmarks/results.md#living-documents)
describes.

## 1. History replay

Start a private ClickHouse and migrate it as
[loom-dev-setup](../../.claude/skills/loom-dev-setup/SKILL.md) describes, with an env file
that points at it and sets `LOOM_EMBEDDING_MODEL=fake-ngram-1024` and
`LOOM_LLM_PROVIDER=fake`. Pick at least three repositories, a monorepo, a library and a
service, whose Markdown documents describe their code. Their URLs are arguments, never
committed:

```bash
export PYTHONPATH=$PWD
.venv/bin/python bench/living_docs_replay.py --env-file $PWD/.env --out out --work work \
    --repo mono=<url> --repo lib=<url> --repo svc=<url>
```

For each repository the replay clones the URL to `work/<host>/<owner>/<name>.git` and
configures it with that path as its remote, so the repository keeps the id of its URL. It
indexes the trunk at the start of the window (`loom code init`, `loom code backfill`),
turns repository documents on, and then walks the last 90 days (`--days`) of first-parent
trunk history one fetch unit at a time. A unit is a merge commit, a squash commit (a
subject ending `(#N)`), a rebase-merged pull request (commits GitHub committed at one
time) or a series of direct commits with one committer and one commit time. For each
unit it moves the clone's trunk to the unit's tip, calls `code.refresh` with `wait` until
the index and the documents leg are there, and runs the anchor worker's reconcile and
follow passes until the trunk is checked at the tip and neither pass finds work or fails:
a pass that fails on the same document or repository for ten rounds stops the run, and the
worker's log names it. The open parts of the repository's marks are then compared with the
unit before.

It writes to `out/`: `marks.jsonl` (each part opened or closed), `suppressed.jsonl` (each
change the `doc_only`, `member_only` or `companion` rule advanced without a `changed` part),
`per_unit.csv`, `corpus.jsonl`, `repos.json` and `state.json`. A killed run continues at
the unit it was in, with the quiet-rule changes that unit had already made.

A mark part is one anchor's reason on a section's mark: it is what a person labels. A
section has one open mark however many of its anchors changed, so `per_unit.csv` counts
the marks each unit opened, and the parts apart. Marks per merged pull request are read
over the merge, squash and rebase units; a pushed series is no pull request, and the
replay names a repository that has no merged pull request in the window. A part opened
and closed within one unit is not seen.

## 2. Labels and the decision

```bash
.venv/bin/python bench/living_docs_label.py sample --replay out --n 100 --seed 7
.venv/bin/python bench/living_docs_label.py sample-suppressed --replay out --n 50 --seed 7
```

`labels.jsonl` holds 100 parts drawn uniformly, then the parts that bring each channel
(`frontmatter`, `inline`, `automatic`), each change kind (`signature`, `body`, `moved`,
`missing`) and each channel's parts other than body (`channel=inline,without_body`) to 30
labels, drawn within it. A row's `top_up` names the marginals that drew it; an empty
`top_up` is part of the overall figure. A marginal with fewer than 30 parts in the whole
replay is labelled entirely and reported as small. The same seed draws the same rows.

For each row, open the section and its unit's code change: `diff_url` on GitHub, else
`git --git-dir work/<host>/<owner>/<name>.git diff <revs>`. Then set:

- `label`: `real_drift` when the section no longer says what the code does, else `noise`;
- `reason`: for real drift `real_api_change`, `real_behaviour_change` or `other`; for noise
  `renamed_only`, `docstring`, `member_only`, `formatting`, `unrelated_body` or `other`.

Label each row of `suppressed_labels.jsonl`, read the same way,
`would_have_been_real_drift` or `not_drift`. Then:

```bash
.venv/bin/python bench/living_docs_label.py score --replay out
```

`score` writes `score.json` and prints its Markdown for the results page. Precision is
real drift over labelled rows, each with a Wilson 90 % interval. A figure fails when its
point estimate is under 70 % with at least 30 labels, or its upper bound is under 70 % at
any count. The decision is applied in this order:

1. When `body` fails, body marks default to `label`, and the channels (as
   `channel=<channel>,without_body`) and the overall figure are scored without their body
   labels.
2. The overall figure must be at least 70 %. A failing overall figure, channel or change
   kind other than `body` is listed with its top noise reasons, which name the rule to
   fix, and the replay runs again.

Definition kind and the channel by change kind cells are printed as diagnostics only. The
share of suppressed changes that were real drift is printed overall and per quiet rule,
each with its interval.

## 3. Top-3 search replay

```bash
.venv/bin/python bench/living_docs_search_replay.py --env-file $PWD/.env --replay out \
    --seed 7 --captured searches.jsonl
```

It runs on the replay's final state. The corpus set is generated from `corpus.jsonl`: the
section headings and anchored symbol names of each replayed document that holds an anchor
(one at the document level covers every section), at most 500 per repository. The
captured set is the operator's own searches, one JSON row with a `query` each.
`loom.agent_events` keeps a digest of a query, not its text, so they come from the
operator's own log. Each query runs twice through `knowledge.search` over every replayed
repository's namespace, with marks ignored and with marks served; every document there is
a replayed one, so a query counts when its top 10 with marks ignored holds a hit. The
ranking change is undone in the harness, not through a setting.

## 4. Hidden-text corpus

Collect 1,000 public documents: 400 DOCX, 300 HTML and 300 PDF, of which at least 100 are
scanned pages with a text layer and at least 30 of those are stamped. Sources:

- HTML and DOCX: pages and files from the [Common Crawl](https://commoncrawl.org/) archive,
  selected by MIME type from its index;
- PDF and DOCX: the [GovDocs1](https://digitalcorpora.org/corpora/file-corpora/files/)
  file corpus;
- scans: page images from the RVL-CDIP document image dataset made searchable with
  `tesseract <page> <out> pdf`, and scanned PDFs from GovDocs1;
- stamped scans: scans with visible text over the page image, such as a Bates number, a
  filing header or a page number. Take scanned filings or released records that carry
  one, or stamp a searchable page with
  `qpdf <scan>.pdf --overlay <stamp>.pdf -- <out>.pdf`, where `<stamp>.pdf` is one page
  holding one short line of text. The extractor keeps a scan's text layer under such a
  stamp, and these scans measure that it does.

List them in a manifest, one JSON row each, `{"path", "kind", "scan", "stamped", "corpus"}`,
with `path` relative to the manifest. Open each download in its own directory and keep the
corpus out of commits.

```bash
.venv/bin/python bench/living_docs_hidden.py extract --manifest corpus/manifest.jsonl --out hidden
.venv/bin/python bench/living_docs_hidden.py sample --out hidden --seed 7
.venv/bin/python bench/living_docs_hidden.py score --out hidden
```

`sample` takes up to 100 documents with flags. A person opens each original and labels
each flagged passage `visible` (a reader of the rendered document sees it) or `hidden`.
Any flag on a scan fails the run. A document the extractor refused was not read: it counts
toward none of the 1,000, so replace it in the manifest and extract again.

## 5. Ledger joins

Export the ledger and the live anchors of the deployment being measured:

```sql
SELECT ts, org, namespace, session_id, operation, args
FROM loom.agent_events
WHERE org = {org:String} AND ts >= now() - INTERVAL 90 DAY
  AND (operation IN ('memory.for_file', 'knowledge.search', 'loom_search', 'knowledge.get',
                     'knowledge.outline', 'knowledge.upsert', 'knowledge.update_metadata')
       OR startsWith(operation, 'code.'))
FORMAT JSONEachRow;

SELECT DISTINCT namespace, source_uri, section_key, path, toString(kind) AS kind, repo_id
FROM loom.document_anchors FINAL
WHERE org = {org:String} AND tombstoned_at IS NULL AND path != ''
FORMAT JSONEachRow;
```

```bash
.venv/bin/python bench/living_docs_joins.py --ledger ledger.jsonl --anchors anchors.jsonl
```

A session is `(org, session_id)`. The ledger records no `confirm` argument, so any
`knowledge.update_metadata` of a document counts as a confirm of it. A session is in an
anchored repository when one of its `memory.for_file` rows carries the `repo:<id>` tag of a
repository the anchors name.
