---
description: After a coding session saves memories, Loom suggests their kinds and how they link to the team's requirements, hypotheses, experiments and decisions, for a person to accept or reject.
seo:
  title: Link and kind suggestions for coding captures
---

# Link and kind suggestions

After a coding session's capture writes memories, Loom asks a model how they relate to
what the namespace already records: that a new memory is a requirement, a hypothesis, an
experiment or a decision, that it rests on, comes from, supports, refutes or tests another
memory, or that a new decision replaces an older one. Each answer is a suggestion. A
suggestion is not an edge, sets no kind or status and raises no note until a person
accepts it. This page covers when suggestions are made, what they can say, how they are
reviewed and decided, how long they last, the model and its cost, and the switches.

## When suggestions are made

Suggestions are off by default: a deployment turns them on with
`LOOM_MEMORY_LINK_SUGGESTIONS_ENABLED=true` ([switches](#switches)). Once on, a capture
from a coding plugin's session (`source:claude-code`, `source:codex` or
`source:cursor`) that wrote or adopted at least one memory writes one suggestion job once
its memories are stored. The job holds the memories' ids, the capture's repository, branch,
lineage and workstream tags, and the read scope of the token that sent the capture, never
any text. The `link_suggestions` worker, on the leader, takes each job within about 15
seconds and makes one model call for it. No job is written for a capture outside a
session, one that declares a derived, external or imported source, one in a namespace with
suggestions [switched off](#switches), or one made while there is no key for the
[model](#model-and-cost) or a replica still runs a build without the suggestion tables.

The capture's extraction is untouched: the job is written after the capture's batch is
stored, and the extraction call, its prompt and what it writes are the same with
suggestions on or off.

The model is shown up to 12 of the capture's memories, 400 characters of each, and up to
30 stored memories, 300 characters of each, named by labels such as `N1` and `S3`, never
by key, each fenced as data. The stored memories are the namespace's requirements,
hypotheses, experiments and decisions nearest each new memory by meaning, those of the
capture's [workstream](../plans-and-handoffs.md#workstreams) nearest all of them, and the memories with a kind
suggestion waiting. The capture's workstream comes first, then its repository, then the
rest, nearest first. Every memory is read with the capture's token's read scope, so the
model sees nothing that token could not read. A memory labelled `high` is left out, and so
is a new memory scoped to its session and a stored memory scoped to another session,
branch or person than the capture's.

A suggestion's reason may draw on any memory of its prompt, and every reader of its two
memories may read it. So a prompt holds only memories every reader of every new memory can
read: a team memory's prompt takes stored memories of any user, while a user's memory gets
candidates only from that user's own memories. A new memory whose readers differ from
those of the capture's first memory is left out of the prompt.

## What a suggestion says

A kind suggestion gives a new memory that has no kind one of the four
[recorded kinds](../tasks-and-decisions.md#recorded-requirements-hypotheses-and-experiments):
a requirement, a hypothesis (open), an experiment (planned or done) or a decision.

A link suggestion joins a new memory and another memory of the prompt, new or stored, by
one of six relations:

| Relation       | Reads as   | From                                              | To                                                        |
| -------------- | ---------- | ------------------------------------------------- | --------------------------------------------------------- |
| `depends_on`   | rests on   | a requirement, hypothesis, experiment or decision | a requirement, hypothesis or decision                     |
| `derived_from` | comes from | a requirement or decision                         | any memory                                                |
| `supports`     | supports   | any memory                                        | a hypothesis                                              |
| `refutes`      | refutes    | any memory                                        | a hypothesis                                              |
| `tests`        | tests      | an experiment                                     | a hypothesis                                              |
| `supersedes`   | replaces   | a new decision a person decided                   | a stored decision under a decision key (`decision:<hex>`) |

A memory's kind is its stored kind, else the kind the same reply suggests for it, else a
kind suggested for it that waits for review. A planned experiment has no outcome yet, so
it may only test a hypothesis: a `supports` or `refutes` link from it is left out.
`refutes` is evidence, never a conflict: once a person accepts it, a done experiment's
`refutes` link sets the hypothesis to `refuted`, and each memory that rests on the
hypothesis gets a `refuted` note
([decisions that rest on assumptions](../tasks-and-decisions.md#decisions-that-rest-on-assumptions)).

`supersedes` is suggested only when the new decision's text says the older one is
replaced or no longer chosen. Its new end is a decided decision: not a proposal, and not
one the assistant alone stated that no person attested. Its other end is a stored decision
under a decision key, as `decision.record` writes one: an accept retires as
`decision.record` with `supersedes` does, which names decision keys only. A decision
under any other key, such as one a capture wrote or a memory adopted as a decision
through an accepted kind suggestion, may replace an older decision but is never
suggested replaced. The older decision is a team
decision or the new decision's writer's own, since an accept retires it as that writer,
and the only live decision at its key that the capture's writer can read, since an
accept retires nothing at a key that holds another.

Each link quotes the new memory's own words, which the reviewer reads, and every
suggestion carries a reason of at most 200 characters and who said the new memory: the
person, the assistant, or both. A new memory takes at most 3 links from one reply, and a
reply at most 20 suggestions. A suggestion is left out when its reason matches the
namespace's blacklist or a value its writer deleted, when the same pair was rejected or
accepted before, and when the edge already exists.

## Review and decisions

The coding plugins offer the suggestions from a person's sessions, ended ones included,
and list them in the same "review Loom memories" flow as
[capture review](../integrations/claude-code.md#suggestions), whether capture review is on
or off. The dashboard lists them for every member on the Review queue's **Suggestions**
tab, by workstream, then by memory, where a writer accepts or rejects them
([the Review queue](../dashboard.md#the-review-queue)). Any client lists them with
`memory.suggestions` and decides them with `memory.suggestion_decide`
([operations](../../reference/operations/memory.md)). `namespace.worklist` and
`loom worklist` count them, and list them without their text, as the `link_suggestion`
kind, settled by `memory.suggestion_decide`
([the worklist](../namespaces-and-sharing.md#link-suggestions-in-the-worklist)).

Any writer in the namespace who can read both memories of a suggestion may decide it. The
session's person is the one offered it, and the list says who said each memory ("said by
you" only in that person's own session; the dashboard, which every member reads, names the
person).

- **Accepting** a link writes the edge as `memory.link` does, with the acceptor as its
  author and the suggestion and capture as its evidence. Accepting a kind sets the memory's
  kind, and an experiment's planned or done status; a hypothesis reads what its evidence
  decides. A link that needs a suggested kind is accepted with that kind in the same call
  or not at all.
- **Accepting a `supersedes` link** retires the older decision as `decision.record` with
  `supersedes` does ([superseding a decision](../tasks-and-decisions.md#superseding-a-decision)):
  it leaves `superseded` with the new decision as its successor, and its record closes. The
  edge is written only once the older decision has left, so no edge says "replaces" over a
  decision still served as current. The acceptor may retire team decisions and the new
  decision's writer's own, whatever their source: a decision the capture extracted
  replaces one `decision.record` wrote, since the acceptor read both and chose. An older
  decision of another person or session, or a pinned or locked one, stays live, and the
  suggestion stays pending. An accept retires only the older decision the suggestion
  shows: while its key holds another live decision, nothing at that key retires and the
  suggestion stays pending. One call retires older decisions behind at most two new
  decisions; the other `supersedes` links answer `write_failed` and are accepted when
  sent again. An accept that failed after the older decision left stays listed, and
  sending it again closes the older decision's record and writes the edge.
- **Rejecting** writes nothing to the memories and stops the same suggestion for that pair
  coming back.
- **Held memories.** With capture review on, a suggestion on a memory held for review is
  decided once the memory is kept; rejecting the memory drops its suggestions.

A suggestion is not listed when the caller cannot read one of its memories, or when one
changed or was deleted since the suggestion was made; the list counts it in `hidden` and
names none.

## Lifetime

A pending suggestion expires 14 days after it was made; a later capture that makes the same
suggestion again keeps it pending from then. A rejection stops the pair coming back until
an erasure removes it. How long each table keeps its rows, and what an erasure and a
redaction remove, is in [retention and erasure](retention-and-erasure.md).

## Model and cost

The pass calls `LOOM_MEMORY_LINK_SUGGESTIONS_MODEL` (`gpt-6.1-sol`) at a fixed reasoning
effort, never a fallback model: the suggestions' precision was measured on that model at
that effort. A deployment without that model's provider key makes no suggestions, and
`memory.suggestions` answers `paused_reason: "off"`.

A typical call is about 3,650 input and 250 output tokens, about $0.01 on the default model.
A reply cut at its output cap is asked once more with twice the cap, and the complete
suggestions of a reply cut twice are kept. The calls are billed to the namespace as
`worker.link_suggestions`, under the identity of the capture's writer.

The pass is the namespace's lowest-priority spender. With a
[daily spend cap](../observability/cost-and-usage.md#daily-spend-caps), it stops for the
day once its own spend reaches `LOOM_MEMORY_LINK_SUGGESTIONS_CAP_SHARE` (0.25) of the cap,
and also once the namespace's whole spend reaches the rest of the cap: the share is both
the pass's part and the part it leaves to every other caller, so it is at most 0.5. A
namespace whose other spend nears its cap gets no suggestions that day, even with the
pass's own share unspent. With no cap, the pass stops once its own
spend reaches `LOOM_MEMORY_LINK_SUGGESTIONS_FALLBACK_CAP_USD` ($0.25), about 25 calls a
day. A spend read that fails makes no call and leaves the job waiting for the next pass.
A capture whose job waits past its day ends unanswered.

Every `memory.suggestions` answer carries `paused_reason`: `off` when suggestions are
switched off, there is no key for the model or the org's model calls are switched off,
`cost_cap` when the pass's cap is reached, and null when suggestions are being made. The
worklist's `link_suggestion` kind carries the same `paused_reason`, and `loom worklist`
prints it as a sentence under the kind.

## Switches

- The namespace's `link_suggestions` switch, set by an administrator:
  `loom namespace set <ns> link_suggestions=false --apply`
  ([namespace settings](../namespaces-and-sharing.md)). Off, its captures write no job.
- `LOOM_MEMORY_LINK_SUGGESTIONS_ENABLED`, for the deployment, off by default. Off, no
  capture writes a job and no pass runs. The setting is live.

## Settings

| Setting                                         | Default       | What it does                                                                          |
| ----------------------------------------------- | ------------- | ------------------------------------------------------------------------------------- |
| `LOOM_MEMORY_LINK_SUGGESTIONS_ENABLED`          | `false`       | Make suggestions for coding captures; off by default; live.                           |
| `LOOM_MEMORY_LINK_SUGGESTIONS_MODEL`            | `gpt-6.1-sol` | The model the pass calls; without its provider key the pass is off.                   |
| `LOOM_MEMORY_LINK_SUGGESTIONS_INTERVAL_SECONDS` | `15`          | Seconds the worker waits after a pass.                                                |
| `LOOM_MEMORY_LINK_SUGGESTIONS_MAX_PASS_SECONDS` | `120`         | Seconds a pass may run; under the 180 seconds a job is claimed for.                   |
| `LOOM_MEMORY_LINK_SUGGESTIONS_CONCURRENCY`      | `4`           | Model calls a pass makes at once; live.                                               |
| `LOOM_MEMORY_LINK_SUGGESTIONS_CAP_SHARE`        | `0.25`        | The pass's share of the daily spend cap, and the share it leaves; at most 0.5; live.  |
| `LOOM_MEMORY_LINK_SUGGESTIONS_FALLBACK_CAP_USD` | `0.25`        | USD a day the pass may spend in a namespace with no cap; 0 leaves it unbounded; live. |

The full list is in the [configuration reference](../../reference/configuration.md).
