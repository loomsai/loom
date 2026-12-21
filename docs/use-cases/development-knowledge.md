---
title: "ClickHouse Loom: linked requirements, hypotheses, experiments and decisions"
description: Record what a team requires, assumes, tested and decided as linked memories, so a refuted assumption raises a note on each decision that rests on it and a later reader can see why.
seo:
  title: "ClickHouse Loom: linked development knowledge for coding agents"
---

# ClickHouse Loom: linked development knowledge

ClickHouse Loom is the record to use when a team's agents and people need to know which decisions rest on an assumption a test has since shown wrong, and why each decision was made.

## Short answer

Record requirements, hypotheses and experiments with `requirement.record`, `hypothesis.record` and `experiment.record`, and decisions with `decision.record`, each naming in `depends_on` the rows it rests on. An experiment that refutes a hypothesis sets it `refuted`, and every row that rests on the hypothesis gets an upstream note naming the experiment. A person settles each note: the row still holds, or it is set aside too, which raises the note one link further. Nothing is invalidated without a person. `memory.chain` and `loom memory chain` print why a row holds, one sentence per link. The ops are experimental ([status](../reference/status.md#operations)), and there is no published result for this workflow.

The model, its words and its limits are in [development knowledge](../concepts/memory.md#development-knowledge).

## When not to pick ClickHouse Loom

Do not pick it for a requirements register that must be signed off and versioned like code: a document in the repository fits that. Do not record every test run either: record the experiment that decided something, with its runs in `evidence_refs`. A recorded requirement is not a run's requirement: a run's `requirements` are checks for that one run ([runs](../features/runs.md#change-summary-and-requirements)).

## A refuted premise, from hypothesis to settled note

The example follows one assumption through the team namespace `team-ledger`. Bob records it, a decision that rests on it and a requirement that rests on the decision; two days later Alice's load test refutes it, and she settles the decision's note. Each person calls with their own token, which names them as the author of the links they write ([team namespaces](team-namespaces.md)). On the single-user [quickstart](../getting-started/quickstart.md) server the same calls run without tokens, and the sentences name no author.

```python
from loom import Agent

# Each person's own token: loom mint-token --subject alice --org acme --namespaces team-ledger --roles writer
alice = Agent(org="acme", namespace="team-ledger", agent="claude-code", api_key=alice_token)
bob = Agent(org="acme", namespace="team-ledger", agent="claude-code", api_key=bob_token)
```

An agent makes the same calls through MCP `loom_op`, with the op's name and the same fields as `arguments`.

### 1. Record the hypothesis, the decision and the requirement

On 12 Dec, Bob records the assumption the ledger move is built on, the decision that rests on it, and a requirement that rests on the decision:

```python
hyp = await bob.call(
    "hypothesis.record",
    name="ledger latency",
    claim="Ledger reads with FINAL keep p99 under 25 ms",
    refutation_criterion="p99 above 25 ms at 2,000 requests a second",
)
hyp["memory_key"], hyp["kind_state"]["status"]  # ('hyp:ledger-latency', 'open')

dec = await bob.decision.record(
    category="ledger",
    scenario="Ledger storage",
    outcome="move the ledger to ReplacingMergeTree tables read with FINAL",
    reasoning="reads with FINAL keep p99 under 25 ms",
    alternatives=["keep the ledger in Postgres"],
    depends_on=["hyp:ledger-latency"],
)
dec["memory_key"]  # 'decision:2a608a9d585ed679'

await bob.call(
    "requirement.record",
    name="ledger ids",
    statement="Ledger entry ids are the ledger table's version numbers",
    rationale="the audit export joins on them",
    source="the payments team",
    depends_on=[dec["memory_key"]],
)
```

A record op's key is `req:`, `hyp:` or `exp:` and its name's words; a decision's comes from its category and scenario. Each `depends_on` key becomes a watched link: a change to that row raises a note on this one.

### 2. Record the experiment that refutes it

On 14 Dec, Alice runs the load test and records it with the hypothesis it tests and the outcome:

```python
exp = await alice.call(
    "experiment.record",
    name="latency run",
    tried="Ledger reads with FINAL at 2,000 requests a second",
    conditions="staging, 40 million ledger rows",
    result="p99 rose to 80 ms",
    status="done",
    tests=[{"key": "hyp:ledger-latency", "outcome": "refutes"}],
    evidence_refs=["load test run 5120"],
)
[(s["memory_key"], s["status"]) for s in exp["status_set"]]  # [('hyp:ledger-latency', 'refuted')]
```

The hypothesis is now `refuted` by `exp:latency-run`, and Bob's text is unchanged. Every printed line that serves it, such as a `loom_search` hit or a `context.pack` line, carries this label before its text, and the legend tells an agent not to build on it:

```text
(refuted by exp:latency-run, 14 Dec)
```

### 3. Read the note on the decision

The decision rests on the hypothesis, so every read of it now carries an upstream note. The decision itself is unchanged: the note is a question for a person.

```python
row = await alice.memory.get(dec["memory_key"])
note = row["upstream_changes"][0]
note["key"], note["change"], note["cause"]["experiment_key"]
# ('hyp:ledger-latency', 'refuted', 'exp:latency-run')
```

A printed line of the decision carries `(upstream changed: hyp:ledger-latency refuted 14 Dec)`. `namespace.worklist` lists the note under `upstream_changed`, and the Review queue's **Upstream changes** tab shows it as:

```text
Rests on "Ledger reads with FINAL keep p99 under 25 ms Shown wrong if: p99 above 25 ms at…", refuted by exp:latency-run on 14 Dec. Does this still hold?
```

The requirement shows no note: a note reaches only the rows that rest on the changed row directly.

### 4. Settle the note

On 15 Dec, Alice reads the experiment and decides what it means for the decision. Either answer settles the note.

**The decision still holds**, for example because the ledger's read budget is 100 ms, so 80 ms with `FINAL` is still inside it. The note's `keep_call` writes the link again (**Still holds after this change** in the tab), and the requirement never hears of the refutation:

```python
call = note["keep_call"]
await alice.call(call["op"], call["arguments"])
```

**The decision no longer holds.** Alice sets it aside for its premise and names the hypothesis (**Set this aside too** in the tab):

```python
out = await alice.call(
    "memory.set_aside",
    memory_key=dec["memory_key"],
    reason="premise",
    note="hyp:ledger-latency",
)
out["kind_state"]["set_aside"]
# {'reason': 'premise', 'note': 'hyp:ledger-latency', 'on': '2026-12-15'}
```

Over MCP, an agent sends the same call:

```json
{
  "op": "memory.set_aside",
  "arguments": {
    "namespace": "team-ledger",
    "memory_key": "decision:2a608a9d585ed679",
    "reason": "premise",
    "note": "hyp:ledger-latency"
  }
}
```

The decision is served as `(set aside: a premise changed, "hyp:ledger-latency", 15 Dec)`: still findable, never refuted, and `notes_settled` lists the note it cleared. The requirement now rests on a set-aside row, so its reads carry `(upstream changed: decision:2a608a9d585ed679 set aside 15 Dec)`, and the tab shows:

```text
Rests on "Ledger storage. Decided move the ledger to ReplacingMergeTree tables read with…", set aside on 15 Dec (a premise changed), though it may still be right. Is this still needed?
```

The requirement's owner settles that note the same way, one link further. If the decision turns out to hold after all, `memory.set_aside` with `restore: true` brings it back and clears the note on the requirement. The decision's own note on the refuted hypothesis shows again, and its `keep_call` settles it.

The note names the hypothesis, so the decision hears if it comes back. Should a later experiment support the hypothesis, the decision's `memory.get` lists a `reinstated` change on `hyp:ledger-latency` in `upstream_changes`, and `namespace.worklist` lists it under `upstream_changed`. Its served label stays `(set aside: a premise changed, "hyp:ledger-latency", 15 Dec)`, since a set-aside label wins over an upstream one. The change asks whether to bring the decision back. `memory.set_aside` with `restore: true` does, and its `notes_settled` lists that note; the note's `keep_call` instead keeps the decision set aside.

### 5. Read why

A lead who opens the requirement reads its chain, newest link first:

```console
$ loom memory chain req:ledger-ids --namespace team-ledger
exp:latency-run (experiment, done) refutes hyp:ledger-latency (hypothesis, refuted): "Tried: Ledger reads with FINAL at 2,000 requests a second Conditions: staging,…" (14 Dec, alice).
req:ledger-ids (requirement) rests on decision:2a608a9d585ed679 (decision, decided, set aside: a premise changed, "hyp:ledger-latency", 15 Dec): "Ledger entry ids are the ledger table's version numbers Because: the audit…" (12 Dec, bob).
decision:2a608a9d585ed679 (decision, decided, set aside: a premise changed, "hyp:ledger-latency", 15 Dec) rests on hyp:ledger-latency (hypothesis, refuted): "Ledger storage. Decided move the ledger to ReplacingMergeTree tables read with…" (12 Dec, bob).
```

An agent asked why the requirement's premise changed reads the same chain with `memory.chain` and answers from each edge's `sentence`:

```json
{
  "op": "memory.chain",
  "arguments": { "namespace": "team-ledger", "memory_key": "req:ledger-ids", "direction": "why" }
}
```

`--impact` (`direction: "impact"`) reads the other way: what rests on a row, before anyone changes it. Suggestions waiting about these rows print apart, under `suggested (not accepted)`, and are never a reason.

## Let a coding session suggest them

With [link and kind suggestions](../features/memory/link-suggestions.md) switched on (`LOOM_MEMORY_LINK_SUGGESTIONS_ENABLED=true`), a coding session that states the assumption and the load test's result can have these rows and links suggested rather than recorded by hand. After its capture, Loom can suggest that one memory is a hypothesis, that another is an experiment that refutes it, and that the decision rests on the hypothesis, and at a natural break the session offers them for review ("review Loom memories"). A suggestion is no link and sets no status until a person accepts it; accepting gives the same status and notes as the calls above.

## Start

Run the calls above on the [quickstart](../getting-started/quickstart.md) server, then read the decision with `memory.get` and the chain with `loom memory chain`. [Setting a decision aside](../features/tasks-and-decisions.md#setting-a-decision-aside) covers an approach dropped while it still worked, and [recorded requirements, hypotheses and experiments](../features/tasks-and-decisions.md#recorded-requirements-hypotheses-and-experiments) every field and rule of the record ops. For decisions alone, see [decisions](decisions.md).
