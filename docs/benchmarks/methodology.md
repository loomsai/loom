# Benchmark methodology

This page covers what the harnesses compute, how a delta is judged against noise, when
two numbers compare, and where the numbers are biased. The rules live in code:
`bench/_gate.py` (shared gate), `bench/bootstrap.py`, `bench/judge_calibration.py`,
`bench/bench_namespaces.py` and `bench/failure_taxonomy.py`
([source entry points](#source-entry-points)).

## Recall and answer accuracy are separate axes

**Recall@K** asks whether a relevant memory landed in the top K. **Answer accuracy** asks
whether the synthesized answer is correct. One can saturate while the other stays low.
`longmemeval.py` prints recall@K and judged accuracy as separate metrics;
`coding_agent_qa.py` prints R@5 / R@10 / MRR apart from judged QA accuracy. A headline
from an embedder with no reader and no judge is a recall figure. Do not set it beside an
accuracy number.

## Task categories

Each harness keeps its source's category labels, so a result reads per category.

| Harness               | Categories                                                                                                                                                      |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `locomo_qa.py`        | 1 multi-hop, 2 temporal, 3 open-domain, 4 single-hop, 5 adversarial. `overall_comparable` covers 1–4 (the published column); `overall_all` scores 5 as abstain. |
| `longmemeval.py`      | The dataset's `question_type` (`--question-type`); `--stale-check` labels wrong knowledge-update answers that returned the superseded value.                    |
| `memoryagentbench.py` | Accurate retrieval, test-time learning, long-range understanding, conflict resolution.                                                                          |
| `beam.py`             | Ten memory abilities, graded with the dataset's rubric judge; event ordering adds Kendall τ_b × F1.                                                             |
| `membench.py`         | Participation and observation scenarios at factual and reflective levels.                                                                                       |
| `code_intel_qa.py`    | Row `type`: `symbol_def`, `callers`, `conceptual`, `hub`, `history`, `test_set`, `abstain_probe`; plus `lane` and `facets`.                                     |
| `coding_agent_qa.py`  | Bug-fix landing, infra fix, refactor location, flaky test, perf leak, schema migration, multi-session causal, temporal, team convention.                        |
| `op_planning.py`      | Each task's `class`: `instruction_type` × `structure`.                                                                                                          |
| `pi_llm.py`           | `--kinds`: `current`, `current_2hop`, `asof`, `asof_2hop`. One fact or two, asked today or as of an earlier update's day; reported per update depth.            |

## Ground truth

| Kind                            | Where                                                                                                | How it is built                                                                                                                    | Weakness                                                                       |
| ------------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| Substring gold keys             | `bench/datasets/synthetic_memory_qa.json`, `extraction_regressions.json`, `graph_regressions.json`   | Hand-written; a hit is any gold string in the returned `memory_key` or excerpt (case-folded, `_` as space)                         | Lenient on purpose; a verbose excerpt can match by accident                    |
| Published gold answers          | Third-party datasets ([datasets](./running.md#datasets))                                             | The dataset's answer and evidence labels                                                                                           | Inherits the dataset's label errors and saturation                             |
| Hand-labelled query → key pairs | `retrieval_recall.py`, `plane_ablation.py`, `hard_distractors.py` `--dataset`                        | A consumer labels queries against an existing corpus                                                                               | Small sets; labels stay out of the repository                                  |
| Committed query → key pairs     | `bench/fixtures/served_status/` (`queries.json`, `replay_only.json`)                                 | Synthetic corpus and queries written together; gold is the row a default read serves                                               | Small and invented: holds a change to main, never an absolute                  |
| Labelled by use                 | `relied_on_set.py` → `bench/datasets/relied_on/`                                                     | A search whose returned keys an agent later relied on (`used` / `used_cited` events) inside a short window                         | Joined by time, not id; favours what the current ranking already surfaced      |
| Mined from merged PRs           | `bench/fixtures/code_intel_mined_*.jsonl`, `code_intel_history.jsonl`, `code_plane_ablation.py mine` | Query = issue or PR title; gold = changed `src/` files. Rows whose text names a gold path stem are dropped, and the share reported | The index contains every fix: absolutes are an upper bound, read paired deltas |
| Model-authored, model-verified  | `bench/fixtures/code_intel_oss.jsonl`                                                                | A third-party corpus whose queries and paths a model wrote and a model judge checked                                               | A miss may be the label's; `secondary` paths are never credited                |

Structural code gold (`symbol_def`, `callers`) is exact but was written from knowledge of
the upstream repository. After every fresh backfill, run once without gates, read the
mismatches and correct the gold: a wrong gold is a corpus bug.

Judge calibration builds its own probes (`build_probes`): an item's gold phrased as a
reader answers is a known-correct probe; another item's gold from the same category is a
known-wrong probe. Adversarial items are excluded.

## Judges

The reader and judge are part of the instrument, not the system under test.

- **Pinned per harness.** `longmemeval.py` and `coding_agent_qa.py` read with
  `gpt-4o-mini` and judge with `gpt-4o-2024-08-06` (the LongMemEval judge snapshot).
  `locomo_qa.py` reads with `gpt-4.1-mini` and judges with `gpt-4.1`.
  `BENCH_READER_MODEL` / `BENCH_JUDGE_MODEL` override them and print a comparability
  warning; `OPENAI_BASE_URL` points at a compatible gateway.
- **Grading Loom's answer.** `longmemeval.py --answerer loom-ask` and
  `locomo_qa.py --reader ask` grade `memory.ask`; `--ask-arms` compares `memory.ask`
  configurations on one ingest.
- **Rubrics are files.** `bench/rubrics/entailment.md` is the NLI prompt
  `dialogue_consistency.py` loads. `beam.py` uses the dataset's rubric judge.
- **Agreement.** `locomo_qa.py --second-judge-model` re-grades a sample and reports
  agreement and Cohen's kappa.

Lexical scores exist only to sit beside published lexical tables.
`longmemeval.py --lexical-scores` adds token F1, BLEU-1 and ROUGE-L on a **simplified**
answer (`--simplify-model`, default the judge; else a labelled heuristic). Without
simplification they grade verbosity: a wrong date can outscore a correct sentence
([reference values](./results.md#lexical-scoring-reference-values)). They never replace
the judge.

## Metrics

| Metric                     | Definition                                                                                                                                                  | Computed in                                      |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| recall@K                   | Share of questions with a gold hit in the top K                                                                                                             | `quality.py` `summarise`, `retrieval_recall.py`  |
| MRR                        | Mean of 1 / rank of the first gold hit (0 when none)                                                                                                        | same                                             |
| rank@1                     | Share of questions whose gold ranked first                                                                                                                  | same                                             |
| precision@K                | Gold hits among returned hits, averaged                                                                                                                     | `quality.py`                                     |
| `best_cos_rank`            | Rank of the highest-cosine hit; a gap from rank 1 means fusion put a weaker match first                                                                     | `retrieval_recall.py`                            |
| exact@1, caller-set F1     | Structural code exactness                                                                                                                                   | `code_intel_qa.py`                               |
| abstain precision / recall | Recall = probes abstained on / probes; precision = probes abstained on / all abstains                                                                       | `code_intel_qa.py`                               |
| `placebo@k`                | Per question, as many paths drawn (seeded) from the pool the system returned across all conceptual questions. Recall below it is pool coverage, not ranking | `code_intel_qa.py`                               |
| tokens per answer          | Mean / p90 `tokens_returned` per answered question                                                                                                          | `code_intel_qa.py`, acceptance benches           |
| judged accuracy            | Majority label CORRECT over repeats                                                                                                                         | `_gate.py`                                       |
| flip rate, discordance     | Within-arm share of repeated items whose labels disagreed; between-arm share of pairs whose majority labels differ                                          | `_gate.py` `flip_rate`, `GateResult.discordance` |
| failure stage              | `extraction`, `graph_resolution`, `retrieval_ranking`, `compression_loss`, `reader`, `not_verbatim`                                                         | `failure_taxonomy.py`                            |

The failure stage is computed per missed item, in pipeline order: not recalled is
`retrieval_ranking`; gold in a retrieved excerpt but answered wrong is `reader`; gold only
in the raw evidence behind a retrieved memory is `compression_loss`; gold nowhere
verbatim is `not_verbatim`. `lme_diagnose.py` dumps LongMemEval misses with these labels.
A `reader` regression under unchanged retrieval is the reader's.

Request failures are excluded from ratios, never counted as misses (`code_intel_qa.py`
prints `errors(excluded)`). `quality.py` aborts on any HTTP failure.

## Baselines

Loom compares against techniques and its own arms, under the same instrument on the same
ingest.

| Baseline                                                          | Where                                                                              |
| ----------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Lexical-only, lexical plus query expansion, vector-only retrieval | `make bench-code-legs`: each a paired B arm against the hybrid default             |
| Summary-only memory                                               | `msc_dmr.py` `digest` arm beside `ask`, `search`, `search_recall`, `search_reader` |
| Store verbatim vs extract facts                                   | `memoryarena/` and `memorydata/` `verbatim` / `extract` modes                      |
| Long context, BM25, plain dense retrieval                         | `memoryarena/memory_server.py` arms                                                |
| Coding agent with the plugin off                                  | `code_plane_ablation.py` arm A                                                     |
| Bulk file reads                                                   | `code_shunt_tokens.py` "cold" arm                                                  |
| Brute-force nearest neighbours                                    | `vector_tenant_recall.py`                                                          |
| One strong or one cheap synthesis model                           | `route_replay.py` strong, cheap and cascade arms on frozen retrievals              |
| The source system's native ranking                                | `clickgap_migration_validate.py`: the export's `recall_count` order                |
| Per-plane ablation                                                | `plane_ablation.py` `execution_planes` masks                                       |

## Statistics

### Paired, clustered bootstrap

A ranking change ships on the **lower bound** of the paired delta, not the mean.
`paired_bootstrap` takes per-item deltas (B minus A), resamples whole clusters with
replacement (10,000 resamples, `seed=7`), and reads the 2.5th and 97.5th percentiles. A
gain counts only when the lower bound is above zero. Items about one mechanism move
together, so harnesses pass a cluster key: a conversation, a question type, or for code
the first two path segments (`cluster_of_path`). Too few clusters make the interval too
narrow; read `clusters` beside the bound. `code_plane_ablation.py` adds a paired Wilcoxon
signed-rank test over per-task means across seeds.

### Repeats and the majority label

The reader re-rolls even at temperature 0, and retrieval inside synthesis re-decomposes
the query. `--repeats N` asks and judges each item N times on the same retrieval and keeps
the **majority** label. A tie is WRONG; an item is ERROR only when every run errored.
Gate runs use three repeats (`GATE_REPEATS`). `identical_share` over the repeats'
`top_keys` shows whether a flip was the reader's or the retrieval's. Repeats cut label
noise ([simulation](./results.md#majority-voting-on-simulated-reader-noise)); only more
items cut sampling noise.

### The verdict

Run health is checked before the paired verdict, on every comparison the gate reads
and whatever the flags. A pair of arms is in one of three states, and a harness
prints by the state:

| State      | When                                                                             | What the harness prints and writes                                                                                                                                 |
| ---------- | -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Not judged | Judging is off, or the item has no reference to judge against                    | No accuracy comparison and no gate. Such items are outside the inventory, and their count is printed                                                               |
| Withheld   | An arm has an unfinished item, a broken share above the limit, or no usable item | The run-health lines and the reason. No accuracy of either arm in the comparison's table or record, and no delta, bound, win/tie/loss count or calibrated headline |
| Published  | Every item has a result or a failure receipt, and each arm is within the limit   | The harness's report over the items left after exclusion, beside the run-health lines with the excluded count                                                      |

`--gate` adds the statistical verdict block to a published pair. The gate's
record is part of the report a harness writes, with or without the flag, in
every harness but the two below. A withheld record holds the health counts and
reasons and no numeric comparison field.

Two harnesses print a report of one run beside the comparison, in every state.
`pi_llm.py` prints its table per depth, arm and kind as each round of a depth
finishes, before the gates run: each kind's rates over the questions that were
answered, with the failed ones counted in `errs`, and its accuracy over the
planned questions as `acc_planned`. It runs its gates, and records them, only under
`--gate`. `longmemeval.py --ask-arms` prints the by-type tables and the overall
lines of its first arm, and under `--top-k-sweep` a table per k over every arm.
They count an item that raised or a failed judge call as WRONG, as a run with
one arm does, and the harness writes the gate's record to no file.

A run can make more than one comparison, and then exactly one of them gates.
The gating comparison is fixed in the harness and named before the run's first
write, so no result chooses it; the exit code follows its verdict alone. The
others are descriptive: a harness prints and records them, labelled as such,
and they set no exit code. `pi_llm.py --gate` asks every question in two arms
on one ingest, right after the last write and again once the store has settled
([corrections and time](./running.md#corrections-and-time)), and makes three
comparisons:

| Comparison                                                   | Role        |
| ------------------------------------------------------------ | ----------- |
| Two-fact minus one-fact questions, in the settled arm        | Gating      |
| Two-fact minus one-fact questions, in the at-once arm        | Descriptive |
| The settled arm minus the at-once arm, on the same questions | Descriptive |

The third has no threshold and no verdict: it reports the delta and its
interval. A row of the settled arm records whether a read found the store
settled before it was asked, and the gating comparison is over all the arm's
rows, settled or not: leaving out the namespaces that did not settle would
select the episodes by their outcome.

#### Run health

The inventory is the `expected` keys a harness passes, every key of either arm
and every key with a failure receipt. In each arm an item is one of:

- **Unfinished**: no label and no receipt, so nothing says the item ran. One
  unfinished item withholds the comparison at any limit.
- **Broken**: a failure receipt from the harness, with or without a label, or
  labels that all errored. The receipt says the item ran and why it has no
  usable result.
- **Usable**: at least one judged label. One judged repeat outvotes errored
  repeats. Label disagreement is a repeat-stability reading, not a broken run,
  and a wrong answer or an abstention is not a failure receipt.

A harness that knows its plan passes it as `expected`, so an item absent from
both arms is unfinished. Without a plan the inventory is the union of the two
arms' keys: an item one arm lacks is unfinished, and an item both lack is not
seen. `locomo_qa.py --compare` and `membench.py --compare` read two result files
that carry no plan, so two files that hold different questions are withheld.
`route_replay.py rejudge` reads the questions its replay saved in the results
file; for a file that saved none it reads the union of the arms' rows and prints
that the plan was not recorded.

| Harness                                | Inventory                                                                                        | Receipt of a broken run, and its reason                                                                                                                                                                                                            | Receipt of a build that wrote no memory (`zero_evidence`)                                                                                                  |
| -------------------------------------- | ------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `locomo_qa.py --compare`               | The union of the two files' questions                                                            | `ingest_errors` above 0 on the question's row, copied from its conversation build's `errors` (`failed_ingest`); a label of `ERROR`, from a failed search, reader or judge request (`all_repeats_errored`)                                          | `memories_written` of 0 on the question's row, copied from its conversation build's `written`. The cell is empty for a conversation with no turn to ingest |
| `longmemeval.py --ask-arms`            | The union of the arms' judged rows                                                               | `judge_rationale` starting `item error:` (`item_error`); on a single-trial row, `judge_rationale` starting `judge error` (`judge_error`). A row with `repeat_labels` is read by its labels: a failed judge call among its repeats is a WRONG label | `built` on the item's first row, with `memories_written` of 0 and `build_segments` above 0. It marks every row of the question, in each arm                |
| `membench.py --compare`                | The union of the two files' `qid`s                                                               | `error` on the row (`execution_error`)                                                                                                                                                                                                             | `memories_written` of 0 on a row whose `stored_chars` is above 0                                                                                           |
| `pi_llm.py --gate`                     | In each arm, each (episode, depth, time) the run asks as both a one-fact and a two-fact question | `error` on the question's row: `namespace_not_registered` when the registration of its episode's namespace was not confirmed; else the `code` of the refusal that stopped it (the server's error code, or `NETWORK`); else `request_error`         | None: a write that returns no written row is read as an ordinary answer, and a failed write is a broken run under the receipt of the third column          |
| `route_replay.py replay` and `rejudge` | The replayed questions that have a reference                                                     | `search.abstain_code = capture_error` on the frozen question, in both arms (`capture_error`); a verdict of `error`, from a failed ask or judge call (`all_repeats_errored`)                                                                        | None: it ingests nothing                                                                                                                                   |
| `relied_on_sweep.py`                   | Every question of the dataset                                                                    | `Row.error` from the search request (`request_error`)                                                                                                                                                                                              | None: it ingests nothing                                                                                                                                   |

An item is a broken run with the reason `zero_evidence` when the run built its
namespace, its history had something to ingest, and the build wrote no memory:
the item is answered from an empty namespace. The three harnesses that build a
namespace from a dataset's history, `locomo_qa.py`, `longmemeval.py` and
`membench.py`, record it, each in the field the table names:

- The reason is recorded where the build is: on each arm of
  `longmemeval.py --ask-arms`, which share one ingest, and under `--compare` in
  the file of the run that built the namespace. The item leaves both arms'
  denominators either way.
- A row on a reused namespace (`--reuse-csv`, `--namespaces-json`,
  `--namespace-json`) is never a `zero_evidence` receipt: that run did not
  build the namespace, and the file of the run that did holds the build.
  `locomo_qa.py` and `membench.py` leave its `memories_written` empty, not 0;
  `longmemeval.py` leaves `built` empty beside a `memories_written` of 0.
- A history with nothing to ingest, no session or no turn, is not a broken
  run: it had no evidence to write.
- An item has one reason. A failed ingest or a run that raised keeps its own
  (`failed_ingest`, `item_error`, `execution_error`), whatever the count.

`pi_llm.py` builds its namespaces from the episodes it generates, one
`memory.set_from_messages` call per update, and has no such receipt: an episode
whose writes all return no written row is asked from an empty namespace, scored
as an ordinary answer and kept in both denominators.

The receipt reads what the build wrote, not what a search recalled: an arm that
recalls nothing has a wrong answer, not a broken run. The count is the rows the
build's `memory.set_from_messages` calls returned as written. A deferred call
returns none, so a build whose calls were all deferred reads as having written
no memory: the harness asks without waiting for the queue. `membench.py`'s
`evidence_sessions` counts the evidence steps the dataset annotates for the
item: it is equal in both arms, and 0 is an item with no evidence to score. Zero
evidence recalled, zero build tokens and zero annotated evidence do not
establish a broken run, and accuracy, recall and token counts are not receipts.
A `locomo_qa.py` or `membench.py` result file with no `memories_written` column
reads as no count, and a conversation CSV with no `ingest_errors` column reads
as no failed ingest: a summary's totals cannot be attributed to individual
questions.

An item unusable in either arm leaves both accuracy denominators. `excluded`
counts distinct excluded item keys, not the sum of the arms' error counts.
Each arm reports `expected`, `unfinished`, `broken`, `broken_share` and reason
counts. Its broken share uses the expected item count **before** exclusions.
A harness computes its report over the items the gate paired
(`GateResult.keys`), so the report and the verdict read the same rows.

`--gate-failure-limit` is the largest broken share an arm may have, from 0 to 1.
The default is **0.05 (5%) per arm**, printed with every result. A share exactly
at the limit is allowed; a share above it withholds the comparison. No value
allows an unfinished item or a pair with no usable item, and no flag overrides a
withheld verdict.

#### Failure-limit evidence

The default is a policy value. Stored outputs bracket it and do not fix it, and
it is not a calibrated guarantee of an unbiased comparison:

| Stored output                                                                                                                                                                               | Recorded failures                                                                    | Interpretation                                                                                                                                                           |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| [Glossary curation](../../bench/results/glossary_dashboard_curation.jsonl)                                                                                                                  | 3/142 requests per arm (2.11%); 6/142 distinct pairs excluded (4.23%)                | HTTP errors, with one successful repeat for every affected question. Grouping the two repeats gives 0/71 questions with both attempts failed in each arm.                |
| [Parser downstream](../../bench/results/docparse_downstream.json)                                                                                                                           | Text-layer failed ingests affect 17/212 queries (8.02%); 5/54 documents fail (9.26%) | Query and document denominators differ. One failed document has no query. These are parser-capability failures, not evidence of a transient infrastructure failure rate. |
| [Conversation QA](../../bench/results/locomo_qa.summary.json), [long-memory QA](../../bench/results/longmemeval_s.csv), [multiple-choice QA](../../bench/results/membench_observation.json) | No recorded failures in the inspected outputs                                        | These establish examples with no recorded errors, not a failure-rate distribution.                                                                                       |

Five percent allows the sparse request failures in the glossary example when
each request is the comparison unit, while withholding a comparison with the
parser example's affected-query share. It caps broken items at one in twenty
per arm. Any limit between 2.11% and 8.02% separates those two examples, so
the observations bracket the value and do not determine it.

Do not pool these harnesses or substitute request failure rates for item rates
after majority voting. The parser data illustrates the effect of failed ingest
on a denominator; it does not change that harness's scoring contract. Likewise,
agent turn-budget exhaustion is an intended task outcome in the agent benchmark,
not an infrastructure-error sample for setting this limit.

The per-arm limit does not bound selection bias. Disjoint failures can exclude
up to 10% of the pairs when each arm loses 5%; the reported `excluded` count
shows that union. Failures concentrated on difficult questions can bias even a
smaller exclusion. The stored outputs hold too few runs with a known inventory
and item-level failure receipts to calibrate the limit for the judged harnesses.

Recompute the nonzero observations without provider calls:

```bash
.venv/bin/python - <<'PY'
import json
from collections import defaultdict
from pathlib import Path

root = Path("bench/results")
arms = defaultdict(list)
for line in (root / "glossary_dashboard_curation.jsonl").read_text().splitlines():
    row = json.loads(line)
    if "arm" in row:
        arms[row["arm"]].append(row)
for arm, rows in sorted(arms.items()):
    failures = sum(bool(row.get("error")) for row in rows)
    questions = defaultdict(list)
    for row in rows:
        questions[row["question"]].append(row)
    failed_items = sum(all(row.get("error") for row in rs) for rs in questions.values())
    print(arm, "failed requests", failures, "/", len(rows), "failed items", failed_items, "/", len(questions))
data = json.loads((root / "docparse_downstream.json").read_text())
for arm, states in sorted(data["states"].items()):
    failed = sum(states.get(q["file"]) not in ("ready", "partial") for q in data["queries"])
    print(arm, "queries with failed ingest", failed, "/", len(data["queries"]))
PY
```

#### Statistical verdict

`paired_gate` returns one of four verdicts. For a pair that passes run health it runs
the bootstrap over the arms' majority labels:

| Verdict      | Condition                                                                                                                           |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| `withheld`   | run health fails: an unfinished item, a broken share above `--gate-failure-limit`, or no usable item. No interval is computed       |
| `pass`       | the 95% lower bound clears `--gate-min-delta` (0 by default; a negative value is a non-inferiority gate)                            |
| `fail`       | the 95% upper bound is below the threshold                                                                                          |
| `unresolved` | the interval straddles it. Inside a measured null band (`--gate-band`) that is the noise floor; outside it the run is under-powered |

Items unstable within either arm's repeats are also reported as a stable-only pair.

Pass and fail read the interval alone. The reason of an unresolved verdict states the
delta and its distance from the threshold, `|delta − threshold|`, which is the number the
band is compared with: a delta of −2.5 against a threshold of −4 is 1.5 points from it.
Under a band passed as `--gate-band` the reason says whether that distance is inside or
outside the measured band. Under the default (`DEFAULT_BAND_PP` = 4.0 pp) it says the null
band was not measured for this run and sorts the distance as neither: the run needs
more items, or a measured band. A passed band equal to the default reads as the default.

**Measure your own band.** The default came from one harness and one reader. Run the same
configuration as arms A and B with `--repeats 3 --gate`, and pass the result's wider side
(`band_from_null`) as `--gate-band` on the real comparison. A withheld pair measures no
band.

### How wide the interval is

Width depends on how many paired items the arms disagree on, not only on n. These rows are
`paired_bootstrap` on fixed deltas (+1 = B right and A wrong, −1 the reverse, 0 = agree):

| n                    | Wins / ties / losses             | Mean delta | 95% interval      | Reading                                        |
| -------------------- | -------------------------------- | ---------- | ----------------- | ---------------------------------------------- |
| 60                   | 1 / 59 / 0                       | +1.7 pp    | +0.0 .. +5.0 pp   | One question; the bound does not clear zero    |
| 30                   | 2 / 26 / 2                       | 0          | −13.3 .. +13.3 pp | A same-config pair: a 13-point swing is inside |
| 60                   | 5 / 50 / 5                       | 0          | −10.0 .. +10.0 pp |                                                |
| 164                  | 13 / 138 / 13                    | 0          | −6.1 .. +6.1 pp   |                                                |
| 500                  | 40 / 420 / 40                    | 0          | −3.6 .. +3.6 pp   |                                                |
| 60                   | 6 / 52 / 2                       | +6.7 pp    | −1.7 .. +16.7 pp  | A "7-point gain" that is unresolved            |
| 60                   | 8 / 50 / 2                       | +10.0 pp   | +0.0 .. +20.0 pp  | The bound only reaches zero: not a pass        |
| 500                  | 40 / 440 / 20                    | +4.0 pp    | +1.0 .. +7.0 pp   | A smaller gain that passes because n is larger |
| 60, 6 clusters of 10 | 8 / 50 / 2, wins in two clusters | +10.0 pp   | +0.0 .. +30.0 pp  | Correlated items widen the interval            |

```bash
.venv/bin/python - <<'EOF'
from bench.bootstrap import paired_bootstrap
def row(w, t, l, clusters=None):
    d = [1.0] * w + [-1.0] * l + [0.0] * t
    print(paired_bootstrap(d, clusters).line(unit="pp", scale=100))
row(1, 59, 0); row(2, 26, 2); row(5, 50, 5); row(13, 138, 13); row(40, 420, 40)
row(6, 52, 2); row(8, 50, 2); row(40, 440, 20)
row(8, 50, 2, [f"c{i // 10}" for i in range(60)])
EOF
```

### Set sizes

Small sets cannot rank close arms.

| Set                                    | Size                         | One item is                       |
| -------------------------------------- | ---------------------------- | --------------------------------- |
| `synthetic_memory_qa.json`             | 15 questions                 | 6.7 points: catches collapse only |
| `code_intel_qa.jsonl` conceptual slice | 36 of 60 questions           | 2.8 points                        |
| Algorithm-gate fixtures                | 19 extraction, 2 graph cases | a smoke test                      |
| `code.ask` cache pairs                 | 42 paraphrase, 43 different  | more than 2 points                |

### Judge calibration

`bench/judge_calibration.py` measures the judge's true- and false-positive rates on the
probes. Observed accuracy is `TPR·p + FPR·(1−p)`, so a paired delta shrinks by Youden's
`J = TPR − FPR`. With `--judge-calibration <json>` the gate reports `Δ/J` and widens the
interval by the calibration set's own variance (delta method). A judge with `J ≤ 0`
carries no information; inputs pass through unchanged.

## Raw sessions vs extracted memory

`bench/raw_sessions.py` answers each LongMemEval-S and BEAM question with one bounded
agent loop per arm: over extracted memory (`extracted`), over the recorded sessions
(`raw_sessions`), over both (`both`), and through the plugin's own hooks and tool listing
(`shipped`). The gate reads `raw_sessions − extracted` against a margin: −3 pp on
LongMemEval-S and −5 pp on BEAM 500K. BEAM 100K is descriptive. `make
bench-raw-vs-extracted` runs the stages ([running](./running.md#raw-sessions-vs-extracted-memory)),
and `python -m bench.raw_sessions decide` reads their records against the
[decision rows](#raw-sessions-vs-extracted-memory-decision-rows).

The study is an internal decision tool, not a published comparison. One agent loop serves
every arm, and one model (`--model`) is the agent, the judge and every server LLM role, so
the judge grades its own model's answers; on LongMemEval the gate reads them through
[judge calibration](#judge-calibration-on-longmemeval). That instrument chooses between
Loom's own defaults; it does not rank Loom against other systems. Its numbers go to the
pull request that acts on the decision rows and not to [results](./results.md), and its
[coverage](./coverage.md) row stays Harness only.

### Fractional scores

BEAM grades an answer by its rubric: each rubric item scores 1, 0.5 or 0, and the answer
scores their mean. `paired_score_gate` takes these scores. An item enters as the mean of
its repeats' scores, and the interval is the paired, clustered bootstrap of the score
delta. Run health is read as for labels: a score is a judged run, a failed judge call an
errored one. Judge calibration does not apply, since its correction is defined for binary
labels.

### Few clusters

Questions about one BEAM chat move together, so BEAM clusters by chat: 35 chats at 500K
and 20 at 100K. Below 50 clusters (`FEW_CLUSTERS`) the percentile bootstrap undercovers,
so a pass or a fail stands only when the paired sign-flip test on the cluster means
confirms it, one-sided, with p below 0.025 (`SIGN_FLIP_ALPHA`). Otherwise the verdict
turns unresolved. The test is exact over every sign vector up to 16 clusters and a seeded
Monte Carlo of 20,000 vectors above that. The report prints the t interval of the cluster
means, `mean ± t(0.975, G − 1) · sd / √G`, beside the bootstrap. Five clusters can
confirm nothing: the smallest exact p is 1/32.

### The band at the gate's n

A second `raw_sessions` arm (`raw_sessions_aa`) on a sample of the items measures the
noise band (`band_from_null`). A half-width shrinks as 1/√n, so the gate reads the band
scaled to its own n: `band × √(n_AA / n_gate)`. The listing comparison runs on the A/A
sample's n and reads the band unscaled. A plan with no A/A sample, such as the pilot,
reads the 4 pp default.

### Both against each single arm

"Both clearly best" is two gates, `both − extracted` and `both − raw_sessions`, each at a
margin of 0, and both lower bounds must clear 0. Comparing `both` with whichever single
arm scored higher would pick the comparison after seeing the result.

### The scale gap

"Gap widens with scale" compares the gate's delta at BEAM 500K with the one at BEAM 100K.
The two scales hold different chats, so the samples are independent:
`two_sample_cluster_bootstrap` resamples chats within each scale, never from the pooled
set, and takes the difference of the two mean deltas (10,000 resamples, seed 7). With 20
and 35 chats the percentile interval undercovers, so `decide` also reads the Welch t
interval of the two sets of chat means, and the row holds only when both upper bounds are
below 0.

### Judge calibration on LongMemEval

A LongMemEval run calibrates its judge on probes built from the planned items, 100
known-correct and up to 100 known-wrong (seed 7), and reports the gate as `Δ/J` with the widened interval, as in
[judge calibration](#judge-calibration). A calibration with no positive or no negative
probe is dropped, and the gate reads uncalibrated.

### Cache cost, modelled and observed

Each turn records the API's own usage, and `observed_usd` prices it with the cache reads
and writes it reports. A cache hit depends on what ran just before on the same key, so the
arms are compared on `modelled_usd`: each request reads the prefix the request before it
wrote and writes the rest at the 5-minute rate, a single request is uncached, and a prefix
below the model's cache minimum is neither written nor read. The report prints both. The
decision rows that ask which arm is cheaper read tokens per question, build tokens per
namespace / Q plus loop tokens, at Q = 1 and Q = 10.

### Tool results as the model reads them

An arm's tool result is the lean rendering an MCP client gets
(`server.transport.lean_results`), with diagnostic keys and empty values dropped. A
result over 12,000 characters, about 4,000 tokens, is cut to fit: a JSON object keeps
the leading items of its largest list and counts the rest in `truncated_items`, and other
text ends with a marker saying how much was cut. Every arm reads its results under the
same cap.

## Raw sessions vs extracted memory: decision rows

`python -m bench.raw_sessions decide` prints each QA row whose condition holds, with what
changes and the evidence it read, then the rows it could not decide (a record that lacks
an input) and the rows that did not match. A row that moves a default also names the
surface measured. A gate condition reads the verdict in its record, so a few-cluster
verdict the sign-flip test did not confirm is unresolved here too. Each plan pins a hash of
these rows and the thresholds their conditions compare against; a paid run refuses a plan
written under other rows, and `decide` a record planned under them, so the rows cannot
change once the results are known.

| Row                                 | Condition                                                                                                                                                                                         | What changes in Loom                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Raw is as good and cheaper          | The LongMemEval-S gate passes at −3 pp and the BEAM 500K gate at −5 pp, raw sessions cost fewer tokens per question at every Q ≤ 10, and the lower bound of `shipped − both` is at or above −5 pp | The install question defaults to recording on for the user's own namespaces. Plugin extraction narrows to standing rules and decisions and stops extracting episodic facts. The `loom_search` and `context.pack` conversation legs stay on by default; in a shared namespace they serve the caller's own sessions unless recording is on, with a one-time notice and attribution on every hit. `cost.summary` extraction spend per session tracks the effect. |
| Raw is as good but dearer or slower | Both gates pass as above, and raw sessions cost more tokens per question at some Q ≤ 10 or their p95 question time on the tail items is more than twice extracted's                               | No default change. Session recall stays on the explicit and history-cue path.                                                                                                                                                                                                                                                                                                                                                                                 |
| Both clearly best                   | On LongMemEval-S the lower bounds of `both − extracted` and `both − raw_sessions` are both above 0                                                                                                | Keep extraction and turn hits together. The history-cue hook pass becomes an any-prompt pass when `shipped` confirms the gain. Recording is still asked only through the install question.                                                                                                                                                                                                                                                                    |
| Raw clearly worse                   | The LongMemEval-S gate fails: its upper bound is below −3 pp                                                                                                                                      | Extraction stays the default. A question type where raw sessions win (lower bound above 0) becomes a routing rule: `phrase` and identifiers go to the lexical leg. Otherwise turn hits stay on the history-cue path only.                                                                                                                                                                                                                                     |
| Gap widens with scale               | On BEAM, Δ(500K) − Δ(100K) is below 0, and both its bootstrap upper bound (chats resampled within each scale) and its Welch t upper bound are below 0                                             | Extraction stays on for long-lived and shared namespaces even when "Raw is as good and cheaper" holds.                                                                                                                                                                                                                                                                                                                                                        |
| Surface loses the value             | On LongMemEval-S the upper bound of `shipped − both` is below −5 pp                                                                                                                               | No default change. Fix the surface first (hook gate, `answer_first`, `loom_search` description), then run only `shipped` again, without re-ingesting.                                                                                                                                                                                                                                                                                                         |
| Listing wins                        | The lower bound of `shipped_listed − shipped` on the listing items is above the A/A band, and op planning loses no tool accuracy on the existing tasks when `conversation.search` is listed       | List `conversation.search` in the `coding` and `core` toolsets, with its measured token cost and a raised listing ceiling. Otherwise it stays unlisted.                                                                                                                                                                                                                                                                                                       |
| Unresolved                          | The LongMemEval-S or the BEAM 500K interval straddles its margin                                                                                                                                  | No default change. Add BEAM 1M; never run the same design again.                                                                                                                                                                                                                                                                                                                                                                                              |

### Corrections rows

The Harbor corrections study (`corrections report`) reads these. Its verdicts come from
`bench.session_ab.metric_verdicts` against `no-loom`. With one repository profile it
prints `single repository: descriptive only` in place of any row. Its numbers stay
internal too and do not go to [results](./results.md).

| Row                                                           | Condition                                                                                                                                            | What changes in Loom                                                                                                                      |
| ------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Memory cuts repeat corrections                                | On both repositories, `session-memory` or `both` reads `reduces` on repeat corrections                                                               | Corrections become the headline coding metric beside cost and time, and the capture defaults that won stay.                               |
| `session-memory` cuts corrections, `recording-only` does not  | `session-memory` reads `reduces` on corrections against `no-loom` and against `recording-only`; whether the QA arms tie is read from `decide`        | Extraction earns its cost by serving rules proactively, and plugin extraction narrows to standing rules and decisions.                    |
| No memory arm cuts corrections                                | No Loom arm reads `reduces` on corrections, and every Loom arm's gain is bounded below the minimal effect                                            | No default change. Capture precision and repository instructions become the priority.                                                     |
| Stale-rule corrections > 0                                    | A Loom arm makes more stale-rule corrections than `no-loom` over the tasks that tested the new rule in both series                                   | The rule-replacement fixture becomes a blocking gate for capture changes.                                                                 |
| Primer or Loom-initiated cost grows with no fewer corrections | A Loom arm that does not reduce corrections injects more tokens or starts more Loom turns over tasks 5–8 than over tasks 1–4 (t lower bound above 0) | The session-start budget is cut for that arm's surface.                                                                                   |
| Unresolved                                                    | No arm reduces corrections, and some arm's gain interval still reaches the minimal effect or has too few pairs                                       | No default change. Here the owner may add repeats through a relaunch with a raised --repeats; that is a second look at the same question. |

## When two numbers compare

All of these must match. If one differs, label the comparison non-comparable.

| Must match                | Why                                                                                         |
| ------------------------- | ------------------------------------------------------------------------------------------- |
| Axis                      | Recall@K and judged accuracy are different metrics                                          |
| Reader and judge          | A stronger reader moves reasoning-heavy categories; a different judge moves labels          |
| Dataset split and slice   | LongMemEval oracle vs S, LoCoMo categories 1–4 vs 1–5, a lane vs the whole file             |
| Search mode               | The unpinned default is `LOOM_MEMORY_SEARCH_DEFAULT_MODE`; another mode is an ablation      |
| Embedder and server build | An embedder swap moves the whole similarity scale; `quality.py`'s `.meta.json` records both |
| Index revision (code)     | `code_intel_qa.py` names the `as_of.commit` that served the answers and the stale count     |
| Crediting                 | A `--credit` run reinforces what it reads                                                   |
| Accuracy denominator      | Leaving abstentions out flatters an arm that abstains more                                  |

**Abstentions.** The judged gate counts an abstention as wrong. `route_replay.py` reports
both: `accuracy` = correct / (correct + wrong), and `accuracy_abstain_wrong` = correct /
(correct + wrong + abstained), the gate's denominator. Errored asks are out of both, and
an abstention on a question that was never to be judged, because judging is off or the
question has no reference, is out of the second as it is out of the gate. Quote the one
the verdict reads, and name it.

**Upper bounds and placebos.** Mined code lanes run against an index that contains every
fix (`fix_in_index` on each ablation task): quote paired deltas, not absolutes. Recall
that does not beat `placebo@5` / `placebo@10` is pool coverage. A tiny set makes the
placebo trivially strong. A set most arms score near the ceiling on cannot separate them;
read per-category results and the stable-only pair.

## Fake providers make scores meaningless

A checkout's `.env` runs `LOOM_EMBEDDING_MODEL=fake-ngram-3072`, CI runs `fake-ngram-1024`,
and both run `LOOM_LLM_PROVIDER=fake` (the released stack embeds with `local` and keeps the
fake LLM). The fake embedder (`server/embedding/fake.py`) hashes character
trigrams into buckets, so similarity tracks spelling, not meaning. The fake LLM
(`server/llm/fake.py`) returns shaped JSON keyed off an anchor phrase, so pipelines run
without extracting anything real. Under them:

- recall measures string overlap between question and stored text;
- extraction benches measure the fake's output, not the prompt;
- the similarity gates use their scalar defaults, because adaptive calibration skips fake
  embedders.

A green gate on fake embeddings is worse than no gate: it reports safety that was never
measured. So `make bench-quality-gate` and `make bench-code-intel` are not in CI
(enforcing them needs a paid provider secret), and CI runs only the pure scoring code
(`pytest bench`) and the gate functions' unit tests (`quality.gate`: the boundary passes,
0/0 fails). Set `LOOM_REQUIRE_REAL_PROVIDERS=true` on a bench server so a fake or
key-less provider makes `/v1/health` report `degraded` before you spend a run.

## Reproducibility controls

| Control                    | Mechanism                                                                                                                                                                          |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Deterministic resampling   | `paired_bootstrap` and `paired_gate` are deterministic under `seed`; the gate records `resamples` and `seed`                                                                       |
| Deterministic samples      | Sample flags take a seed (`musique.py --seed`, `judge_calibration.py`, mined-lane samples)                                                                                         |
| Recorded server instrument | `quality.py` writes a `.meta.json` with `embedding_model`, `embedding_dim`, `llm_model`, `llm_provider`, `build_commit` from `/v1/health`; `code_intel_qa.py` names `as_of.commit` |
| Pinned scope               | Search harnesses send `namespace_scope: "this"`, so rows from other readable namespaces never enter the window. Ad-hoc probes must too                                             |
| Evaluation reads           | `measurement_fields()` sends `auto_touch: false` / `reinforce: false`; `--credit` opts in; on a namespace read before, pass `reinforcement_weight: 0` or use fresh rows            |
| Fresh namespaces           | One throwaway namespace per item or conversation, erased at the end                                                                                                                |
| Warm-up                    | `search_latency.py --warm 1` discards the first call per query, so embedding-cache misses do not count as retrieval                                                                |
| Token lifetime             | Mint a token that outlives the run ([running](./running.md))                                                                                                                       |

### Bench namespaces

Harnesses that seed data create throwaway namespaces (`lme-…`, `locomo-…`, `mab-…`,
`qabench-…`; new harnesses use `bench-`). `bench/bench_namespaces.py`:

- registers each before its first write with `traffic_class = "bench"`, `kind = "bench"`
  and `capture_generation_io = True` (default);
- runs the work inside `erase_on_exit`, which erases the minted names, at most 50 per
  `erasure.request`, when the run ends, fails or is interrupted, so no request waits on
  more than 50 namespaces. The body sets `external: false`, so no external backend is
  touched;
- with `--keep-namespaces`, keeps them for a later re-score (`--namespaces-json`) and
  registers them `kind = "memory"` so the idle collector leaves them.

Erasure needs an org-admin token. `bench/raw_sessions.py` instead erases each namespace
with an erasure of its own (scope `namespace`), which admin on that namespace may request.
On a refusal the harness logs the `loom namespaces-gc` command. The `namespace_gc` worker
purges idle `kind = bench` namespaces after `LOOM_NAMESPACE_GC_IDLE_HOURS`, and minted
names start with a prefix in `LOOM_NAMESPACE_BENCH_PREFIXES`, so aborted runs are found
too.

### HTTP policy

Harnesses post through `bench/_http.py` (`post` / `apost` return the response,
`post_json` / `apost_json` the body):

| Response                                      | Policy                                                                                                         |
| --------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| 429                                           | waits out `Retry-After` (1 s when absent, clamped to 0.2–60 s) and retries; a wait does not use the 5xx budget |
| 5xx                                           | retried with a `0.5 × 2^n` s backoff until `attempts` requests have been sent                                  |
| any other status ≥ 400, or the last 429 / 5xx | raises `httpx.HTTPStatusError` with the start of the body                                                      |
| transport error                               | propagates; a harness that rides out a restart keeps its own loop                                              |

`post`, `apost`, `post_json` and `apost_json` take `headers`, sent with the request. The
bearer header comes from `token` alone: a key that is `authorization` in any letter case
raises `ValueError`.

## Sources of bias

| Source                   | Effect                                                                             | Mitigation in the code                                                                                                                  |
| ------------------------ | ---------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Author-written sets      | The people tuning the system wrote the synthetic set and chose its threshold on it | Keep it a smoke gate; decide rankings on public or use-labelled sets                                                                    |
| Lenient substring gold   | A verbose excerpt can contain a gold word by accident                              | MRR, rank@1 and precision@K beside recall                                                                                               |
| Upper-bound code lanes   | The index already contains every fix                                               | Header warnings, `fix_in_index`; quote paired deltas only                                                                               |
| Model-authored gold      | The third-party code-search labels were written and checked by models              | `secondary` paths never credited; paired reading only                                                                                   |
| Labels by use            | A relied-on set contains only what the current ranking surfaced                    | Paired sweep on the bootstrap bound; one source among several                                                                           |
| Judge leniency           | An LLM judge passes topical-but-wrong answers at some rate                         | `judge_calibration.py` TPR/FPR, `--second-judge-model`                                                                                  |
| Judge and reader drift   | A provider revision behind a pinned name changes labels                            | Pinned snapshots where the dataset names one; run both arms together                                                                    |
| Self-reinforcement       | Crediting reads reinforce what the next pass ranks                                 | Evaluation reads by default                                                                                                             |
| Excluded errors          | If failures cluster on hard items, the ratio rises                                 | Error counts printed; the gate prints the excluded count and withholds above `--gate-failure-limit`; `quality.py` aborts on any failure |
| Leakage in agent benches | An agent finds the fix through the network or git history                          | The ablation's exclusion ledger drops such cells, fail-closed                                                                           |
| Saturation               | Categories most systems ace cannot rank arms                                       | Per-category results; the stable-only pair                                                                                              |
| Harness parity           | External testbeds wrap every query in their own template for every method          | The adapters keep that parity                                                                                                           |

## Source entry points

- `bench/_gate.py`: `paired_gate`, `RunHealth`, `WithheldResult`, `printed_lines`,
  `verdict_for`, `majority_label`, `flip_rate`, `JudgeCalibration`,
  `measurement_fields`, `add_gate_arguments`.
- `bench/bootstrap.py`: `paired_bootstrap`, `cluster_of_path`, `paired_sign_flip`,
  `t_interval`, `two_sample_cluster_bootstrap`, `welch_t_interval`.
- `bench/raw_sessions.py`: `analyse`, `stage_check`, `decide`, `DECISION_RULES`.
- `bench/judge_calibration.py`: `build_probes`.
- `bench/bench_namespaces.py`: `register_body`, `erase_on_exit`, `erase_on_exit_sync`.
- `bench/failure_taxonomy.py`: `classify_answer_failure`.
- `bench/answer_scoring.py`: `token_f1`, `bleu1`, `rouge_l`, `cohen_kappa`.
- `bench/agent_command.py`: `build_request`, `parse_reply`, `child_environment`,
  `run_command` ([run an agent as a command](./running.md#run-an-agent-as-a-command)).
- Tests: `tests/unit/test_bench_gate.py`, `test_bench_run_health_harnesses.py`,
  `test_bench_bootstrap.py`, `test_bench_judge_calibration.py`,
  `test_bench_namespaces.py`, `test_bench_failure_taxonomy.py`,
  `test_answer_scoring.py`, `test_bench_gate_help_renders.py`,
  `test_bench_agent_command.py`, `test_bench_raw_sessions.py`,
  `test_bench_make_target.py`.

## Related

- [Running](./running.md) and [results](./results.md).
- [Retrieval and ranking](../concepts/retrieval-and-ranking.md): what moves a ranking.
