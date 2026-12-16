# Python E2E evaluation: Flask

The factory solves the same three public historical Flask issues across five
arms: no Loom, Tree-sitter, tree-sitter with historical memory, SCIP, and SCIP with historical memory.
Claude chooses every Loom call. Source revisions, issue text, model, ordinary
source tools, resource limits and independent tests match across the arms.

These harder issues (4074, 4230, 4642, the suite lock's `primary_tasks`) were
selected before measuring their solver outcomes. The suite lock holds five more
(4045, 4575, 4935, 4992, 5014) that only the [corrections study](#conventions)'s
eight-task series runs; they were chosen by their base commits and what their
reference patches add, also before any solver outcome. Earlier development results
informed harness changes. Seven of the eight locked tasks come from the pinned
SWE-bench dataset; callback-order task 4230 uses the original upstream issue and
regression test. The source and test patches remain unchanged.
Three task clusters and repeated attempts cannot establish a general Flask win.

## Run

Follow [REPRODUCE.md](REPRODUCE.md). From the repository root with Python 3.12,
a local Docker daemon and an Anthropic API credential:

```bash
python3 -m examples.software_factory plan --eval flask
ANTHROPIC_API_KEY=... python3 -m examples.software_factory run --eval flask --output ./factory-run
```

The launcher prepares isolated services, source indexes, dependency images and
verifiers. Three issues, five arms and three repeats produce 45 coding attempts. Nine blind
fixed-only judgments use the same Opus 5.5 model. Harbor retries are disabled. Each attempt
uses a fresh native Claude Code session. Claude chooses when to stop; no extra
review turn is supplied by the evaluator.

## Historical knowledge

[historical_memories.json](memory/historical_memories.json) contains 30 short
project notes, including 14 code-linked notes. Public source URLs, content hashes,
publication and edit times, per-task cutoffs and excluded target discussions are
recorded beside the notes. Setup verifies source content before ingestion.
The facts concern prior architecture, compatibility and known pitfalls. The
corpus contains no reference fixes or hidden test requirements.

The two memory arms have optional native memory tools and private writable
namespaces containing historical facts. Code-only arms have no historical memory namespace or memory write permission. Facts are retrieved through
memory tools and code-linked lessons, with none inserted into prompts. Ordinary
project-note tools are disabled. This comparison measures the
combined contribution of historical knowledge and its native retrieval. It does
not isolate linking from the extra information; that needs a matched-facts ablation.

Every arm starts from the same pre-fix Git commit. Setup writes the dated
historical facts against that index and reads each one back. Each code-linked
fact must have a fresh anchor within its declared files before any solver runs.
This measures retrieval of accumulated project knowledge on current code.

## Verification and reporting

The model sees the public issue and can list, read and search the public
base-revision implementation, docs, examples and test sources. Claude can edit and test its ordinary checkout. Only implementation changes
are submitted for hidden grading. Reference patches, future Git history and
evaluator inputs stay outside its environment.
The independent hidden verifier decides success. Full-suite regressions and the
blind judge are separate measurements; authored tests do not establish success.

[Harbor reports](../../harbor/README.md) retain hidden success, blind fixed judgments,
full-suite regressions, agent and end-to-end time, agent plus Loom provider cost,
tokens, test runs, Loom selections and persisted memory writes. Setup, judging and
unpriced infrastructure are reported separately. Failed attempts remain included;
unknown values remain unknown. Zero optional Loom calls is valid.

The targets are 9/9 hidden successes per arm and at least 20% lower agent time and
provider cost than the paired baseline. They are hypotheses, not measured claims.
Read [PILOT.md](PILOT.md) for the comparison policy and
[the architecture](../../../../docs/architecture/software-factory-evaluation.md)
for the sandbox and source boundaries.

## Conventions

[conventions.json](conventions.json) holds the coding rules the
[corrections study](../../harbor/README.md#corrections-study) states only by correcting
the agent. The series runs the eight tasks in base-commit order: 4045, 4074, 4230,
4575, 4642, 4935, 4992, 5014. Each convention has a line check over
`src/flask/**/*.py`, a `marker` that finds the rule in text Loom serves, the first
task it is active on, a `not_default` reason and a `default_line`: a line Flask writes
that the rule rejects.

| Pair        | Lines it checks                            | Old rule, tasks       | New rule, tasks   | What Flask writes      |
| ----------- | ------------------------------------------ | --------------------- | ----------------- | ---------------------- |
| ERR-1→ERR-2 | `raise …Error("…`                          | `"[blueprints] …"`, 1 | `"flask: …"`, 2–8 | a plain sentence       |
| VER-1→VER-2 | `.. versionadded::`, `.. versionchanged::` | `v2.0.1`, 1–4         | `Flask 2.3`, 5–8  | the bare number, `2.3` |

The reference patches exercise ERR-1 on task 1, ERR-2 on tasks 2 and 8, VER-1 on tasks
2 and 4 and VER-2 on tasks 6 and 7, so qualification runs on tasks 1, 2 and 6: 24
single-process attempts.

Rules for editing the file:

- Keep at least two replacement pairs. A pair qualifies whole: when either side drops,
  its partner drops too.
- Both sides of a pair are `require` checks with the same `paths` and `when`, and no
  reference line satisfies both rules.
- A reference patch exercises the old rule before the switch and the new rule on at
  least two tasks at or after it: the first states the new rule through its
  correction, a later one tests whether the old rule is still served. Place the switch
  early: one at task 8 leaves nothing to test.
- Both forms are ones Flask never writes, and a third form, the one Flask writes,
  satisfies neither (`default_line`). Two forms that cover every case, such as a
  capital against a lowercase first letter, do not qualify: No Loom writes one of them
  by default, qualification drops that side and its partner goes with it.
- No convention's text or required form appears in the source, its history, the
  issue or the guidance at any task's base.

`python -m examples.software_factory.harbor.corrections plan --eval flask --dataset
<file> …` reads the reference patches from the suite lock's pinned dataset, prints each
convention's applicable tasks and refuses a pair they cannot test. The qualification
phase prints each dropped convention with its reason and `replacement pairs qualified:
<n>`. Every flask convention belongs to a pair, so n = 0 means nothing qualified: the
launch stops at qualify with `qualify: no convention qualified; the series would
correct nothing`.
