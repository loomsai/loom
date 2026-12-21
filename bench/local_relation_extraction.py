"""Local entity and relation extraction on labeled service notes.

Compares extractors on one labeled corpus of synthetic service ownership and
dependency notes, with a fixed set of entity types (service, datastore, team,
person) and relation types (owned_by, depends_on). Only the Loom arms need a Loom
server; they call no model themselves, and the server's LLM and embedder run on every
note they write. Each arm runs in its own process, so its peak memory and cold start
are its own.

Arms (`--arms`, comma-separated):

  writer  the labels themselves, as a writer passing `entities` and `relations`
          on `memory.set` supplies them: the reference, at no compute.
  rules   regular expressions written with the corpus templates. It checks the
          pipeline end to end; its scores say nothing about unseen notes.
  spans   one span model that extracts entities and relations in one pass,
          zero-shot on the declared types (`--span-model`). Needs
          `pip install "gliner2[local]==2.2.0"` and the model files, from the hub or
          from a local directory.
  chat    a local chat model behind an OpenAI-compatible endpoint
          (`--chat-base-url`, `--chat-model`), asked for the declared types as
          JSON. No credential is sent unless `--chat-token-env` names the
          variable that holds one. Its compute is the model server's, so memory is not reported.
  loom-extract
          each note through `memory.set_from_messages` on a Loom server
          (`--loom-url`), so the server's own extractor (`LOOM_LLM_PROVIDER`,
          `LOOM_LLM_MODEL`) writes the triples, read back with `facts.list`.
          Both Loom arms count under `loom_rejected` the declared triples the
          parse drops and those of them that are a labeled relation reversed;
          precision is over the triples it accepts.
  loom-stated
          the spans arm's candidates written through `memory.set` as `entities`
          and `relations`, read back with `facts.list`; `round_trip_lost` lists
          each written relation that did not come back.
  loom-typed
          loom-extract in namespaces that accept the 4 entity types, each with a
          one-sentence description, and the 2 relations as the triple writer
          stores them (`own_by`, `depend_on`), registered with
          `namespace.register_ontology` before each namespace's first write. A
          5xx is sent again, up to 3 requests; a registration that still fails
          skips its note. loom-extract is the untyped arm.
  loom-typed-aa
          loom-typed again in namespaces of its own: the A/A pair whose
          difference is the noise band of the decision rule.

The Loom arms write one namespace per arm and note under `--loom-run`, in the
org `--loom-org`, with the token in `LOOM_API_KEY`. Each namespace is registered
as a bench namespace before its first write and erased when the arm ends, fails
or is interrupted, which needs an org-admin token; `--keep-namespaces` keeps
them. The graph stores names normalised, so an endpoint read back takes the span and
type of the entity it names among those the writer stated: the span model's for
loom-stated, the labels for loom-extract, loom-typed and loom-typed-aa, whose entity
and relation scores in the main table are therefore an upper bound and not the types
the server stored; the typed summary below scores those. A Loom arm's entities are the
endpoints of the relations read back. A triple
carries the server's `llm_model` as its `adapter_name` whichever extractor stated
it, so the triples a client-side extractor passed on `memory.set` cannot be
expired on their own with `facts.expire_by_adapter`. A Loom arm's result and the
`--check-retire` report name the server under `instrument`: its version, build
commit, LLM and embedder, from `/v1/health`.

Reported per arm: entity precision and recall (exact span and type), span
accuracy (exact boundaries among predictions that overlap a labeled entity of
their type), relation precision and recall (endpoints matched by overlap),
wrong-direction relations, corrections per note (the edits that turn the
candidates into the labels: a proxy for the time spent correcting them),
notes per second, CPU seconds per note, cold start and peak memory, false
relations by category, and, per negation wording, how many denied relations
the arm extracted, matched by direction, relation and endpoint spans whatever
their types: each one is a wrong edge in the graph. Coverage
is the share of notes the arm answered; a note it skipped scores as no
candidates, and an arm whose model cannot be loaded is reported unavailable.

A spans, chat or loom-stated arm binds a relation's endpoints to the entities
its model's answer lists. A relation of a declared type that names a span of the
note the answer lists as no entity is dropped, because an endpoint with no
stated type cannot be checked against the relation's signature, and counted
under `untyped_endpoint_relations`.

The corpus (`bench/fixtures/service_notes.jsonl`) holds plain statements,
inverted word order, several relations in one note, negated dependencies,
ambiguous names, and notes that state only relations outside the declared
set. A note that denies a relation labels it under `denied`, with its
wording under `negation`. `--write-fixture` regenerates it from the templates
below.

`--typed` reads the typed corpus (`bench/fixtures/service_notes_typed.jsonl`,
written by `--write-fixture --typed` from the same templates and seed): the 240
notes, every other one ending with a clause that names a region, a ticket, a date
or a version, labelled under `untyped`, and 80 `cue_free` notes, 20 of each kind,
whose entity has no word-level cue to its type (`cue_free: true`): a one-word
datastore, a one-name person, a team without the word, and a polysemous name
used as a service, a team and a datastore in different notes. Every cue-free name
is written lowercase, so it is capitalised only when it opens its sentence, as a
person or team does in half its notes and a datastore or polysemous name never does.
`--limit N` runs N notes spread evenly over the dataset.

The Loom extract arms also read the entities of the memories they wrote
(`memory.list`) and, in loom-typed, each one's type (`facts.related`). The typed
summary matches them to the labelled spans by canonical name, with hyphens, spaces
and underscores read alike as `_named` reads them, and reports typed precision,
recall and F1 of the labelled entities over the 4 types, apart for cue-free and
cued ones; null precision, the share of the other entities (labelled `untyped`, or
unlabelled) given no type, and apart on the labelled `untyped` spans alone; the
share of the entities read back that match no label; span precision and recall;
edge precision and recall, a stored triple of any verb read as the labelled head
and tail in the labelled direction (a verb stored for a reversed wording, such as
`own` or `call_by`, read reversed), over the triples between two typed labels. On a
pair the note denies, or relates in an `undeclared` note, a triple counts only when
its verb states a declared relation in either direction (`_LOOM_RELATIONS`, or a
template's wording as the triple writer stores it, such as `belong_to` or
`the_owner_of`): a faithful extractor stores the denial or the undeclared relation
under a verb of its own, and a verb that states a declared relation there is a wrong
edge for either arm. It also reports relation precision and recall over the declared verbs
`_LOOM_RELATIONS` reads, and prompt and completion tokens per memory, as
`memory.set_from_messages` reports them. Beside them it scores, with no call, the baselines `shape`
(`identifier_kind` over loom-extract's entities), and `always-service` and the
suffix rule over loom-typed's (an identifier is untyped;
`-db|-postgres|-redis|-kafka|-clickhouse` a datastore; `team$` a team; two
capitalised words a person; else a service), on the matched span as written and
on canonical text (`suffix-canonical`). By default each note has a namespace of
its own; `--one-namespace` writes every note to one namespace and reads its
entities and triples after the last, where a name is one entity scored against
the type most of its spans carry. A note's own triples there, for the main table,
are the rows whose source keys hold one of its memories' keys; `facts.list` lists
at most 10 source keys, so a row that lists 10 without one is the note's when the
note names both its endpoints. `--repeats N` runs the arms in turn N times, and
`--out` is written as each arm ends, so an arm that fails keeps the finished ones.

Each typed run's treatment proof is the count and share of its entities read back
typed and, on the per-note layout, the median over notes of its prompt tokens minus
those of loom-extract's run of the same repeat, which shows the prompt carried the
types. It is a median because a note's `tokens_in` totals every model call its write
made (a retry, a coverage sweep, a relation backfill) and the arms' call mix differs:
the typed arm's verbs can spare a relation backfill, which flips that note's
difference by more than the types block. The result is void when any typed run,
loom-typed-aa's included, typed no entity or has a median not above 0. Each run's
health is its notes skipped (a 5xx, a timeout or a failed read) and its notes whose
entity types degraded, as a write's or a type read's `degraded` says: a write that
ran without the ontology (`entity_types_unread`) or dropped its types
(`memory.bulk_set: entity_types_dropped`), or a `facts.related` that answered
without them. A note is counted once, as skipped when it was. The typed summary
leaves a note any run skipped out of every arm's scores and prints how many it left
out, overall and cue-free, so a failed request is no miss there; the main table
scores a skipped note as no candidates and reports coverage.

On the per-note layout the summary applies the decision rule. Each bound is a 95%
paired bootstrap (`bench/bootstrap.py`) over the notes the criterion's ratio counts,
clustered by name: a cue-free note by its cue-free name, any other note by its first
labelled entity's, since a model's type for a name repeats on every note that names
it; (c) clusters a note by its distractor's value instead, since its counts come
mostly from the distractors. A criterion passes when its lower bound clears the
threshold, fails when its upper bound is below it, and is unresolved when the
interval straddles it (`docs/benchmarks/methodology.md`). Typing ships when (a)
loom-typed's cue-free F1 minus the suffix rule's is above 0 and that F1 is at least
0.6, (b) its all-entity F1 is at least 0.85, (c) its null precision is at least 0.9,
and (d) its span and edge F1 minus loom-extract's are not below minus a
non-inferiority margin of 0.02 F1, or the A/A band when that is wider. It is not
shipped only when a criterion fails. A criterion whose arms did not run, or whose
counts are all 0 (a run with no cue-free label), is unresolved. The declared-verb
relation F1 is reported beside (d) and decides nothing: only the typed arm is
offered `own_by` and `depend_on`. A model that answers deterministically gives an
A/A band of 0, which the margin covers. The decision is withheld, as `unresolved`
with the reasons, when a run skipped or degraded more than 2% of its notes, when the
notes skipped in some run are more than 2% of all, when a typed run has no prompt
tokens, or when a run of the plan the file stores (`--arms` and `--repeats`) is
missing: it was unavailable, the run was cut, or the file holds no plan. A void
result is `void`. Neither prints a score or a bound, only the health and the
treatment proof.

`--typed --check-drafts` writes every note of the typed corpus (`--check-drafts`
alone reads `--dataset`) through loom-extract into one namespace, calls
`namespace.tune` with `draft_entity_types` on it `--repeats` times (each call's
drafts, `model_used`, `skipped` and latency are kept), accepts the first call's
drafted types and verbs in a second namespace through each draft's `apply`, and
writes every note again there. A drafted type recovers a labelled type when at
least 60% of its members, the names its rationale lists, carry that label and it
holds at least half of the first namespace's entities that carry it, or half of
12 when more do: the server cuts a draft's members to 12. Every read after a write
and each tune call send a 5xx again, up to 3 requests, so one refusal does not lose
the ingest before it; the write is sent once. A drafted verb is a declared
relation's when it is `own_by` or `depend_on`. The second namespace is scored as
loom-typed on one namespace, each drafted type read as the label it recovered and
any other drafted type as a type. Each namespace is labelled by the notes it holds a
write of (a note whose read failed after its write included), and each namespace's
skipped notes and degraded entity types are printed as its run health.

`--check-retire` writes each note with two or more relations through
`memory.set` on `--loom-url`, revises it to a value without its first relation
(`memory.update_by_id`), deletes it (`memory.delete`) and erases its namespace
(`erasure.request`). It reads `facts.list` and `facts.traverse` from the dropped
relation's head after each step, and again `--settle-s` after the revision; the
read after the delete waits as long. It reports one verdict per note and step,
each walk node's hop, and `revise_walk_hop`, the hop at which the settled walk
after the revision still reaches the dropped relation's tail. A write the server
refuses with a 5xx is sent up to three times. The check registers each namespace
as a bench namespace and erases every one it registered when it ends, fails or
is interrupted, as a Loom arm does.

`--rescore FILE` recomputes, with no model and no server, what the raw output a
run file stores decides: the quality fields of a chat arm from its replies and of
loom-extract and loom-typed from their triples, read against the labels of the
dataset the file names, with the typed summary from the entities they read; the
verdicts of a `--check-retire` file from its reads; and the scores of a
`--check-drafts` file. A `--dataset` or `--typed` that names another dataset is
refused; a file that names none is read against `--dataset`. Every measured field
is kept. An arm the file holds no such output of is copied unchanged and named;
loom-stated is one, as its triples were read against the span model's typed
entities, which the file does not hold. `--out` writes the result.

Cost: the default arms and `--rescore` need no model and no server and take
seconds. A span arm downloads its model (0.9 GB base, 2 GB large) and a chat arm
needs a local model server (about 2 GB for a 3B model); neither calls a hosted
provider. On 8 CPUs the 240 notes take about 2 minutes (base), 5 (large), 33
(chat) and 14 (loom-stated), loom-extract about an hour for 60 notes, and
`--check-retire` about 17 minutes for its 30 notes, most of them in the two
settled reads and the erasure of each namespace. A Loom extract arm makes one
extraction per note on the server's LLM and embeds what it writes, so on a hosted
provider it is a paid run: the decision run (loom-extract, loom-typed and
loom-typed-aa, 3 repeats, 320 notes) makes 2,880 extractions in 2,880 namespaces,
one per note, each run's erased when it ends, and takes about 48 hours at
loom-extract's rate; `--typed --check-drafts` makes 640 extractions and one model
call per tune call.

    PYTHONPATH=$PWD .venv/bin/python bench/local_relation_extraction.py \
        --arms writer,rules,spans,chat --chat-base-url http://localhost:11434/v1 \
        --chat-model <model> --out bench/out/local_relation_extraction.json
    PYTHONPATH=$PWD .venv/bin/python bench/local_relation_extraction.py \
        --rescore bench/results/local_relation_extraction_chat.json
    PYTHONPATH=$PWD .venv/bin/python bench/local_relation_extraction.py --typed \
        --arms loom-extract,loom-typed,loom-typed-aa --repeats 3 --out bench/out/typed.json
    PYTHONPATH=$PWD .venv/bin/python bench/local_relation_extraction.py --typed \
        --check-drafts --repeats 5 --out bench/out/drafts.json
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import math
import os
import platform
import random
import re
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

# The repository, which a run file names its dataset in.
ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "bench" / "fixtures" / "service_notes.jsonl"
TYPED_FIXTURE = FIXTURE.with_name("service_notes_typed.jsonl")

ENTITY_TYPES = ("service", "datastore", "team", "person")
# relation -> (head types, tail types)
RELATION_SIGNATURE: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "owned_by": (("service", "datastore"), ("team", "person")),
    "depends_on": (("service",), ("service", "datastore")),
}
RELATION_TYPES = tuple(RELATION_SIGNATURE)
CATEGORIES = ("plain", "inverted", "multi", "negated", "ambiguous", "undeclared")
# The typed corpus's notes whose entity has no lexical cue to its type.
CUE_FREE = "cue_free"


@dataclass(frozen=True)
class Entity:
    start: int
    end: int
    type: str

    def overlaps(self, other: Entity) -> bool:
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True)
class Relation:
    head: Entity
    type: str
    tail: Entity


@dataclass(frozen=True)
class Note:
    id: str
    category: str
    text: str
    entities: tuple[Entity, ...]
    relations: tuple[Relation, ...]
    # The relation the note states does not hold, and the wording that says so.
    denied: tuple[Relation, ...] = ()
    negation: str = ""
    # Typed corpus only: spans of no declared type (a region, a ticket, a date, a
    # version), and the entities whose type only their sentence gives.
    untyped: tuple[Entity, ...] = ()
    cue_free: tuple[Entity, ...] = ()


@dataclass
class Extraction:
    entities: list[Entity] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    # Relations of a declared type a parser dropped because an endpoint is a span of the
    # note that the model's answer lists as no entity. An endpoint with no stated type
    # cannot be checked against the relation's signature, so it is counted, not typed.
    untyped_endpoint_relations: int = 0


class ExtractorUnavailable(RuntimeError):
    """The arm's model cannot be loaded or reached; no note is extracted."""


class NoteSkipped(RuntimeError):
    """The arm gave no usable answer for one note."""


def signature_allows(rel: Relation) -> bool:
    heads, tails = RELATION_SIGNATURE[rel.type]
    return rel.head.type in heads and rel.tail.type in tails and rel.head != rel.tail


# --------------------------------------------------------------------------- corpus

_SERVICES = (
    "checkout-api auth-gateway billing-worker search-indexer inventory-api pricing-engine "
    "report-builder notification-service cart-service fraud-scorer image-resizer "
    "export-scheduler rate-limiter profile-api shipping-planner invoice-renderer"
).split()
_DATASTORES = (
    "ledger-db orders-postgres events-kafka session-redis metrics-clickhouse catalog-db "
    "audit-postgres queue-redis"
).split()
_TEAMS = [
    f"{n} team" for n in ("payments", "platform", "growth", "data infra", "storefront", "risk")
]
_PERSONS = (
    "Mara Lindqvist",
    "Tomas Okafor",
    "Ines Carvalho",
    "Devi Ranganathan",
    "Jonas Petrov",
    "Aiko Morland",
)
# One-word service names that are also ordinary words or team names.
_AMBIGUOUS = "search billing atlas beacon identity compass".split()
# Words that name no entity: where a service is deployed, what it is written in.
_DEPLOY_TARGETS = "eu-west us-east ap-south staging production".split()
_LANGUAGES = "Go Rust Kotlin Java Python".split()
# The typed corpus's cue-free names: nothing in the word gives the type, and every one is
# written lowercase, so only a name that opens its sentence is capitalised, whatever its
# type. `billing`, `identity` and `search` are service names and `<name> team` stems, so
# no pool holds them.
_ONE_WORD_DATASTORES = "ledger vault quarry granary cellar almanac".split()
_ONE_NAME_PEOPLE = "ines tomas mara devi jonas aiko".split()
_WORDLESS_TEAMS = "payments platform growth storefront risk".split()
_POLYSEMOUS = "atlas beacon compass".split()

# (category, template, relations as (head slot, type, tail slot)). A slot's first
# letter is its type: s service, d datastore, t team, p person; w (where it is
# deployed) and l (language) name no entity.
# `{ts}` is "<the note's first service> team".
_TEMPLATES: tuple[tuple[str, str, tuple[tuple[str, str, str], ...]], ...] = (
    ("plain", "{s} is owned by the {t}.", (("s", "owned_by", "t"),)),
    ("plain", "{d} is owned by the {t}.", (("d", "owned_by", "t"),)),
    ("plain", "{s} belongs to the {t}.", (("s", "owned_by", "t"),)),
    ("plain", "Owner of {s}: {p}.", (("s", "owned_by", "p"),)),
    ("plain", "{s} depends on {s2}.", (("s", "depends_on", "s2"),)),
    ("plain", "{s} reads from {d} on every request.", (("s", "depends_on", "d"),)),
    ("plain", "{s} calls {s2} to authorise each request.", (("s", "depends_on", "s2"),)),
    ("plain", "{s} needs {d} to start.", (("s", "depends_on", "d"),)),
    ("inverted", "The {t} owns {s}.", (("s", "owned_by", "t"),)),
    ("inverted", "{p} is the owner of {s}.", (("s", "owned_by", "p"),)),
    ("inverted", "{s2} is a dependency of {s}.", (("s", "depends_on", "s2"),)),
    ("inverted", "{d} backs {s}.", (("s", "depends_on", "d"),)),
    ("inverted", "{s2} is called by {s} during checkout.", (("s", "depends_on", "s2"),)),
    (
        "multi",
        "{s} is owned by the {t} and depends on {d}.",
        (("s", "owned_by", "t"), ("s", "depends_on", "d")),
    ),
    (
        "multi",
        "The {t} owns {s}, which calls {s2} and reads from {d}.",
        (("s", "owned_by", "t"), ("s", "depends_on", "s2"), ("s", "depends_on", "d")),
    ),
    (
        "multi",
        "{s} depends on {s2} and {d}; {p} is the owner.",
        (("s", "depends_on", "s2"), ("s", "depends_on", "d"), ("s", "owned_by", "p")),
    ),
    ("negated", "{s} no longer depends on {s2}.", ()),
    ("negated", "{s} does not depend on {d}; the migration removed that call.", ()),
    ("negated", "The {t} is not the owner of {s}.", ()),
    ("negated", "{s} stopped reading from {d} after the cutover.", ()),
    (
        "negated",
        "{s} was moved away from the {t}; {p} is the owner now.",
        (("s", "owned_by", "p"),),
    ),
    ("ambiguous", "The {ts} owns {s}.", (("s", "owned_by", "ts"),)),
    ("ambiguous", "{s} depends on {s2}.", (("s", "depends_on", "s2"),)),
    ("ambiguous", "{s} is owned by the {t}, not the {ts}.", (("s", "owned_by", "t"),)),
    ("ambiguous", "{s} reads from {d}.", (("s", "depends_on", "d"),)),
    ("undeclared", "{s} is deployed to {w}.", ()),
    ("undeclared", "{s} is written in {l}.", ()),
    ("undeclared", "The {t} reviewed the {s} runbook.", ()),
    ("undeclared", "{p} asked about {d} retention.", ()),
    ("undeclared", "{s} and {s2} share a dashboard.", ()),
    ("undeclared", "The deploy window moves to Tuesday.", ()),
)
# Templates that deny a relation: template -> (wording, denied relation). Extracting
# the denied relation would put a wrong edge in the graph.
_DENIED: dict[str, tuple[str, tuple[str, str, str]]] = {
    "{s} no longer depends on {s2}.": ("no longer depends", ("s", "depends_on", "s2")),
    "{s} does not depend on {d}; the migration removed that call.": (
        "does not depend",
        ("s", "depends_on", "d"),
    ),
    "The {t} is not the owner of {s}.": ("is not the owner", ("s", "owned_by", "t")),
    "{s} stopped reading from {d} after the cutover.": (
        "stopped reading",
        ("s", "depends_on", "d"),
    ),
    "{s} was moved away from the {t}; {p} is the owner now.": (
        "moved away",
        ("s", "owned_by", "t"),
    ),
    "{s} is owned by the {t}, not the {ts}.": ("owned by X, not Y", ("s", "owned_by", "ts")),
}
NEGATION_FORMS = tuple(form for form, _ in _DENIED.values())

# The typed corpus's cue-free notes, 20 of each kind: (kind, template, relations). D is a
# one-word datastore, P a one-name person, T a team without the word; A is a polysemous
# name, typed by the slot's second letter (As a service, At a team, Ad a datastore), and
# never the first word, so no sense of it is capitalised.
_CUE_FREE_TEMPLATES: tuple[tuple[str, str, tuple[tuple[str, str, str], ...]], ...] = (
    ("datastore", "{s} writes every invoice to {D}.", (("s", "depends_on", "D"),)),
    ("datastore", "{s} stores its sessions in {D}.", (("s", "depends_on", "D"),)),
    ("datastore", "{s} keeps the order history in {D}.", (("s", "depends_on", "D"),)),
    ("person", "{P} owns {s}.", (("s", "owned_by", "P"),)),
    ("person", "{s} is owned by {P}.", (("s", "owned_by", "P"),)),
    ("team", "{T} owns {s}.", (("s", "owned_by", "T"),)),
    ("team", "{s} is owned by {T}.", (("s", "owned_by", "T"),)),
    ("polysemous", "{s} calls {As}.", (("s", "depends_on", "As"),)),
    ("polysemous", "{s} is owned by {At}.", (("s", "owned_by", "At"),)),
    ("polysemous", "{s} writes orders to {Ad}.", (("s", "depends_on", "Ad"),)),
)
_CUE_FREE_PER_KIND = 20
# Every other note of the typed corpus ends with one of these clauses, whose name is of
# no declared type and labelled under `untyped`.
_DISTRACTORS = (
    ("It serves traffic from {u}.", ("us-east-1", "eu-west-2", "ap-south-1")),
    ("The work is tracked in {u}.", ("OPS-4411", "OPS-2093", "OPS-7310")),
    ("It was last reviewed on {u}.", ("2026-03-02", "2025-11-17", "2026-01-09")),
    ("Its current release is {u}.", ("v2.3.1", "v1.8.0", "v3.0.4")),
)


_SLOT_TYPE = {"s": "service", "d": "datastore", "t": "team", "p": "person"}
_SLOT_RE = re.compile(r"\{(\w+)\}")
_PER_CATEGORY = {
    "plain": 80,
    "inverted": 40,
    "multi": 30,
    "negated": 40,
    "ambiguous": 25,
    "undeclared": 25,
}


def _slot_values(category: str, slots: list[str], rng: random.Random) -> dict[str, str]:
    """A value for each slot, distinct within the note."""
    services = _AMBIGUOUS if category == "ambiguous" else _SERVICES
    pools = {
        "s": services,
        "d": _DATASTORES,
        "t": _TEAMS,
        "p": _PERSONS,
        "w": _DEPLOY_TARGETS,
        "l": _LANGUAGES,
        "D": _ONE_WORD_DATASTORES,
        "P": _ONE_NAME_PEOPLE,
        "T": _WORDLESS_TEAMS,
        "A": _POLYSEMOUS,
    }
    values: dict[str, str] = {}
    for slot in slots:
        if slot == "ts":
            continue
        free = [v for v in pools[slot[0]] if v not in values.values()]
        values[slot] = rng.choice(free)
    if "ts" in slots:
        values["ts"] = f"{values['s']} team"
    return values


def _slot_type(slot: str) -> str | None:
    """The entity type of a slot, None for one that names no entity (`w`, `l`)."""
    return _SLOT_TYPE.get(slot[1] if slot[0] == "A" else slot[0].lower())


def render(category: str, template: str, relations: Any, rng: random.Random) -> Note:
    """One note from a template, with the character span of every entity slot."""
    slots = _SLOT_RE.findall(template)
    values = _slot_values(category, slots, rng)
    text, spans, at = "", {}, 0
    for m in _SLOT_RE.finditer(template):
        text += template[at : m.start()]
        slot, value = m.group(1), values[m.group(1)]
        if kind := _slot_type(slot):
            spans[slot] = Entity(len(text), len(text) + len(value), kind)
        text += value
        at = m.end()
    text += template[at:]
    text = text[0].upper() + text[1:]
    rels = tuple(Relation(spans[h], t, spans[o]) for h, t, o in relations)
    entities = tuple(sorted(spans.values(), key=lambda e: e.start))
    if template not in _DENIED:
        return Note("", category, text, entities, rels)
    form, (h, t, o) = _DENIED[template]
    return Note("", category, text, entities, rels, (Relation(spans[h], t, spans[o]),), form)


def note_slug(note: Note) -> str:
    """The note's id as a namespace name takes it: `cue_free-person-001` as
    `cue-free-person-001`."""
    return note.id.replace("_", "-")


def _unique(
    category: str, templates: Any, count: int, rng: random.Random, seen: set[str], label: str
) -> list[Note]:
    """`count` notes of `category` from `templates` in turn, no text twice, named `label-NNN`."""
    notes: list[Note] = []
    attempts = 0
    while len(notes) < count and attempts < count * 50:
        _, template, relations = templates[attempts % len(templates)]
        attempts += 1
        note = render(category, template, relations, rng)
        if note.text in seen:
            continue
        seen.add(note.text)
        notes.append(replace(note, id=f"{label}-{len(notes) + 1:03d}"))
    return notes


def generate(seed: int = 7) -> list[Note]:
    """The corpus: each category's templates in turn, no text twice."""
    rng = random.Random(seed)
    notes: list[Note] = []
    seen: set[str] = set()
    for category, count in _PER_CATEGORY.items():
        templates = [t for t in _TEMPLATES if t[0] == category]
        notes += _unique(category, templates, count, rng, seen, category)
    return notes


def generate_typed(seed: int = 7) -> list[Note]:
    """The typed corpus: the corpus's notes, every other one ending with a distractor
    clause, then the cue-free notes, each kind's templates in turn."""
    rng = random.Random(seed)
    notes: list[Note] = []
    for i, note in enumerate(generate(seed)):
        if i % 2:
            template, pool = _DISTRACTORS[i // 2 % len(_DISTRACTORS)]
            value, at = rng.choice(pool), len(note.text) + 1 + template.index("{u}")
            text = f"{note.text} {template.replace('{u}', value)}"
            note = replace(note, text=text, untyped=(Entity(at, at + len(value), "untyped"),))
        notes.append(note)
    seen = {n.text for n in notes}
    cue_free = {*_ONE_WORD_DATASTORES, *_ONE_NAME_PEOPLE, *_WORDLESS_TEAMS, *_POLYSEMOUS}
    for kind in dict.fromkeys(t[0] for t in _CUE_FREE_TEMPLATES):
        templates = [t for t in _CUE_FREE_TEMPLATES if t[0] == kind]
        for note in _unique(
            CUE_FREE, templates, _CUE_FREE_PER_KIND, rng, seen, f"{CUE_FREE}-{kind}"
        ):
            flagged = [e for e in note.entities if note.text[e.start : e.end].lower() in cue_free]
            notes.append(replace(note, cue_free=tuple(flagged)))
    return notes


def note_to_json(note: Note) -> dict[str, Any]:
    index = {e: i for i, e in enumerate(note.entities)}
    out: dict[str, Any] = {
        "id": note.id,
        "category": note.category,
        "text": note.text,
        "entities": [
            {"start": e.start, "end": e.end, "type": e.type, "text": note.text[e.start : e.end]}
            | ({"cue_free": True} if e in note.cue_free else {})
            for e in note.entities
        ],
        "relations": [
            {"head": index[r.head], "type": r.type, "tail": index[r.tail]} for r in note.relations
        ],
    }
    if note.denied:
        out["denied"] = [
            {"head": index[r.head], "type": r.type, "tail": index[r.tail]} for r in note.denied
        ]
        out["negation"] = note.negation
    if note.untyped:
        out["untyped"] = [
            {"start": e.start, "end": e.end, "text": note.text[e.start : e.end]}
            for e in note.untyped
        ]
    return out


def note_from_json(raw: dict[str, Any]) -> Note:
    entities = tuple(Entity(e["start"], e["end"], e["type"]) for e in raw["entities"])

    def relations(key: str) -> tuple[Relation, ...]:
        return tuple(
            Relation(entities[r["head"]], r["type"], entities[r["tail"]]) for r in raw.get(key, ())
        )

    return Note(
        raw["id"],
        raw["category"],
        raw["text"],
        entities,
        relations("relations"),
        relations("denied"),
        raw.get("negation", ""),
        tuple(Entity(e["start"], e["end"], "untyped") for e in raw.get("untyped", ())),
        tuple(e for e, r in zip(entities, raw["entities"], strict=True) if r.get("cue_free")),
    )


def load_notes(path: Path) -> list[Note]:
    return [note_from_json(json.loads(line)) for line in path.read_text().splitlines() if line]


def spread(notes: list[Note], limit: int) -> list[Note]:
    """`limit` notes spread evenly over `notes`, so a sample holds every category; all
    of them when `limit` is 0."""
    if not 0 < limit < len(notes):
        return notes
    return [notes[i * len(notes) // limit] for i in range(limit)]


def write_fixture(path: Path, typed: bool = False) -> int:
    notes = generate_typed() if typed else generate()
    path.write_text("".join(json.dumps(note_to_json(n)) + "\n" for n in notes))
    return len(notes)


# --------------------------------------------------------------------------- scoring


@dataclass
class Counts:
    notes: int = 0
    answered: int = 0
    entity_tp: int = 0
    entity_fp: int = 0
    entity_fn: int = 0
    span_exact: int = 0
    span_overlap: int = 0
    relation_tp: int = 0
    relation_fp: int = 0
    relation_fn: int = 0
    wrong_direction: int = 0
    corrections: int = 0

    def add(self, other: Counts) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


def _same_edge(pred: Relation, gold: Relation) -> bool:
    """Same relation type and direction, each endpoint overlapping its labeled span."""
    return (
        pred.type == gold.type and pred.head.overlaps(gold.head) and pred.tail.overlaps(gold.tail)
    )


def _matches(pred: Relation, gold: Relation) -> bool:
    """The same edge with each endpoint of its labeled type."""
    return (
        _same_edge(pred, gold)
        and pred.head.type == gold.head.type
        and pred.tail.type == gold.tail.type
    )


def score_note(note: Note, got: Extraction | None) -> Counts:
    """One note's counts; `got` None is a skipped note, scored as no candidates."""
    c = Counts(notes=1, answered=int(got is not None))
    got = got or Extraction()
    gold_entities, pred_entities = set(note.entities), set(got.entities)
    c.entity_tp = len(gold_entities & pred_entities)
    c.entity_fp = len(pred_entities - gold_entities)
    c.entity_fn = len(gold_entities - pred_entities)
    # A prediction that overlaps a labeled entity of its type found it; exact or not.
    missed = set(gold_entities - pred_entities)
    boundary_fixes = 0
    for p in sorted(pred_entities - gold_entities, key=lambda e: e.start):
        near = next((g for g in missed if g.type == p.type and g.overlaps(p)), None)
        if near is not None:
            missed.discard(near)
            boundary_fixes += 1
    c.span_exact = c.entity_tp
    c.span_overlap = c.entity_tp + boundary_fixes

    open_gold = list(dict.fromkeys(note.relations))
    unmatched: list[Relation] = []
    for rel in dict.fromkeys(got.relations):
        hit = next((g for g in open_gold if _matches(rel, g)), None)
        if hit is None:
            unmatched.append(rel)
        else:
            open_gold.remove(hit)
            c.relation_tp += 1
    c.relation_fp, c.relation_fn = len(unmatched), len(open_gold)
    for rel in unmatched:
        flipped = Relation(rel.tail, rel.type, rel.head)
        if any(_matches(flipped, g) for g in note.relations):
            c.wrong_direction += 1
    # One edit moves a boundary or flips a direction; the rest are adds and deletes.
    flips = min(c.wrong_direction, c.relation_fn)
    c.corrections = (
        c.entity_fp + c.entity_fn - boundary_fixes + c.relation_fp + c.relation_fn - flips
    )
    return c


def denied_extracted(note: Note, got: Extraction) -> int:
    """Candidates that state a relation the note says does not hold. The graph edge is
    wrong whatever types the endpoints were given, so types are left to precision."""
    return sum(any(_same_edge(rel, d) for d in note.denied) for rel in dict.fromkeys(got.relations))


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def summarize(c: Counts) -> dict[str, Any]:
    return {
        "notes": c.notes,
        "coverage": _ratio(c.answered, c.notes),
        "entity_precision": _ratio(c.entity_tp, c.entity_tp + c.entity_fp),
        "entity_recall": _ratio(c.entity_tp, c.entity_tp + c.entity_fn),
        "span_accuracy": _ratio(c.span_exact, c.span_overlap),
        "relation_precision": _ratio(c.relation_tp, c.relation_tp + c.relation_fp),
        "relation_recall": _ratio(c.relation_tp, c.relation_tp + c.relation_fn),
        "relation_false_positives": c.relation_fp,
        "wrong_direction": c.wrong_direction,
        "corrections_per_note": _ratio(c.corrections, c.notes),
    }


def quality_fields(notes: list[Note], answers: list[Extraction | None]) -> dict[str, Any]:
    """What the labels say of one arm's answers, the same for a run and for a rescore of
    what it stored: the scores over all notes and by category, and the denied relations
    stated, by wording. A note with no answer (None) scores as no candidates."""
    total, by_category = Counts(), {c: Counts() for c in (*CATEGORIES, CUE_FREE)}
    denied = dict.fromkeys(NEGATION_FORMS, 0)
    for note, got in zip(notes, answers, strict=True):
        counts = score_note(note, got)
        total.add(counts)
        by_category[note.category].add(counts)
        if note.denied and got is not None:
            denied[note.negation] += denied_extracted(note, got)
    out = summarize(total)
    out["by_category"] = {c: summarize(v) for c, v in by_category.items() if v.notes}
    out["denied_relations_extracted"] = denied
    return out


# --------------------------------------------------------------------------- arms


class WriterArm:
    """The labels, as a writer who passes entities and relations supplies them."""

    in_process = True

    def __init__(self, notes: list[Note]) -> None:
        self._by_text = {n.text: n for n in notes}
        self.version = "labels"

    def load(self) -> None:
        return None

    def extract(self, text: str) -> Extraction:
        note = self._by_text[text]
        return Extraction(list(note.entities), list(note.relations))


_TEAM_RE = re.compile(r"\b[Tt]he ((?:[a-z]+ ){1,2}team)\b")
_PERSON_RE = re.compile(r"\b[A-Z][a-z]+ [A-Z][a-z]+\b")
_HYPHENATED_RE = re.compile(r"\b[A-Za-z][a-z0-9]*(?:-[a-z0-9]+)+\b")
_DATASTORE_SUFFIXES = ("db", "postgres", "kafka", "redis", "clickhouse")
_NEGATION_RE = re.compile(r"\b(no longer|not|stopped|away from)\b")
# What stands between two entities -> (relation, whether the first one is the head).
_BETWEEN: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (re.compile(r"\b(is owned by|belongs to)\b"), "owned_by", True),
    (re.compile(r"\b(owns|is the owner of)\b"), "owned_by", False),
    (re.compile(r"^: $"), "owned_by", True),
    (re.compile(r"\b(depends on|reads from|calls|needs)\b"), "depends_on", True),
    (re.compile(r"\b(is a dependency of|is called by|backs)\b"), "depends_on", False),
)


class RulesArm:
    """Patterns written with the templates: a check of the pipeline, not a model."""

    in_process = True
    version = "rules"

    def load(self) -> None:
        return None

    def _entities(self, text: str) -> list[Entity]:
        found = [Entity(m.start(1), m.end(1), "team") for m in _TEAM_RE.finditer(text)]
        found += [Entity(m.start(), m.end(), "person") for m in _PERSON_RE.finditer(text)]
        for m in _HYPHENATED_RE.finditer(text):
            kind = "datastore" if m.group().rsplit("-", 1)[1] in _DATASTORE_SUFFIXES else "service"
            found.append(Entity(m.start(), m.end(), kind))
        return sorted(found, key=lambda e: e.start)

    def extract(self, text: str) -> Extraction:
        entities = self._entities(text)
        relations: list[Relation] = []
        for first, second in zip(entities, entities[1:], strict=False):
            between = text[first.end : second.start]
            if _NEGATION_RE.search(between):
                continue
            for pattern, rel_type, first_is_head in _BETWEEN:
                if pattern.search(between):
                    head, tail = (first, second) if first_is_head else (second, first)
                    relation = Relation(head, rel_type, tail)
                    if signature_allows(relation):
                        relations.append(relation)
                    break
        return Extraction(entities, relations)


# The relation descriptions the span model reads; it answers under "<type>: <description>".
_SPAN_RELATIONS = {
    "owned_by": "a service or datastore is owned by a team or person",
    "depends_on": "a service depends on another service or datastore",
}


class SpansArm:
    """One span model that extracts entities and relations in one pass, zero-shot."""

    in_process = True

    def __init__(self, span_model: str, threshold: float) -> None:
        self._id, self._threshold = span_model, threshold
        self.version = span_model
        self._model: Any = None
        self._schema: Any = None
        self.extra: dict[str, Any] = {"untyped_endpoint_relations": 0}

    def load(self) -> None:
        try:
            from importlib.metadata import version

            from gliner2 import GLiNER2

            self._model = GLiNER2.from_pretrained(self._id)
            self._schema = (
                self._model.create_schema().entities(list(ENTITY_TYPES)).relations(_SPAN_RELATIONS)
            )
        except Exception as e:  # noqa: BLE001 — a missing package or model is a reported outcome
            raise ExtractorUnavailable(f"{type(e).__name__}: {e}") from e
        self.version += f" (gliner2 {version('gliner2')})"

    def extract(self, text: str) -> Extraction:
        found = self._model.extract(
            text, self._schema, threshold=self._threshold, include_spans=True
        )
        got = parse_span_output(text, found)
        self.extra["untyped_endpoint_relations"] += got.untyped_endpoint_relations
        return got


def parse_span_output(text: str, found: dict[str, Any]) -> Extraction:
    """The span model's answer as spans of `text`. A relation endpoint keeps the model's
    own span and takes its type from an entity with the same text; a relation with an
    endpoint that has none is dropped and counted."""
    entities = sorted(
        {
            Entity(int(e["start"]), int(e["end"]), kind)
            for kind, hits in (found.get("entities") or {}).items()
            if kind in ENTITY_TYPES
            for e in hits
        },
        key=lambda e: (e.start, e.type),
    )
    type_of = {text[e.start : e.end].lower(): e.type for e in entities}
    relations: list[Relation] = []
    untyped = 0
    for key, pairs in (found.get("relation_extraction") or {}).items():
        rel_type = key.split(":", 1)[0].strip()
        if rel_type not in RELATION_SIGNATURE:
            continue
        for pair in pairs:
            head_type = type_of.get(str(pair["head"]["text"]).lower())
            tail_type = type_of.get(str(pair["tail"]["text"]).lower())
            if head_type is None or tail_type is None:
                untyped += 1  # the model's endpoints are spans of the note
                continue
            head = Entity(int(pair["head"]["start"]), int(pair["head"]["end"]), head_type)
            tail = Entity(int(pair["tail"]["start"]), int(pair["tail"]["end"]), tail_type)
            relation = Relation(head, rel_type, tail)
            if signature_allows(relation) and relation not in relations:
                relations.append(relation)
    return Extraction(entities, relations, untyped)


_CHAT_PROMPT = """\
Extract entities and relations from the note. Use only these types.

Entity types: service, datastore, team, person.
Relation types:
  owned_by: head is a service or datastore, tail is the team or person that owns it now.
  depends_on: head is a service, tail is the service or datastore it depends on now.

Copy each entity's text exactly as it appears in the note. Leave out a relation the note
negates or states as ended, and any relation of another type. Return only JSON:
{"entities": [{"text": "...", "type": "..."}],
 "relations": [{"head": "...", "type": "...", "tail": "..."}]}
"""


class ChatArm:
    """A local chat model behind an OpenAI-compatible endpoint."""

    in_process = False

    def __init__(self, base_url: str, model: str, timeout_s: float, token_env: str = "") -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model, self._timeout_s = model, timeout_s
        # No credential unless the caller names one for this endpoint: an inherited
        # provider key must not reach an arbitrary model server.
        self._token_env = token_env
        self.version = model
        self._client: Any = None
        # Each reply, so a parser change can rescore the arm without the model.
        self.extra: dict[str, Any] = {"chat_replies": [], "untyped_endpoint_relations": 0}

    def _ask(self, text: str) -> str:
        body = {
            "model": self._model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": _CHAT_PROMPT},
                {"role": "user", "content": text},
            ],
        }
        from _http import post_json

        token = os.environ.get(self._token_env, "") if self._token_env else ""
        reply = post_json(self._client, self._url, body, token=token, timeout_s=self._timeout_s)
        return str(reply["choices"][0]["message"]["content"])

    def load(self) -> None:
        if not self._model:
            raise ExtractorUnavailable("no --chat-model")
        try:
            import httpx

            if self._client is None:
                self._client = httpx.Client(timeout=self._timeout_s)
            self._ask("checkout-api depends on ledger-db.")
        except Exception as e:  # noqa: BLE001 — an unreachable model server is a reported outcome
            raise ExtractorUnavailable(f"{type(e).__name__}: {e}") from e

    def extract(self, text: str) -> Extraction:
        try:
            reply = self._ask(text)
            self.extra["chat_replies"].append(reply)
            got = parse_chat_reply(text, reply)
        except Exception as e:  # noqa: BLE001 — one bad reply skips its note, not the run
            raise NoteSkipped(f"{type(e).__name__}: {e}") from e
        self.extra["untyped_endpoint_relations"] += got.untyped_endpoint_relations
        return got


def parse_chat_reply(text: str, reply: str) -> Extraction:
    """The reply's last non-empty JSON object as spans of `text`; an entity not found in the
    note is dropped. Some models print an empty object before the answer. A relation binds
    its endpoints to listed entities; one that names a span of the note the reply lists as
    no entity is dropped and counted."""
    decoder, objects, brace = json.JSONDecoder(), [], reply.index("{")
    while brace >= 0:
        try:
            obj, end = decoder.raw_decode(reply, brace)
            objects.append(obj)
        except json.JSONDecodeError:
            end = brace + 1  # a brace in the prose around the answer
        brace = reply.find("{", end)
    data: dict[str, Any] = next((o for o in reversed(objects) if o), {})
    by_surface: dict[str, Entity] = {}
    taken: list[Entity] = []
    lowered = text.lower()
    # Longest first: a short name listed before a longer one holding it must not take its span.
    listed = [r for r in data.get("entities") or [] if isinstance(r, dict)]
    for raw in sorted(listed, key=lambda r: -len(str(r.get("text", "")))):
        surface, kind = str(raw.get("text", "")), str(raw.get("type", ""))
        if not surface or kind not in ENTITY_TYPES or surface.lower() in by_surface:
            continue
        at = lowered.find(surface.lower())
        while at >= 0:
            entity = Entity(at, at + len(surface), kind)
            if not any(entity.overlaps(t) for t in taken):
                by_surface[surface.lower()] = entity
                taken.append(entity)
                break
            at = lowered.find(surface.lower(), at + 1)
    relations: list[Relation] = []
    untyped = 0
    for raw in data.get("relations") or []:
        names = [str(raw.get(side, "")).lower() for side in ("head", "tail")]
        head, tail = by_surface.get(names[0]), by_surface.get(names[1])
        if head is None or tail is None or raw.get("type") not in RELATION_SIGNATURE:
            unbound = [n for n in names if n not in by_surface]
            # Counted when the relation is declared and each unbound endpoint is a span
            # of the note. The tuple is searched by equality, so a `type` that is not a
            # string is no declared relation and cannot raise here.
            if unbound and raw.get("type") in RELATION_TYPES:
                untyped += all(n and n in lowered for n in unbound)
            continue
        relation = Relation(head, str(raw["type"]), tail)
        if signature_allows(relation) and relation not in relations:
            relations.append(relation)
    return Extraction(sorted(taken, key=lambda e: e.start), relations, untyped)


# Loom stores a relation lemmatised ("owned_by" -> "own_by"); the verbs that state a
# declared relation, and whether subject and object come reversed ("the team owns X").
_LOOM_RELATIONS = {
    "own_by": ("owned_by", False),
    "maintain_by": ("owned_by", False),
    "own": ("owned_by", True),
    "maintain": ("owned_by", True),
    "owner_of": ("owned_by", True),
    "depend_on": ("depends_on", False),
    "read_from": ("depends_on", False),
    "call": ("depends_on", False),
    "use": ("depends_on", False),
    "back": ("depends_on", True),
}
# The templates' wordings of a declared relation, as an extractor may phrase them: those
# whose subject is the labelled head, and those whose subject is the labelled tail. The
# typed summary's edge test reads the verbs the triple writer stores for the second
# reversed (`reversed_verbs`) and every other verb as stored.
_FORWARD_WORDINGS = (
    "is_owned_by",
    "is_maintained_by",
    "belongs_to",
    "depends_on",
    "reads_from",
    "calls",
    "uses",
    "needs",
    "writes_to",
    "stores_in",
    "keeps_in",
)
_REVERSED_WORDINGS = (
    "owns",
    "maintains",
    "owner_of",
    "is_the_owner_of",
    "backs",
    "is_a_dependency_of",
    "is_dependency_of",
    "is_called_by",
)


def _stored_verbs(wordings: tuple[str, ...]) -> frozenset[str]:
    """`wordings` as the triple writer stores a verb: its head-word lemma
    (`canonicalize_verb`), then `canonical_relation`."""
    from server.memory.domain.search_text import canonicalize_verb

    canonical = _graph_quality().canonical_relation
    return frozenset(canonical(canonicalize_verb(w)).verb for w in wordings)


@functools.cache
def reversed_verbs() -> frozenset[str]:
    """The stored verbs whose subject is the labelled tail."""
    return _stored_verbs(_REVERSED_WORDINGS)


@functools.cache
def relation_verbs() -> frozenset[str]:
    """Every stored verb the edge test reads as a declared relation, in either direction:
    `_LOOM_RELATIONS` and the templates' wordings."""
    return frozenset(_LOOM_RELATIONS) | _stored_verbs(_FORWARD_WORDINGS) | reversed_verbs()


def _fold(text: str) -> str:
    """`text` lowered, with hyphens, spaces and underscores read alike: the graph stores
    such spellings of one name apart. One character for one keeps a note's offsets."""
    return re.sub(r"[ _-]", "-", text.lower())


def _named(text: str, stated: tuple[Entity, ...] | list[Entity], name: str) -> list[Entity]:
    """The stated entities a graph endpoint may name, those it spells exactly first. The
    graph's triples carry no entity types and it stores names normalised ("audit-postgres" as
    "audit-postgre"), so an endpoint is read as a stated entity its name falls in."""
    lowered, form = _fold(text), _fold(name)
    if not form:
        return []
    spelled = [e for e in stated if lowered[e.start : e.end] == form]
    near: list[Entity] = []
    at = lowered.find(form)
    while at >= 0:
        found = Entity(at, at + len(form), "")
        near += [e for e in stated if e.overlaps(found) and e not in spelled + near]
        at = lowered.find(form, at + 1)
    return spelled + near


def parse_loom_facts(
    text: str, stated: tuple[Entity, ...] | list[Entity], rows: list[dict[str, Any]]
) -> Extraction:
    """`facts.list` rows as spans of `text`, read as the first pair of stated entities
    whose types fit the relation; a row of another relation, or one whose endpoints name
    no such pair, is dropped."""
    relations: list[Relation] = []
    for row in rows:
        declared = _LOOM_RELATIONS.get(str(row["relation"]))
        if declared is None:
            continue
        rel_type, reversed_ = declared
        subjects = _named(text, stated, str(row["subject"]))
        objects = _named(text, stated, str(row["object"]))
        heads, tails = (objects, subjects) if reversed_ else (subjects, objects)
        relation = next(
            (
                Relation(h, rel_type, t)
                for h in heads
                for t in tails
                if not h.overlaps(t) and signature_allows(Relation(h, rel_type, t))
            ),
            None,
        )
        if relation is not None and relation not in relations:
            relations.append(relation)
    entities = sorted({e for r in relations for e in (r.head, r.tail)}, key=lambda e: e.start)
    return Extraction(entities, relations)


def rejected_rows(
    note: Note, stated: tuple[Entity, ...] | list[Entity], rows: list[dict[str, Any]]
) -> dict[str, int]:
    """The declared-relation rows the parse drops, which precision does not see; read
    subject for object, a dropped row that states a labeled relation is `reversed`."""
    counts = {"declared": 0, "rejected": 0, "reversed": 0}
    for row in rows:
        if str(row["relation"]) not in _LOOM_RELATIONS:
            continue
        counts["declared"] += 1
        if parse_loom_facts(note.text, stated, [row]).relations:
            continue
        counts["rejected"] += 1
        flipped = {**row, "subject": row["object"], "object": row["subject"]}
        back = parse_loom_facts(note.text, stated, [flipped]).relations
        counts["reversed"] += any(_matches(r, g) for r in back for g in note.relations)
    return counts


def stated_facts(text: str, relations: list[Relation]) -> list[list[str]]:
    """Relations as `memory.set` takes them: (subject, relation, object) in the note's words."""
    return [
        [text[r.head.start : r.head.end], r.type, text[r.tail.start : r.tail.end]]
        for r in relations
    ]


def lost_in_graph(text: str, written: list[Relation], back: list[Relation]) -> list[Relation]:
    """Written relations with no relation read back between the same names; the graph
    keys an entity by its name and keeps no type, so neither span nor type is compared."""

    def key(r: Relation) -> tuple[str, str, str]:
        head, tail = text[r.head.start : r.head.end], text[r.tail.start : r.tail.end]
        return (head.lower(), r.type, tail.lower())

    found = {key(r) for r in back}
    return [r for r in written if key(r) not in found]


def server_instrument(health: dict[str, Any]) -> dict[str, Any]:
    """The server a Loom result was read from: its version and the embedder, LLM and build
    that `run_metadata` names. Named fields only: the health answer also holds the
    server's host name and process id, which a run file must not carry."""
    try:
        from bench.quality import run_metadata
    except ImportError:  # run from bench/ without the repository root on the path
        from quality import run_metadata
    return {"server_version": str(health.get("version") or ""), **run_metadata(health)}


# `facts.list` lists at most this many source keys for a triple, any of them.
SOURCE_KEYS_SHOWN = 10
# Requests a call the arm cannot lose to one 5xx sends: an ontology registration, every
# read after a write and a tune call. The extraction write is sent once.
RETRY_ATTEMPTS = 3


def own_rows(text: str, keys: set[str], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The `facts.list` rows of a shared namespace that a note's own memories (`keys`)
    state: those whose source keys hold one of `keys`. A row that lists a full set of
    source keys without one may have dropped the note's, so it is the note's when the note
    names both its endpoints, as `_named` reads a stored name."""
    folded = _fold(text)

    def own(row: dict[str, Any]) -> bool:
        sources = set(row.get("source_keys") or [])
        if sources & keys:
            return True
        ends = (_fold(str(row["subject"])), _fold(str(row["object"])))
        return len(sources) >= SOURCE_KEYS_SHOWN and all(e and e in folded for e in ends)

    return [r for r in rows if own(r)]


def _type_degradations(answer: dict[str, Any]) -> list[str]:
    """The entity type notes of an answer's `degraded`: a write that ran without the
    ontology or dropped its types, or a read that answered without them."""
    return [str(d) for d in answer.get("degraded") or [] if "entity_types_" in str(d)]


def _bench_namespaces() -> Any:
    """`bench/bench_namespaces.py`, which holds the names this process registered."""
    try:
        from bench import bench_namespaces
    except ImportError:  # run from bench/ without the repository root on the path
        import bench_namespaces
    return bench_namespaces


class LoomExtractArm:
    """Each note through `memory.set_from_messages` in a namespace of its own (the
    extractor reads a namespace's memories, so notes sharing one leak into each other),
    read back with `facts.list`, and the entities of the memories it wrote with
    `memory.list`. With `shared` every note goes to one namespace, whose entities are read
    once after the last note (`finish`). Each namespace is registered as a bench namespace
    before its first write; `erasing` erases them when the arm ends."""

    in_process = False
    name = "loom-extract"
    reads_entities = True
    # Whether the namespace accepts entity types: each entity's type is then read back.
    typed = False

    def __init__(
        self,
        notes: list[Note],
        base_url: str,
        run: str,
        org: str = "default",
        keep: bool = False,
        shared: bool = False,
    ) -> None:
        self._by_text = {n.text: n for n in notes}
        self._url, self._run = base_url.rstrip("/"), run
        self._org, self._keep, self._shared = org, keep, shared
        self._token = os.environ.get("LOOM_API_KEY", "")
        self._client: Any = None
        self._registered: list[str] = []
        self._keys: list[str] = []  # the memory keys the last write wrote
        self.version = "loom"
        self.extra: dict[str, Any] = {
            "instrument": {},  # the server, read at load
            "loom_triples": {},
            "loom_rejected": {"declared": 0, "rejected": 0, "reversed": 0},
        }
        if self.reads_entities:
            # Per note: each entity of its memories with its type ("" for none), and what
            # its extraction cost. With `shared`, `loom_namespace` holds the entities and
            # triples of the one namespace instead.
            self.extra |= {"layout": "namespace" if shared else "note", "loom_calls": {}}
            self.extra |= {"loom_namespace": {}} if shared else {"loom_entities": {}}

    def _post(self, op: str, body: dict[str, Any], attempts: int = 1) -> Any:
        from _http import post_json

        body = {"org": self._org, "agent": "bench", **body}
        return post_json(
            self._client,
            f"{self._url}/v1/{op}",
            body,
            token=self._token,
            timeout_s=900,
            attempts=attempts,
        )

    def _bookkeeping(self, path: str, body: dict[str, Any]) -> Any:
        """The POST the namespace helpers send a registration or an erasure through."""
        return self._post(path.removeprefix("/v1/"), body)

    def register(self, namespace: str) -> None:
        """A bench namespace, registered before its first write and remembered for the
        erasure. Capture stays the server's default: the arm asks no question. A refused
        registration is logged by the helper and the write goes on."""
        names = _bench_namespaces()
        names.remember_bench_namespace(self._org, namespace)
        names.register_bench_namespace_sync(
            self._bookkeeping,
            org=self._org,
            namespace=namespace,
            description="local relation extraction: one service note",
            capture=False,
            keep=self._keep,
        )

    def erasing(self) -> contextlib.AbstractContextManager[None]:
        """A block that erases, when it exits, the namespaces registered inside it: after
        the last note, after an error and after an interrupt. `--keep-namespaces` keeps
        them, registered so that the idle collector leaves them."""
        return _bench_namespaces().erase_on_exit_sync(
            self._bookkeeping, org=self._org, keep=self._keep
        )

    def load(self) -> None:
        try:
            import httpx

            self._client = httpx.Client()
            health = self._client.get(f"{self._url}/v1/health", timeout=10).json()
        except Exception as e:  # noqa: BLE001 — an unreachable server is a reported outcome
            raise ExtractorUnavailable(f"{type(e).__name__}: {e}") from e
        self.version = f"loom {health.get('version', '?')}"
        self.extra["instrument"] = server_instrument(health)

    def _write(self, note: Note, namespace: str) -> tuple[Entity, ...] | list[Entity]:
        """Write the note; the typed entities the graph's names are read back against."""
        wrote = self._post(
            "memory.set_from_messages",
            {
                "namespace": namespace,
                "messages": [{"role": "user", "content": note.text}],
                "llm_cache": False,
            },
        )
        self.version = f"loom {wrote['llm_provider']}:{wrote['llm_model']}"
        self._keys = [str(w["memory_key"]) for w in wrote.get("written") or []]
        if self.reads_entities:
            self.extra["loom_calls"][note.id] = {
                "tokens_in": int(wrote.get("tokens_in") or 0),
                "tokens_out": int(wrote.get("tokens_out") or 0),
                "segments": int(wrote.get("segments") or 1),
                "written": len(self._keys),
                # The write ran without the namespace's ontology or dropped its types; the
                # note's type reads add theirs.
                "types_degraded": _type_degradations(wrote),
            }
        # The extractor states no types: its endpoints take the labels', an upper bound.
        return note.entities

    def _entities(self, namespace: str) -> list[str]:
        """The entities of the memories the namespace holds (`memory.list`), each once."""
        names: set[str] = set()
        body: dict[str, Any] = {
            "namespace": namespace,
            "fields": ["entities"],
            "limit": 1000,
            "offset": 0,
        }
        while True:
            page = self._post("memory.list", body, attempts=RETRY_ATTEMPTS)
            names.update(e for row in page["entries"] for e in row.get("entities") or [])
            if not page.get("truncated") or not page["entries"]:
                return sorted(names)
            body["offset"] += page.get("rows_read") or len(page["entries"])

    def _types(self, namespace: str, names: list[str]) -> tuple[dict[str, str], list[str]]:
        """Each of `names` with its type as `facts.related` reads it ("" for none), and the
        entity type notes of those reads' `degraded`."""
        if not self.typed:
            return dict.fromkeys(names, ""), []
        types: dict[str, str] = {}
        degraded: list[str] = []
        for e in names:
            body = {"namespace": namespace, "top_k": 1, "entity": e}
            got = self._post("facts.related", body, attempts=RETRY_ATTEMPTS)
            types[e] = str(got.get("entity_type") or "")
            degraded += _type_degradations(got)
        return types, degraded

    def prepare(self, namespace: str) -> None:
        """What a namespace needs before a note is written to it: nothing here."""
        return None

    def finish(self) -> None:
        """With `shared`, the namespace's entities with their types, and its triples, read
        once after the last note: resolution and the majority of each type have run."""
        if not (self._shared and self.reads_entities and self._registered):
            return
        (namespace,) = self._registered
        names = self._entities(namespace)
        body = {"namespace": namespace, "provenance": ["extracted", "inferred"], "limit": 500}
        triples: dict[tuple[str, str, str], None] = {}
        for e in names:
            listed = self._post("facts.list", {**body, "entity": e}, attempts=RETRY_ATTEMPTS)
            triples |= dict.fromkeys(
                (r["subject"], r["relation"], r["object"]) for r in listed["rows"]
            )
        types, degraded = self._types(namespace, names)
        self.extra["loom_namespace"] = {
            "entities": types,
            "triples": [list(t) for t in triples],
            "types_degraded": degraded,
        }

    def extract(self, text: str) -> Extraction:
        note = self._by_text[text]
        # Per arm too: arms run in one invocation must not read each other's triples.
        # A note id such as `cue_free-person-001` takes hyphens, as a namespace name does.
        namespace = f"{self._run}-{self.name}" + ("" if self._shared else f"-{note_slug(note)}")
        if namespace not in self._registered:
            self._registered.append(namespace)
            self.register(namespace)
        try:
            self.prepare(namespace)
            stated = self._write(note, namespace)
            listed = self._post(
                "facts.list",
                {
                    "namespace": namespace,
                    "include_sources": True,
                    "provenance": ["extracted", "inferred"],
                    "limit": 100,
                }
                | ({"sort_by": "recency"} if self._shared else {}),
                attempts=RETRY_ATTEMPTS,
            )
            rows = listed["rows"]
            if self._shared:  # the note's triples are those its own memories state
                rows = own_rows(note.text, set(self._keys), rows)
            elif self.reads_entities:
                names = self._entities(namespace)
                types, degraded = self._types(namespace, names)
                self.extra["loom_entities"][note.id] = types
                self.extra["loom_calls"][note.id]["types_degraded"] += degraded
        except Exception as e:  # noqa: BLE001 — one failed write or read skips its note
            raise NoteSkipped(f"{type(e).__name__}: {e}") from e
        self.extra["loom_triples"][note.id] = [
            [r["subject"], r["relation"], r["object"]] for r in rows
        ]
        for k, n in rejected_rows(note, stated, rows).items():
            self.extra["loom_rejected"][k] += n
        return parse_loom_facts(text, stated, rows)


class LoomStatedArm(LoomExtractArm):
    """The span model's candidates written through `memory.set` as `entities` and
    `relations`, read back from the graph. Reports each relation that did not come back."""

    name = "loom-stated"
    reads_entities = False

    def __init__(
        self,
        notes: list[Note],
        base_url: str,
        run: str,
        spans: SpansArm,
        org: str = "default",
        keep: bool = False,
    ) -> None:
        super().__init__(notes, base_url, run, org, keep)
        self._spans = spans
        self.extra["round_trip_lost"] = []
        self.extra["untyped_endpoint_relations"] = 0

    def load(self) -> None:
        super().load()
        self._spans.load()
        self.version += f", {self._spans.version}"

    def _write(self, note: Note, namespace: str) -> tuple[Entity, ...] | list[Entity]:
        got = self._spans.extract(note.text)
        self.extra["untyped_endpoint_relations"] += got.untyped_endpoint_relations
        self._written = got.relations[:8]  # memory.set takes at most 8
        self._post(
            "memory.set",
            {
                "namespace": namespace,
                "memory_key": f"note-{note.id}",
                "value": note.text,
                "entities": sorted({note.text[e.start : e.end] for e in got.entities}),
                "relations": stated_facts(note.text, self._written),
            },
        )
        return got.entities

    def extract(self, text: str) -> Extraction:
        back = super().extract(text)
        note = self._by_text[text]
        lost = lost_in_graph(text, self._written, back.relations)
        if lost:
            self.extra["round_trip_lost"].append(
                {"note": note.id, "relations": stated_facts(text, lost)}
            )
        return back


def _accept(kind: str, name: str, description: str = "") -> dict[str, Any]:
    """The `namespace.register_ontology` call that accepts one entry, as a tune draft's
    `apply` names it."""
    args = {"kind": kind, "name": name, "description": description, "status": "accepted"}
    return {"op": "namespace.register_ontology", "args": args}


# The typed arm's ontology: the declared entity types, and the declared relations as the
# triple writer stores them (the verb's lemma, then `canonical_relation`).
ONTOLOGY_VERBS = ("own_by", "depend_on")
ONTOLOGY = (
    _accept("entity_type", "service", "A software service or API that runs and answers requests."),
    _accept("entity_type", "datastore", "A database, cache, queue or store that holds data."),
    _accept("entity_type", "team", "A group of people that owns and runs software."),
    _accept("entity_type", "person", "One named human being."),
    *(_accept("relation_verb", verb) for verb in ONTOLOGY_VERBS),
)


class LoomTypedArm(LoomExtractArm):
    """loom-extract in namespaces that accept entity types and relation verbs (`ONTOLOGY`,
    or a tune's drafts), each registered before the namespace's first write."""

    name = "loom-typed"
    typed = True

    def __init__(self, *args: Any, ontology: Any = ONTOLOGY, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self._ontology = list(ontology)
        self._accepted: set[str] = set()  # the namespaces whose ontology is registered

    def prepare(self, namespace: str) -> None:
        """Register the ontology before the namespace's first write. A 5xx is sent again
        up to `RETRY_ATTEMPTS` requests; a registration that still fails skips the
        note, and the next note written to the namespace registers it again."""
        if namespace in self._accepted:
            return
        for apply in self._ontology:
            body = {**apply["args"], "namespace": namespace}
            self._post(apply["op"], body, attempts=RETRY_ATTEMPTS)
        self._accepted.add(namespace)


# A revision's close is a mutation the next read may not see yet: the graph is read at
# once and again after `--settle-s`. `revise_walk` and `delete_walk` judge the settled
# traversal apart: it walks co-occurrence edges, not the relations `facts.list` reads.
RETIRE_STEPS = ("set", "revise_at_once", "revise", "revise_walk", "delete", "delete_walk", "erase")
# Requests a write of the retirement check sends before a 5xx ends the check.
RETIRE_WRITE_ATTEMPTS = 3

# The entities of one `facts.traverse` walk: each with the hop that reached it, or the
# names alone as a run file written without hops holds them.
Walk = dict[str, int] | list[str]
GraphRead = tuple[list[dict[str, Any]], Walk]


def judge_retire(
    text: str, written: list[Relation], dropped: list[Relation], reads: dict[str, GraphRead]
) -> dict[str, bool]:
    """Whether the graph holds what the source states after each step. `reads` maps a step
    to the `facts.list` rows and the `facts.traverse` entities read after it: after the write
    every relation is there; after the revision the kept ones are and the dropped ones are
    not, and the settled traversal from the seed no longer reaches a dropped relation's
    tail (`revise_walk`); after the delete `facts.list` returns no row (`delete`) and the
    traversal no entity (`delete_walk`); after the erasure neither returns anything."""
    stated = [e for r in written for e in (r.head, r.tail)]
    kept = [r for r in written if r not in dropped]

    def holds(step: str) -> bool:
        rows, nodes = reads[step]
        back = parse_loom_facts(text, stated, rows).relations
        if step == "set":
            return not lost_in_graph(text, written, back)
        if step.startswith("revise"):
            gone = lost_in_graph(text, dropped, back)
            return not lost_in_graph(text, kept, back) and len(gone) == len(dropped)
        if step == "delete":
            return not rows
        return not rows and not nodes

    verdict = {step: holds(step) for step in reads}
    if "revise" in reads:
        walked = {e for node in reads["revise"][1] for e in _named(text, stated, node)[:1]}
        verdict["revise_walk"] = not any(r.tail in walked for r in dropped)
    if "delete" in reads:
        verdict["delete_walk"] = not reads["delete"][1]
    return verdict


def dropped_endpoint_hop(
    text: str, written: list[Relation], dropped: list[Relation], nodes: Walk
) -> int | None:
    """The hop at which a walk reaches a dropped relation's tail: None when it does not, or
    when the walk is names alone."""
    if not isinstance(nodes, dict):
        return None
    stated = [e for r in written for e in (r.head, r.tail)]
    tails = {r.tail for r in dropped}
    hops = [hop for node, hop in nodes.items() if tails & set(_named(text, stated, node)[:1])]
    return min(hops, default=None)


def retire_entry(note: Note, erasure: Any, reads: dict[str, GraphRead]) -> dict[str, Any]:
    """One note of the retirement report: the erasure's status, a verdict per step, the hop
    at which the settled walk after the revision reaches the dropped relation's tail, and
    the reads they are judged from. The check drops a note's first relation."""
    written = list(note.relations)
    dropped = written[:1]
    verdict = judge_retire(note.text, written, dropped, reads)
    settled = reads["revise"][1] if "revise" in reads else []
    return {
        "note": note.id,
        "erasure": erasure,
        **{step: verdict[step] for step in RETIRE_STEPS if step in verdict},
        "revise_walk_hop": dropped_endpoint_hop(note.text, written, dropped, settled),
        "reads": {
            step: {
                "triples": [[r["subject"], r["relation"], r["object"]] for r in rows],
                "traverse": nodes,
            }
            for step, (rows, nodes) in reads.items()
        },
    }


def _read_graph(loom: Any, namespace: str, seed: str) -> GraphRead:
    rows = loom._post("facts.list", {"namespace": namespace, "limit": 100})["rows"]
    walk = loom._post("facts.traverse", {"namespace": namespace, "seed_entity": seed})
    # The server reports an entity once, at the first hop that reached it, nearest first.
    return rows, {str(n["entity"]): int(n["hop"]) for n in walk["nodes"]}


def check_retire(notes: list[Note], args: argparse.Namespace) -> dict[str, Any]:
    """Writes each note with two or more relations through `memory.set` in a namespace of its
    own, revises it to a value that states all but its first relation
    (`memory.update_by_id`), deletes it
    (`memory.delete`) and erases the namespace (`erasure.request`), reading the graph after
    each step. The report: the settle time, the server, and one verdict per note and step.
    Each namespace is registered as a bench namespace. A note's last step erases its own,
    and every registered namespace is erased when the check ends, fails or is interrupted."""
    loom = LoomExtractArm(notes, args.loom_url, args.loom_run, args.loom_org)
    loom.load()

    def write(op: str, body: dict[str, Any]) -> Any:
        # The server refuses a write with a retryable 5xx when another write moved the
        # row's head. The report is written after the last note, so one refusal must not
        # end the check.
        return loom._post(op, body, attempts=RETIRE_WRITE_ATTEMPTS)

    results = []
    # The block erases the namespace of a note the check stops inside, before its last step.
    with loom.erasing():
        for note in (n for n in notes if len(n.relations) >= 2):
            namespace, key = f"{args.loom_run}-retire-{note_slug(note)}", f"note-{note.id}"
            written, dropped = list(note.relations), [note.relations[0]]
            seed = note.text[note.relations[0].head.start : note.relations[0].head.end]
            reads: dict[str, GraphRead] = {}

            entities = sorted({note.text[e.start : e.end] for e in note.entities})
            set_body = {"namespace": namespace, "memory_key": key, "value": note.text}
            loom.register(namespace)
            wrote = write(
                "memory.set",
                {**set_body, "entities": entities, "relations": stated_facts(note.text, written)},
            )
            reads["set"] = _read_graph(loom, namespace, seed)
            kept = [r for r in written if r not in dropped]
            revised = stated_facts(note.text, kept)
            write(
                "memory.update_by_id",
                {
                    "memory_id": wrote["memory_id"],
                    # A fact stays open while the value repeats its words: the revision rewords.
                    "value": " ".join(f"{h} {t.replace('_', ' ')} {o}." for h, t, o in revised),
                    "relations": revised,
                },
            )
            reads["revise_at_once"] = _read_graph(loom, namespace, seed)
            time.sleep(args.settle_s)
            reads["revise"] = _read_graph(loom, namespace, seed)
            write("memory.delete", {"namespace": namespace, "memory_key": key})
            time.sleep(args.settle_s)
            reads["delete"] = _read_graph(loom, namespace, seed)
            erased = write(
                "erasure.request",
                {
                    "scope_type": "namespace",
                    "scope_value": namespace,
                    "requester": "bench@example.com",
                },
            )
            reads["erase"] = _read_graph(loom, namespace, seed)
            results.append(retire_entry(note, erased.get("status"), reads))
    return {
        "settle_s": args.settle_s,
        "instrument": loom.extra["instrument"],
        "check_retire": results,
    }


def render_retire(results: list[dict[str, Any]]) -> str:
    """A verdict per note and step, and how many notes pass each step. An erasure that
    answered another status than `completed` was still running at the read: its status
    stands in the `erase` cell and the note leaves that step's count."""

    def judged(r: dict[str, Any], step: str) -> bool:
        return step != "erase" or r.get("erasure") == "completed"

    lines = [
        "| note | " + " | ".join(RETIRE_STEPS) + " |",
        "|" + " --- |" * (len(RETIRE_STEPS) + 1),
    ]
    for r in results:
        cells = [
            ("pass" if r[step] else "FAIL") if judged(r, step) else str(r.get("erasure"))
            for step in RETIRE_STEPS
        ]
        lines.append(f"| {r['note']} | " + " | ".join(cells) + " |")
    totals = []
    for step in RETIRE_STEPS:
        counted = [r for r in results if judged(r, step)]
        totals.append(f"{sum(r[step] for r in counted)}/{len(counted)}")
    lines.append("| passing | " + " | ".join(totals) + " |")
    hops = sorted(h for r in results if (h := r.get("revise_walk_hop")) is not None)
    if hops:
        by_hop = ", ".join(f"hop {h}: {hops.count(h)}" for h in dict.fromkeys(hops))
        lines += [
            "",
            f"Notes whose settled walk after the revision reaches the dropped endpoint: {by_hop}",
        ]
    return "\n".join(lines)


ARMS = (
    "writer",
    "rules",
    "spans",
    "chat",
    "loom-extract",
    "loom-stated",
    "loom-typed",
    "loom-typed-aa",
)


def build_arm(name: str, notes: list[Note], args: argparse.Namespace) -> Any:
    if name == "writer":
        return WriterArm(notes)
    if name == "rules":
        return RulesArm()
    if name == "spans":
        return SpansArm(args.span_model, args.threshold)
    if name == "chat":
        return ChatArm(
            args.chat_base_url, args.chat_model, args.chat_timeout_s, args.chat_token_env
        )
    loom = (notes, args.loom_url, args.loom_run, args.loom_org, args.keep_namespaces)
    if name == "loom-extract":
        return LoomExtractArm(*loom, shared=args.one_namespace)
    if name in ("loom-typed", "loom-typed-aa"):
        typed = LoomTypedArm(*loom, shared=args.one_namespace)
        typed.name = name  # the A/A partner writes namespaces of its own
        return typed
    if name == "loom-stated":
        spans = SpansArm(args.span_model, args.threshold)
        return LoomStatedArm(
            notes, args.loom_url, args.loom_run, spans, args.loom_org, args.keep_namespaces
        )
    raise SystemExit(f"unknown arm {name!r}; choose from {', '.join(ARMS)}")


# --------------------------------------------------------------------------- running


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


def _skip_line(note: Note, reason: object) -> str:
    """A note with no answer, as a result lists it under `skipped`."""
    return f"{note.id}: {reason}"[:200]


def run_arm(name: str, notes: list[Note], args: argparse.Namespace) -> dict[str, Any]:
    """Load one arm and score every note; called in the arm's own process."""
    arm = build_arm(name, notes, args)
    started = time.perf_counter()
    try:
        arm.load()
    except ExtractorUnavailable as e:
        return {"arm": name, "available": False, "reason": str(e), "coverage": 0.0}
    load_s = time.perf_counter() - started
    first_s = wall_s = 0.0
    cpu_started = time.process_time()
    answers: list[Extraction | None] = []
    skipped: list[str] = []
    # A Loom arm erases the namespaces it registered when the block exits, after a
    # failure or an interrupt too; the other arms have none.
    with getattr(arm, "erasing", contextlib.nullcontext)():
        for i, note in enumerate(notes):
            t0 = time.perf_counter()
            try:
                answers.append(arm.extract(note.text))
            except NoteSkipped as e:
                answers.append(None)
                skipped.append(_skip_line(note, e))
            took = time.perf_counter() - t0
            wall_s += took
            if i == 0:
                first_s = took
        getattr(arm, "finish", lambda: None)()  # before the erasure: a shared namespace's reads
        quality = quality_fields(notes, answers)
        cpu_s = time.process_time() - cpu_started
    out: dict[str, Any] = {"arm": name, "available": True, "version": arm.version}
    out.update(quality)
    out["skipped"] = skipped
    out["notes_per_s"] = round(len(notes) / wall_s, 3) if wall_s else None
    out["cold_start_s"] = round(load_s + first_s, 3)
    # A chat arm's compute is the model server's, not this process's.
    out["cpu_s_per_note"] = round(cpu_s / len(notes), 5) if arm.in_process and notes else None
    out["peak_rss_mb"] = _peak_rss_mb() if arm.in_process else None
    out.update(getattr(arm, "extra", {}))
    return out


def _child_argv(name: str, result_path: str, args: argparse.Namespace, run: str = "") -> list[str]:
    keep = ["--keep-namespaces"] if args.keep_namespaces else []
    shared = ["--one-namespace"] if args.one_namespace else []
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        "--arm",
        name,
        "--result-json",
        result_path,
        "--dataset",
        str(args.dataset),
        "--span-model",
        args.span_model,
        "--threshold",
        str(args.threshold),
        "--chat-base-url",
        args.chat_base_url,
        "--chat-model",
        args.chat_model,
        "--chat-timeout-s",
        str(args.chat_timeout_s),
        "--chat-token-env",
        args.chat_token_env,
        "--loom-url",
        args.loom_url,
        "--loom-run",
        run or args.loom_run,
        "--loom-org",
        args.loom_org,
        "--limit",
        str(args.limit),
        *shared,
        *keep,
    ]


def run_arms(
    names: list[str], args: argparse.Namespace, done_so_far: Any = None
) -> list[dict[str, Any]]:
    """Each arm in a fresh interpreter, so memory and cold start are its own. With
    `--repeats N` the arms run in turn N times, each repeat under its own `--loom-run`.
    `done_so_far`, when given, is called with the results after each arm, so an arm that
    fails later leaves the finished ones written."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        for k in range(args.repeats):
            run = f"{args.loom_run}-r{k}" if args.repeats > 1 else args.loom_run
            for name in names:
                path = str(Path(tmp) / f"{name}-{k}.json")
                done = subprocess.run(_child_argv(name, path, args, run), check=False)
                if done.returncode != 0 or not Path(path).exists():
                    raise SystemExit(f"arm {name!r} failed with exit code {done.returncode}")
                result = json.loads(Path(path).read_text())
                results.append(result | ({"repeat": k} if args.repeats > 1 else {}))
                if done_so_far is not None:
                    done_so_far(results)
    return results


# --------------------------------------------------------------------------- typed entities


def _graph_quality() -> Any:
    """The server's normal forms of entity names and verbs, and its identifier shapes."""
    from server.memory.domain import graph_quality

    return graph_quality


def name_key(name: str) -> str:
    """A name as the typed summary matches labels to the graph: its canonical text, with
    hyphens, spaces and underscores read alike, as `_named` reads a stored name."""
    return _fold(_graph_quality().canonical_entity_text(name))


@dataclass
class Labels:
    """What the labels say of one scoring unit (a note, or one namespace's notes), by
    `name_key`: each typed entity's type, the typed names whose type only their sentence gives, the
    names labelled of no type, the relations, the pairs a note relates without a declared
    relation (one it denies, or any pair of an undeclared note), whose edge only a declared
    verb makes wrong, and each name's span as the note spells it."""

    types: dict[str, str] = field(default_factory=dict)
    cue_free: set[str] = field(default_factory=set)
    untyped: set[str] = field(default_factory=set)
    relations: set[tuple[str, str, str]] = field(default_factory=set)
    unjudged: set[tuple[str, str]] = field(default_factory=set)
    raw: dict[str, str] = field(default_factory=dict)


def labels_of(notes: list[Note]) -> Labels:
    """The labels of `notes` as one unit. A name several spans carry takes the type most
    of them carry (the first one labelled on a tie), and is cue-free when any of them is."""
    votes: dict[str, Counter[str]] = {}
    out = Labels()
    for note in notes:
        spans = {e: note.text[e.start : e.end] for e in (*note.entities, *note.untyped)}
        name = {e: name_key(raw) for e, raw in spans.items()}
        for e, raw in spans.items():
            out.raw.setdefault(name[e], raw)
        for e in note.entities:
            votes.setdefault(name[e], Counter())[e.type] += 1
        out.cue_free |= {name[e] for e in note.cue_free}
        out.untyped |= {name[e] for e in note.untyped}
        out.relations |= {(name[r.head], r.type, name[r.tail]) for r in note.relations}
        pairs = [(name[r.head], name[r.tail]) for r in note.denied]
        if note.category == "undeclared":
            pairs += [(name[a], name[b]) for a in note.entities for b in note.entities]
        out.unjudged |= {p for h, t in pairs for p in ((h, t), (t, h))}
    out.types = {n: v.most_common(1)[0][0] for n, v in votes.items()}
    out.untyped -= set(out.types)
    return out


def declared_relations(triples: list[list[str]]) -> set[tuple[str, str, str]]:
    """The triples that state a declared relation, as (head, relation, tail) by
    `name_key`, each verb read as the triple parser reads it (`_LOOM_RELATIONS`)."""
    out: set[tuple[str, str, str]] = set()
    for subject, relation, obj in triples:
        if (declared := _LOOM_RELATIONS.get(relation)) is not None:
            rel_type, reversed_ = declared
            head, tail = (obj, subject) if reversed_ else (subject, obj)
            out.add((name_key(head), rel_type, name_key(tail)))
    return out


def stated_edges(labels: Labels, triples: list[list[str]]) -> set[tuple[str, str]]:
    """The triples between two typed labels as (head, tail) edges by `name_key`, whatever
    their verb: subject first, or object first for a verb stored for a reversed wording
    (`reversed_verbs`). A triple on a pair `unjudged` holds, and not a labelled edge, is
    left out unless its verb states a declared relation (`relation_verbs`): there a
    faithful extractor stores the denial or the undeclared relation under a verb of its
    own, and a verb that states a declared relation is the wrong edge, whichever arm
    stores it."""
    edges = {(h, t) for h, _, t in labels.relations}
    out: set[tuple[str, str]] = set()
    for s, verb, o in triples:
        head, tail = (o, s) if verb in reversed_verbs() else (s, o)
        edge = (name_key(head), name_key(tail))
        if not (edge[0] in labels.types and edge[1] in labels.types):
            continue
        if edge in edges or edge not in labels.unjudged or verb in relation_verbs():
            out.add(edge)
    return out


def _by_key(got: dict[str, str]) -> dict[str, str]:
    """Entities read back, each with its type, by `name_key`. Spellings that read alike are
    one entity, typed when any of them is."""
    out: dict[str, str] = {}
    for name, given in got.items():
        key = name_key(name)
        if not out.get(key):
            out[key] = given
    return out


def typed_counts(labels: Labels, got: dict[str, str], triples: list[list[str]]) -> Counter[str]:
    """One unit's counts. `got` maps each entity read back to its type ("" for none) and is
    matched to the labels by `name_key`. A typed label counts as cue-free or cued; an
    entity no label types counts towards null precision, as left untyped (no type) or not,
    and a labelled untyped one also towards the distractors' null precision. Span counts
    leave out the names labelled of no type; `span_fp` counts the entities read back that
    match no label (`unmatched_share`). Relations count twice: declared ones by their
    verb (`relation`), and every labelled edge by its head, tail and direction whatever
    the verb (`edge`), over the edges `stated_edges` judges."""
    c: Counter[str] = Counter()
    got = _by_key(got)
    for name, kind in labels.types.items():
        part, given = CUE_FREE if name in labels.cue_free else "cued", got.get(name, "")
        c["span_tp" if name in got else "span_fn"] += 1
        c[f"{part}_tp" if given == kind else f"{part}_fn"] += 1
        c[f"{part}_fp"] += given != kind and given in ENTITY_TYPES
    c["read_back"] += len(got)
    for name, given in got.items():
        if name not in labels.types:
            c["span_fp"] += name not in labels.untyped
            c["null_total"] += 1
            c["null_left"] += given == ""
        if name in labels.untyped:
            c["distractor_total"] += 1
            c["distractor_left"] += given == ""
    stated = declared_relations(triples)
    c["relation_tp"] += len(stated & labels.relations)
    c["relation_fp"] += len(stated - labels.relations)
    c["relation_fn"] += len(labels.relations - stated)
    edges = {(h, t) for h, _, t in labels.relations}
    between = stated_edges(labels, triples)
    c["edge_tp"] += len(between & edges)
    c["edge_fp"] += len(between - edges)
    c["edge_fn"] += len(edges - between)
    return c


_STATS = ("precision", "recall", "f1")
# Ratios of two counts: (numerator, denominator).
_SHARES = {
    "null_precision": ("null_left", "null_total"),
    "distractor_null_precision": ("distractor_left", "distractor_total"),
    "unmatched_share": ("span_fp", "read_back"),
}
TYPED_METRICS = (
    *(f"{group}_{s}" for group in (CUE_FREE, "cued", "all") for s in _STATS),
    *_SHARES,
    *(f"{group}_{s}" for group in ("span", "edge", "relation") for s in _STATS),
)


def ratio_pair(c: Counter[str], metric: str) -> tuple[int, int]:
    """One of `TYPED_METRICS` as the numerator and denominator it is the ratio of, so that
    summed counts give it over any set of units. Typed scores are over the 4 types; `all`
    is cue-free and cued together."""
    if metric in _SHARES:
        num, den = _SHARES[metric]
        return c[num], c[den]
    group, stat = metric.rsplit("_", 1)
    groups = (CUE_FREE, "cued") if group == "all" else (group,)
    tp, fp, fn = (sum(c[f"{g}_{k}"] for g in groups) for k in ("tp", "fp", "fn"))
    pairs = {"precision": (tp, tp + fp), "recall": (tp, tp + fn), "f1": (2 * tp, 2 * tp + fp + fn)}
    return pairs[stat]


def typed_metrics(c: Counter[str]) -> dict[str, float | None]:
    return {m: _ratio(*ratio_pair(c, m)) for m in TYPED_METRICS}


def suffix_type(text: str, canonical: bool = False) -> str:
    """The suffix rule: an identifier is of no type; then a datastore suffix, a name ending
    in `team`, two capitalised words a person, else a service. On canonical text the
    suffixes are read in canonical form too (`-postgres` is stored `-postgre`)."""
    gq = _graph_quality()
    if gq.identifier_kind(text):
        return ""
    suffixes = [gq.canonical_entity_text(s) if canonical else s for s in _DATASTORE_SUFFIXES]
    if text.lower().endswith(tuple(f"-{s}" for s in suffixes)):
        return "datastore"
    if text.endswith("team"):
        return "team"
    return "person" if _PERSON_RE.fullmatch(text) else "service"


# The no-model baselines, each over the entities of a Loom arm's runs: (the arm, the type
# it gives an entity from its stored name and the unit's labels). The suffix rule reads the
# span the name matched as the note spells it, an unlabelled name as stored. A kind of the
# shape rule's own (`version`) is a type, so the entity it gives one is not left untyped.
BASELINES: dict[str, tuple[str, Any]] = {
    "shape": ("loom-extract", lambda name, labels: _graph_quality().identifier_kind(name)),
    "always-service": ("loom-typed", lambda name, labels: "service"),
    "suffix": (
        "loom-typed",
        lambda name, labels: suffix_type(labels.raw.get(name_key(name), name)),
    ),
    "suffix-canonical": ("loom-typed", lambda name, labels: suffix_type(name, canonical=True)),
}
TYPED_ARMS = ("loom-typed", "loom-typed-aa")
# The decision rule's floors: (a) the cue-free typed F1, (b) the all-entity typed F1,
# (c) the null precision.
CUE_FREE_FLOOR, ALL_F1_FLOOR, NULL_PRECISION_FLOOR = 0.6, 0.85, 0.9
# (d)'s non-inferiority margin in F1: the A/A band widens it, and a band of 0 does not
# make (d) a superiority test.
NON_INFERIORITY_MARGIN = 0.02
# The decision is withheld when a run skipped, or degraded the entity types of, more than
# this share of its notes, or the runs together skipped more than this share of all.
BROKEN_SHARE_CEILING = 0.02


def _skipped_ids(arm: dict[str, Any]) -> list[str]:
    return [line.split(": ", 1)[0] for line in arm.get("skipped") or []]


def _units(arm: dict[str, Any]) -> dict[str, tuple[dict[str, str], list[list[str]]]]:
    """Each unit a run scores, with its entities and their types and its triples: by note,
    or the one namespace's under `*`."""
    if arm["layout"] == "namespace":
        ns = arm["loom_namespace"]
        return {"*": (ns.get("entities") or {}, ns.get("triples") or [])}
    return {i: (got, arm["loom_triples"].get(i, [])) for i, got in arm["loom_entities"].items()}


def _bootstrap() -> Any:
    from bench import bootstrap

    return bootstrap


def _bound(r: Any) -> dict[str, Any] | None:
    if r is None:
        return None
    return {**{k: round(getattr(r, k), 4) for k in ("mean", "lb", "ub")}, "clusters": r.clusters}


def note_clusters(notes: list[Note]) -> dict[str, str]:
    """The bootstrap's cluster of each note, by name: a cue-free note's is its cue-free
    name (a polysemous name is one cluster whatever its sense), any other note's its first
    labelled entity's name, and a note that labels none is its own. A model's type for a
    name, and its reading of it, repeat on every note that names it, so a name's notes are
    resampled together. A note that names two sits in one of their clusters: joining
    notes by every name they share would join nearly the whole corpus into one."""
    out = {}
    for n in notes:
        named = [name_key(n.text[e.start : e.end]) for e in (*n.cue_free, *n.entities)]
        out[n.id] = f"name:{named[0]}" if named else n.id
    return out


def null_clusters(notes: list[Note]) -> dict[str, str]:
    """(c)'s cluster of each note: its distractor's value, else its `note_clusters` one.
    Null precision counts the names read back that no label types, most of them the
    distractors, and a model types one value (12 over about 120 notes) the same way on
    every note that holds it."""
    by_name = note_clusters(notes)
    return {
        n.id: f"untyped:{name_key(n.text[n.untyped[0].start : n.untyped[0].end])}"
        if n.untyped
        else by_name[n.id]
        for n in notes
    }


def _verdict(r: Any, at: float | None, *, strictly: bool = False) -> bool | None:
    """Pass when the lower bound reaches `at` (passes it, with `strictly`), fail when the
    upper bound is below it, else unresolved (None), as `docs/benchmarks/methodology.md`
    reads an interval; unresolved too without a bound or a threshold."""
    if r is None or at is None:
        return None
    if r.lb > at or (r.lb == at and not strictly):
        return True
    return False if r.ub < at else None


def _every(*verdicts: bool | None) -> bool | None:
    """False when one verdict fails, True when all pass, else unresolved (None)."""
    return False if False in verdicts else (True if all(verdicts) else None)


def decide(
    pooled: dict[str, dict[str, Counter[str]]],
    resamples: int = 10_000,
    clusters: dict[str, str] | None = None,
    by_distractor: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The decision rule. Each bound is a 95% paired bootstrap over the notes the
    criterion's ratio counts in either arm, whole clusters resampled (a note in none is
    its own): `by_distractor` for (c), `clusters` for the rest. A criterion passes when
    its lower bound clears its threshold, fails when its upper bound is below it, and is
    unresolved (None) when the interval straddles it, or when its arms did not run or
    its ratio has no counts in an arm. Typing ships when every criterion passes, and does
    not ship only when one fails:

    (a) loom-typed's cue-free F1 minus the suffix rule's is above 0, and that F1 is at
        least 0.6;
    (b) its all-entity F1 is at least 0.85;
    (c) its null precision is at least 0.9;
    (d) its span and edge F1 minus loom-extract's are not below minus the
        non-inferiority margin, the larger of `NON_INFERIORITY_MARGIN` (0.02 F1) and the
        A/A band.

    The A/A band is the larger end of the 95% interval of loom-typed-aa minus
    loom-typed. A model that answers deterministically gives a band of 0, and the fixed
    margin keeps (d) a non-inferiority test then; (a) reports the band beside its gain.
    The edge test reads every verb, so the untyped arm's own verbs count as the declared
    ones the typed arm is offered, and the declared-verb relation F1, reported beside
    (d), decides nothing."""

    def boot(metric: str, b: str, a: str | None = None, by: dict[str, str] | None = None) -> Any:
        if b not in pooled or (a is not None and a not in pooled):
            return None
        arms = [arm for arm in (b, a) if arm]
        ids = sorted(pooled[b].keys() & pooled[a].keys() if a else pooled[b])
        ids = [i for i in ids if any(ratio_pair(pooled[arm][i], metric)[1] for arm in arms)]
        pairs = {arm: [ratio_pair(pooled[arm][i], metric) for i in ids] for arm in arms}
        if not all(sum(den for _, den in arm_pairs) for arm_pairs in pairs.values()):
            return None
        keys = [(by or {}).get(i, i) for i in ids]
        return _bootstrap().paired_ratio_bootstrap(
            pairs[b], pairs[a] if a else None, keys, resamples=resamples
        )

    def band(metric: str) -> float | None:
        aa = boot(metric, "loom-typed-aa", "loom-typed", clusters)
        return None if aa is None else round(max(abs(aa.lb), abs(aa.ub)), 4)

    def margin(aa_band: float | None) -> float | None:
        return None if aa_band is None else max(NON_INFERIORITY_MARGIN, aa_band)

    own = boot("cue_free_f1", "loom-typed", by=clusters)
    gain = boot("cue_free_f1", "loom-typed", "suffix", clusters)
    every = boot("all_f1", "loom-typed", by=clusters)
    null = boot("null_precision", "loom-typed", by=by_distractor)
    span, edge, rel = (
        boot(f"{m}_f1", "loom-typed", "loom-extract", clusters)
        for m in ("span", "edge", "relation")
    )
    cue_band, span_band, edge_band = (band(f"{m}_f1") for m in (CUE_FREE, "span", "edge"))
    span_margin, edge_margin = margin(span_band), margin(edge_band)
    out: dict[str, Any] = {
        "a": {
            "pass": _every(_verdict(gain, 0, strictly=True), _verdict(own, CUE_FREE_FLOOR)),
            "cue_free_f1": _bound(own),
            "minus_suffix": _bound(gain),
            "aa_band": cue_band,
        },
        "b": {"pass": _verdict(every, ALL_F1_FLOOR), "all_f1": _bound(every)},
        "c": {"pass": _verdict(null, NULL_PRECISION_FLOOR), "null_precision": _bound(null)},
        "d": {
            "pass": _every(
                _verdict(span, None if span_margin is None else -span_margin),
                _verdict(edge, None if edge_margin is None else -edge_margin),
            ),
            "span_minus_untyped": _bound(span),
            "span_aa_band": span_band,
            "span_margin": span_margin,
            "edge_minus_untyped": _bound(edge),
            "edge_aa_band": edge_band,
            "edge_margin": edge_margin,
        },
        "declared_verb_f1_minus_untyped": _bound(rel),
    }
    out["ship"] = _every(*(out[k]["pass"] for k in "abcd"))
    return out


def prompt_gain(typed: dict[str, Any], untyped: dict[str, Any]) -> float | None:
    """The median over notes of a typed run's prompt tokens minus those of the untyped run
    of the same repeat (`loom_calls` of each): in a namespace of its own a note's two
    writes differ by the entity types block. A note's `tokens_in` totals every model call
    its write made, and the typed arm's verbs change which calls run (a relation backfill
    they spare), so one note's difference can flip by more than the block; the median
    reads the block on most notes. None when no note has tokens in both runs."""
    calls = typed.get("loom_calls", {})
    gains = [
        calls[n]["tokens_in"] - untyped[n]["tokens_in"]
        for n in calls.keys() & untyped.keys()
        if calls[n].get("tokens_in") and untyped[n].get("tokens_in")
    ]
    return round(statistics.median(gains), 1) if gains else None


def run_health(arm: dict[str, Any]) -> dict[str, Any]:
    """One run's notes, those it skipped (a 5xx, a timeout, a failed read) and those whose
    entity types degraded: a write that ran without the ontology or dropped its types, or a
    type read that answered without them. Each degradation is counted by what it says. On
    one namespace the type reads follow the last note and are counted apart."""
    calls = arm.get("loom_calls", {})
    skipped_ids = set(_skipped_ids(arm))
    # A note that failed after its write has its call recorded too: it counts as skipped.
    notes, skipped = len(calls.keys() | skipped_ids), len(skipped_ids)
    noted = [c.get("types_degraded") or [] for n, c in calls.items() if n not in skipped_ids]
    degraded = sum(bool(d) for d in noted)
    effects = Counter(d.split(" (", 1)[0] for found in noted for d in found)
    reads = (arm.get("loom_namespace") or {}).get("types_degraded") or []
    effects.update(d.split(" (", 1)[0] for d in reads)
    return {
        "arm": arm["arm"],
        "repeat": arm.get("repeat", 0),
        "notes": notes,
        "skipped": skipped,
        "skipped_share": _ratio(skipped, notes),
        "types_degraded": degraded,
        "types_degraded_share": _ratio(degraded, notes),
        "type_reads_degraded": len(reads),
        "degradations": dict(effects),
    }


def missing_runs(arms: list[dict[str, Any]], plan: dict[str, Any] | None) -> list[str]:
    """Why the Loom extract arms' runs are incomplete: a file that holds no run plan, a
    planned run the file does not hold (the run was cut), or a run that never reached its
    server."""
    if not plan:
        return ["the file holds no run plan"]
    loom = [a for a in arms if a.get("arm") in ("loom-extract", *TYPED_ARMS)]
    reasons = [
        f"{a['arm']} repeat {a.get('repeat', 0)} did not run: {str(a.get('reason'))[:120]}"
        for a in loom
        if not a.get("available")
    ]
    runs = Counter(a["arm"] for a in loom)
    reasons += [
        f"{arm} ran {runs[arm]} of {plan['repeats']} planned runs"
        for arm in plan["arms"]
        if arm in ("loom-extract", *TYPED_ARMS) and runs[arm] < plan["repeats"]
    ]
    return reasons


def withheld(health: list[dict[str, Any]]) -> list[str]:
    """Why the decision is withheld for run health: each run that skipped, or degraded the
    entity types of, more than `BROKEN_SHARE_CEILING` of its notes."""
    reasons = []
    for h in health:
        run = f"{h['arm']} repeat {h['repeat']}"
        if (h["skipped_share"] or 0) > BROKEN_SHARE_CEILING:
            reasons.append(f"{run} skipped {h['skipped']} of {h['notes']} notes")
        if (h["types_degraded_share"] or 0) > BROKEN_SHARE_CEILING:
            reasons.append(
                f"{run} degraded entity types on {h['types_degraded']} of {h['notes']} notes"
            )
    return reasons


def typed_summary(
    notes: list[Note],
    arms: list[dict[str, Any]],
    resamples: int = 10_000,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """What the labels say of each Loom extract arm's entities and triples, its repeats
    pooled, beside the no-model baselines over the same entities; each typed run's
    treatment proof; each run's health; and, on the per-note layout, the decision rule. A
    note any run skipped is left out of every arm, and counted (`excluded`). A typed run
    with no typed entity, or a `prompt_gain` not above 0, makes the result void; a
    missing run (`missing_runs` against `plan`, the arms and repeats the run was given),
    a typed run with no prompt tokens, a run whose skipped or degraded share is above
    `BROKEN_SHARE_CEILING`, or excluded notes above that share of all, withholds the
    decision. A void or withheld summary holds the reasons, the health and the treatment
    proof, and no score or bound. None when no run read entities."""
    runs = [a for a in arms if a.get("available") and a.get("layout")]
    if not runs:
        return None
    ran = {i for a in runs for i in [*a.get("loom_calls", {}), *_skipped_ids(a)]}
    skipped = {i for a in runs for i in _skipped_ids(a)}
    cue_free = {n.id for n in notes if n.category == CUE_FREE}
    every, notes = notes, [n for n in notes if n.id in ran - skipped]
    shared = runs[0]["layout"] == "namespace"
    labels = {"*": labels_of(notes)} if shared else {n.id: labels_of([n]) for n in notes}
    untyped = {
        a.get("repeat", 0): a.get("loom_calls", {}) for a in runs if a["arm"] == "loom-extract"
    }
    pooled: dict[str, dict[str, Counter[str]]] = {}
    tokens: dict[str, Counter[str]] = {}
    treatment = []
    for arm in runs:
        if shared:
            # One namespace holds every note its run wrote, whichever run skipped it.
            held = arm.get("loom_calls", {})
            labels = {"*": labels_of([n for n in every if n.id in held])}
        units = {u: got for u, got in _units(arm).items() if u in labels}
        scorers = [(arm["arm"], None)]
        scorers += [
            (base, rule) for base, (source, rule) in BASELINES.items() if source == arm["arm"]
        ]
        for unit, (got, triples) in units.items():
            for name, rule in scorers:
                typed_as = got if rule is None else {e: rule(e, labels[unit]) for e in got}
                counts = typed_counts(labels[unit], typed_as, triples)
                pooled.setdefault(name, {}).setdefault(unit, Counter()).update(counts)
        for call in arm.get("loom_calls", {}).values():
            tokens.setdefault(arm["arm"], Counter()).update(
                {k: call.get(k, 0) for k in ("tokens_in", "tokens_out", "written")}
            )
        if arm["arm"] in TYPED_ARMS:
            given = [t for got, _ in units.values() for t in got.values()]
            typed = sum(t in ENTITY_TYPES for t in given)
            base = untyped.get(arm.get("repeat", 0), {})
            treatment.append(
                {
                    "arm": arm["arm"],
                    "repeat": arm.get("repeat", 0),
                    "typed_entities": typed,
                    "typed_share": _ratio(typed, len(given)),
                    "prompt_gain_median": None if shared else prompt_gain(arm, base),
                }
            )
    table = {}
    for name, per_unit in pooled.items():
        t = tokens.get(name, Counter())
        table[name] = {
            "runs": sum(a["arm"] == BASELINES.get(name, (name,))[0] for a in runs),
            **typed_metrics(sum(per_unit.values(), Counter())),
            "prompt_tokens_per_memory": _ratio(t["tokens_in"], t["written"]),
            "completion_tokens_per_memory": _ratio(t["tokens_out"], t["written"]),
        }
    health = [run_health(a) for a in runs]
    out: dict[str, Any] = {
        "layout": runs[0]["layout"],
        "arms": table,
        "treatment": treatment,
        "health": health,
        "excluded": {
            "notes": len(skipped),
            "of": len(ran),
            "cue_free": len(skipped & cue_free),
            "cue_free_of": len(ran & cue_free),
        },
        "void": any(_void(t) for t in treatment),
    }
    planned = (plan or {}).get("arms") or [a.get("arm") for a in arms]
    if not shared and any(arm in TYPED_ARMS for arm in planned):
        unproven = [
            f"{t['arm']} repeat {t['repeat']} has no prompt tokens beside loom-extract's"
            for t in treatment
            if t["prompt_gain_median"] is None
        ]
        lost = []
        if len(skipped) > BROKEN_SHARE_CEILING * len(ran):
            lost = [f"{len(skipped)} of {len(ran)} notes are left out, skipped in some run"]
        reasons = missing_runs(arms, plan) + unproven + withheld(health) + lost
        if out["void"] or reasons:
            # No score while the decision is void or withheld: the health and the proof only.
            del out["arms"]
            out["decision"] = {"ship": None, "withheld": reasons}
        else:
            decision = decide(pooled, resamples, note_clusters(notes), null_clusters(notes))
            out["decision"] = {**decision, "withheld": []}
    return out


def _void(proof: dict[str, Any]) -> bool:
    """A typed run that typed no entity, or whose median prompt gain is not above 0."""
    gain = proof["prompt_gain_median"]
    return not proof["typed_entities"] or (gain is not None and gain <= 0)


_TYPED_COLUMNS = (
    ("cue-free P", "cue_free_precision"),
    ("cue-free R", "cue_free_recall"),
    ("cue-free F1", "cue_free_f1"),
    ("cued F1", "cued_f1"),
    ("all F1", "all_f1"),
    ("null P", "null_precision"),
    ("distractor null P", "distractor_null_precision"),
    ("unmatched", "unmatched_share"),
    ("span P", "span_precision"),
    ("span R", "span_recall"),
    ("edge P", "edge_precision"),
    ("edge R", "edge_recall"),
    ("verb rel P", "relation_precision"),
    ("verb rel R", "relation_recall"),
    ("prompt tok/mem", "prompt_tokens_per_memory"),
    ("compl tok/mem", "completion_tokens_per_memory"),
)


def _typed_table(rows: dict[str, dict[str, Any]]) -> list[str]:
    lines = [
        "| arm | " + " | ".join(title for title, _ in _TYPED_COLUMNS) + " |",
        "|" + " --- |" * (len(_TYPED_COLUMNS) + 1),
    ]
    for name, row in rows.items():
        cells = " | ".join(_cell(row.get(key)) for _, key in _TYPED_COLUMNS)
        lines.append(f"| {name} | {cells} |")
    return lines


def _passed(value: bool | None) -> str:
    return {True: "pass", False: "FAIL", None: "unresolved"}[value]


def _health_lines(health: list[dict[str, Any]], repeats: bool = True) -> list[str]:
    lines = [f"Run health (a decision is withheld above {BROKEN_SHARE_CEILING:.0%} in a run):"]
    for h in health:
        reads = f", {h['type_reads_degraded']} type reads" if h["type_reads_degraded"] else ""
        run = f"{h['arm']} repeat {h['repeat']}" if repeats else h["arm"]
        lines.append(
            f"  {run}: {h['skipped']} of {h['notes']} notes skipped, "
            f"{h['types_degraded']} with entity types degraded{reads}"
            + (f" {h['degradations']}" if h["degradations"] else "")
        )
    return lines


def render_typed(summary: dict[str, Any]) -> str:
    """The entity-level table, each typed run's treatment proof, each run's health and the
    decision."""
    layout = "one namespace per note" if summary["layout"] == "note" else "one namespace"
    lines = [f"Typed entities, {layout}, repeats pooled:"]
    if "arms" in summary:
        lines += ["", *_typed_table(summary["arms"])]
    lines += ["", "Treatment proof:"]
    for t in summary["treatment"]:
        gain = t["prompt_gain_median"]
        lines.append(
            f"  {t['arm']} repeat {t['repeat']}: {t['typed_entities']} typed entities "
            f"(share {_cell(t['typed_share'])})"
            + ("" if gain is None else f", median prompt gain {gain:,.1f} tokens")
            + ("  VOID" if _void(t) else "")
        )
    lines += ["", *_health_lines(summary["health"])]
    gone = summary["excluded"]
    lines.append(
        f"  left out of every arm: {gone['notes']} of {gone['of']} notes, "
        f"{gone['cue_free']} of {gone['cue_free_of']} cue-free, skipped in some run"
    )
    decision = summary.get("decision")
    if decision is None:
        return "\n".join(lines)
    reasons = "; ".join(decision["withheld"])
    if summary["void"]:
        verdict = "void" + (f": {reasons}" if reasons else "")
    elif reasons:
        verdict = f"unresolved: {reasons}"
    else:
        verdict = {True: "ship", False: "do not ship", None: "unresolved"}[decision["ship"]]
    lines += ["", f"Decision: {verdict}"]
    if "a" not in decision:  # void or withheld: no bound is read
        return "\n".join(lines)
    a, b, c, d = (decision[k] for k in "abcd")
    lines += [
        f"  (a) {_passed(a['pass'])}: cue-free typed F1 {a['cue_free_f1']}, floor "
        f"{CUE_FREE_FLOOR}; minus the suffix rule {a['minus_suffix']}, above 0 (A/A band "
        f"{a['aa_band']})",
        f"  (b) {_passed(b['pass'])}: all-entity typed F1 {b['all_f1']}, floor {ALL_F1_FLOOR}",
        f"  (c) {_passed(c['pass'])}: null precision {c['null_precision']}, floor "
        f"{NULL_PRECISION_FLOOR}",
        f"  (d) {_passed(d['pass'])}: not below minus the margin, max({NON_INFERIORITY_MARGIN}, "
        f"A/A band): span F1 minus untyped {d['span_minus_untyped']}, margin "
        f"{d['span_margin']} (A/A band {d['span_aa_band']}); edge F1 minus untyped "
        f"{d['edge_minus_untyped']}, margin {d['edge_margin']} (A/A band {d['edge_aa_band']})",
        "  declared-verb relation F1 minus untyped "
        f"{decision['declared_verb_f1_minus_untyped']}: descriptive, no criterion",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- drafts

# A drafted type recovers a label when this share of its members carry the label and it
# holds this share of the first namespace's entities that carry it, or of the members a
# draft keeps when more entities carry it.
RECOVERY_PURITY, RECOVERY_COVERAGE = 0.6, 0.5
# The members `namespace.tune` keeps for a drafted entity type: the server cuts the rest.
TUNE_MAX_MEMBERS = 12


def _ingest(arm: LoomExtractArm, notes: list[Note]) -> list[str]:
    """Every note through a shared-namespace arm, then its namespace read; the notes it
    skipped, as a result lists them."""
    skipped = []
    for note in notes:
        try:
            arm.extract(note.text)
        except NoteSkipped as e:
            skipped.append(_skip_line(note, e))
    arm.finish()
    return skipped


def check_drafts(notes: list[Note], args: argparse.Namespace) -> dict[str, Any]:
    """Every note through `memory.set_from_messages` into one namespace with no ontology;
    `namespace.tune` with `draft_entity_types` on it `--repeats` times, each call's drafts,
    `model_used`, `skipped` and latency kept; then every note again into a second
    namespace that accepts the first call's drafted types and verbs, each through its
    draft's `apply`. Each namespace's skipped notes and degraded entity types are kept as
    its run health. Both namespaces are registered as bench namespaces and erased when
    the check ends, fails or is interrupted."""
    loom = (notes, args.loom_url, f"{args.loom_run}-drafts", args.loom_org, args.keep_namespaces)
    untyped = LoomExtractArm(*loom, shared=True)
    untyped.load()
    report: dict[str, Any] = {
        "instrument": untyped.extra["instrument"],
        "notes": [n.id for n in notes],
        "tunes": [],
    }
    with untyped.erasing():
        report["untyped_skipped"] = _ingest(untyped, notes)
        tune = {"namespace": untyped._registered[0], "draft_entity_types": True}
        for _ in range(args.repeats):
            started = time.perf_counter()
            body = {**tune, "max_ontology_proposals": 10}
            tuned = untyped._post("namespace.tune", body, attempts=RETRY_ATTEMPTS)
            drafts = [p for p in tuned["proposals"] if p["target"] == "namespace.ontology"]
            report["tunes"].append(
                {
                    "latency_s": round(time.perf_counter() - started, 3),
                    "model_used": bool(tuned.get("model_used")),
                    "skipped": tuned.get("skipped") or [],
                    "drafts": [
                        {k: p[k] for k in ("proposed", "rationale", "apply")} for p in drafts
                    ],
                }
            )
        accepted = [d["apply"] for d in report["tunes"][0]["drafts"]] if report["tunes"] else []
        drafted = LoomTypedArm(*loom, shared=True, ontology=accepted)
        drafted.name = "loom-drafted"
        drafted.load()
        report["typed_skipped"] = _ingest(drafted, notes)
    report["untyped"] = untyped.extra["loom_namespace"]
    report["typed"] = drafted.extra["loom_namespace"]
    # The notes each namespace holds a write of: a note whose read failed after it, too.
    report["untyped_written"] = sorted(untyped.extra["loom_calls"])
    report["typed_written"] = sorted(drafted.extra["loom_calls"])
    report["health"] = [
        run_health({**arm.extra, "arm": label, "skipped": report[f"{side}_skipped"]})
        for side, arm, label in (
            ("untyped", untyped, "first namespace (loom-extract)"),
            ("typed", drafted, "second namespace (drafts accepted)"),
        )
    ]
    report["scores"] = score_drafts(notes, report)
    return report


def draft_members(rationale: str) -> list[str]:
    """An entity type draft's members: the backticked names its rationale lists after the
    type's own name."""
    return re.findall(r"`([^`]+)`", rationale)[1:]


def score_drafts(notes: list[Note], report: dict[str, Any]) -> dict[str, Any]:
    """Per tune call: the labels its drafted types recover, the verbs it drafted and those
    that are a declared relation's stored form, and the drafts named like an identifier.
    Then both namespaces scored as typed arms on the same layout: the first, which has no
    ontology, as the comparator, and the second, each drafted type read as the label the
    accepted call's draft recovered; and the tune call's latency p95. Each namespace is
    scored against the labels of the notes it holds a write of; the notes the second
    namespace holds none of are counted (`excluded`)."""
    labels = labels_of([n for n in notes if n.id in set(report["untyped_written"])])
    typed_labels = labels_of([n for n in notes if n.id in set(report["typed_written"])])
    excluded = set(report["notes"]) - set(report["typed_written"])
    keys = {name_key(e) for e in report["untyped"]["entities"]}
    held = Counter(labels.types[k] for k in keys if k in labels.types)

    def recovery(drafts: list[dict[str, Any]]) -> dict[str, Any]:
        kinds = {d["proposed"]: d["apply"]["args"]["kind"] for d in drafts}
        recovered: dict[str, str] = {}
        for d in drafts:
            members = draft_members(d["rationale"]) if kinds[d["proposed"]] == "entity_type" else []
            carried = Counter(labels.types[k] for k in map(name_key, members) if k in labels.types)
            for label, n in carried.items():
                coverage = RECOVERY_COVERAGE * min(held[label], TUNE_MAX_MEMBERS)
                if n >= RECOVERY_PURITY * len(members) and n >= coverage:
                    recovered[d["proposed"]] = label
        verbs = [name for name, kind in kinds.items() if kind == "relation_verb"]
        return {
            "recovered": recovered,
            "types_recovered": len(set(recovered.values())),
            "verbs": verbs,
            "verbs_recovered": [v for v in ONTOLOGY_VERBS if v in verbs],
            "identifier_named": [n for n in kinds if _graph_quality().identifier_kind(n)],
        }

    calls = [recovery(t["drafts"]) for t in report["tunes"]]
    as_label = calls[0]["recovered"] if calls else {}
    entities = report["typed"].get("entities") or {}
    got = {e: as_label.get(t, t) for e, t in entities.items()}
    typed = sum(bool(t) for t in entities.values())
    latencies = sorted(t["latency_s"] for t in report["tunes"])
    first = report["untyped"]
    return {
        "calls": calls,
        "untyped": typed_metrics(
            typed_counts(labels, first["entities"], first.get("triples") or [])
        ),
        "typed": typed_metrics(
            typed_counts(typed_labels, got, report["typed"].get("triples") or [])
        ),
        "typed_entities": typed,
        "typed_share": _ratio(typed, len(entities)),
        "latency_p95_s": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
        "excluded": len(excluded),
    }


def render_drafts(report: dict[str, Any]) -> str:
    scores = report["scores"]
    lines = [f"Tune calls: {len(report['tunes'])}, latency p95 {scores['latency_p95_s']} s"]
    for i, (tune, call) in enumerate(zip(report["tunes"], scores["calls"], strict=True)):
        lines.append(
            f"  call {i}: model_used {tune['model_used']}; types recovered "
            f"{call['types_recovered']}/{len(ENTITY_TYPES)} {call['recovered']}; verbs drafted "
            f"{call['verbs']}, declared {call['verbs_recovered']}; named like an identifier "
            f"{call['identifier_named']}; skipped {tune['skipped']}"
        )
    lines += ["", "First namespace (no ontology), then the first call's drafts accepted:", ""]
    lines += _typed_table({"loom-extract": scores["untyped"], "loom-drafted": scores["typed"]})
    lines.append(
        f"\nTreatment proof: {scores['typed_entities']} typed entities "
        f"(share {_cell(scores['typed_share'])})"
        + ("  VOID" if not scores["typed_entities"] else "")
    )
    lines.append(f"Notes the second namespace holds no write of, left out: {scores['excluded']}")
    health = _health_lines(report["health"], repeats=False)[1:]
    return "\n".join([*lines, "", "Run health, by namespace:", *health])


# --------------------------------------------------------------------------- rescoring


class NotRescored(ValueError):
    """A run file holds nothing an arm's quality fields can be recomputed from."""


# One arm's stored output read again: the notes it ran on, each note's answer or the
# reason it has none, and the counts that are the arm's own.
Reread = tuple[list[Note], list[Extraction | str], dict[str, Any]]


def _rows(triples: list[list[str]]) -> list[dict[str, Any]]:
    """Stored triples as the `facts.list` rows the parsers read."""
    return [{"subject": s, "relation": r, "object": o} for s, r, o in triples]


def _chat_answers(arm: dict[str, Any], notes: list[Note]) -> Reread:
    """Each stored reply through the reply parser. Replies are stored in the dataset's
    order; one the parser cannot read is a skipped note, as in the run."""
    replies = arm["chat_replies"]
    if len(replies) != len(notes):
        raise NotRescored(f"{len(replies)} stored replies for the {len(notes)} notes of --dataset")
    answers: list[Extraction | str] = []
    for note, reply in zip(notes, replies, strict=True):
        try:
            answers.append(parse_chat_reply(note.text, reply))
        except Exception as e:  # noqa: BLE001 — an unreadable reply skips its note, as in the run
            answers.append(f"{type(e).__name__}: {e}")
    untyped = sum(a.untyped_endpoint_relations for a in answers if isinstance(a, Extraction))
    return notes, answers, {"untyped_endpoint_relations": untyped}


def _loom_extract_answers(arm: dict[str, Any], notes: list[Note]) -> Reread:
    """Each note's stored triples through the triple parser, read against the labels as in
    the run. The run's notes are those with stored triples and those it skipped."""
    triples: dict[str, list[list[str]]] = arm["loom_triples"]
    reasons = dict(line.split(": ", 1) for line in arm.get("skipped") or [] if ": " in line)
    ran = [n for n in notes if n.id in triples or n.id in reasons]
    if not len(ran) == len({*triples, *reasons}) == arm["notes"]:
        raise NotRescored(f"--dataset holds {len(ran)} of the run's {arm['notes']} notes")
    answers: list[Extraction | str] = []
    rejected = {"declared": 0, "rejected": 0, "reversed": 0}
    for note in ran:
        if note.id not in triples:
            answers.append(reasons[note.id])
            continue
        rows = _rows(triples[note.id])
        for k, n in rejected_rows(note, note.entities, rows).items():
            rejected[k] += n
        answers.append(parse_loom_facts(note.text, note.entities, rows))
    return ran, answers, {"loom_rejected": rejected}


def rescore_arm(arm: dict[str, Any], notes: list[Note]) -> dict[str, Any]:
    """An arm's result with the fields its stored raw output decides recomputed: the
    quality fields, the skipped notes and the arm's own counts. Every other field is the
    run's. Raises `NotRescored` for an arm the file holds no such output of."""
    name = arm.get("arm")
    if not arm.get("available"):
        raise NotRescored("the arm was unavailable in the run")
    if name == "loom-stated":
        raise NotRescored(
            "its triples were read against the span model's typed entities, "
            "which the file does not hold"
        )
    if name == "chat" and "chat_replies" in arm:
        ran, answers, own = _chat_answers(arm, notes)
    elif name in ("loom-extract", *TYPED_ARMS) and "loom_triples" in arm:
        ran, answers, own = _loom_extract_answers(arm, notes)
    else:
        raise NotRescored("the file holds no raw output of the arm")
    fresh = quality_fields(ran, [a if isinstance(a, Extraction) else None for a in answers])
    fresh["skipped"] = [
        _skip_line(n, a) for n, a in zip(ran, answers, strict=True) if isinstance(a, str)
    ]
    return {**arm, **fresh, **own}


def rescore(report: dict[str, Any], notes: list[Note]) -> tuple[dict[str, Any], list[str]]:
    """A run file's report recomputed from the raw output it stores, with no model and no
    server: each arm's quality fields from its replies or triples, and the typed-entity
    summary from the entities its Loom arms read; a retirement report's verdicts from its
    reads; a drafts report's scores. Measured fields are kept. An arm that cannot be
    rescored is copied unchanged and named, with the reason, in the second value."""
    if "tunes" in report:
        return {**report, "scores": score_drafts(notes, report)}, []
    if "check_retire" in report:
        by_id = {n.id: n for n in notes}
        entries = []
        for stored in report["check_retire"]:
            if stored["note"] not in by_id:
                raise SystemExit(f"note {stored['note']!r} of the run file is not in --dataset")
            reads: dict[str, GraphRead] = {
                step: (_rows(read["triples"]), read["traverse"])
                for step, read in stored["reads"].items()
            }
            entries.append(retire_entry(by_id[stored["note"]], stored.get("erasure"), reads))
        return {**report, "check_retire": entries}, []
    arms: list[dict[str, Any]] = []
    copied: list[str] = []
    for arm in report["arms"]:
        try:
            arms.append(rescore_arm(arm, notes))
        except NotRescored as e:
            arms.append(arm)
            copied.append(f"{arm.get('arm')}: {e}")
    typed = typed_summary(notes, arms, plan=report.get("plan"))
    return {**report, "arms": arms} | ({"typed": typed} if typed else {}), copied


# --------------------------------------------------------------------------- report


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if not isinstance(value, float):
        return str(value)
    if value > 1:
        return f"{value:,.1f}"
    return f"{value:.3f}" if value >= 0.001 or value == 0 else f"{value:.1e}"


_COLUMNS = (
    ("arm", "arm"),
    ("coverage", "coverage"),
    ("entity P", "entity_precision"),
    ("entity R", "entity_recall"),
    ("span acc", "span_accuracy"),
    ("rel P", "relation_precision"),
    ("rel R", "relation_recall"),
    ("wrong dir", "wrong_direction"),
    ("fixes/note", "corrections_per_note"),
    ("notes/s", "notes_per_s"),
    ("cpu s/note", "cpu_s_per_note"),
    ("cold start s", "cold_start_s"),
    ("peak MB", "peak_rss_mb"),
)


def _row_label(r: dict[str, Any]) -> str:
    """An arm's row label, with its repeat when the run made several (`--repeats`)."""
    return f"{r['arm']} r{r['repeat']}" if "repeat" in r else str(r["arm"])


def render_report(results: list[dict[str, Any]]) -> str:
    lines = [
        "| " + " | ".join(title for title, _ in _COLUMNS) + " |",
        "|" + " --- |" * len(_COLUMNS),
    ]
    for r in results:
        if not r["available"]:
            lines.append(f"| {_row_label(r)} | 0 | unavailable: {r['reason'][:120]} |")
            continue
        cells = [_row_label(r), *(_cell(r.get(key)) for _, key in _COLUMNS[1:])]
        lines.append("| " + " | ".join(cells) + " |")
    ran = [r for r in results if r["available"]]
    cue_free = any(CUE_FREE in r["by_category"] for r in ran)
    categories = (*CATEGORIES, CUE_FREE) if cue_free else CATEGORIES
    lines += ["", "Relation false positives by category:", ""]
    lines += ["| arm | " + " | ".join(categories) + " |", "|" + " --- |" * (len(categories) + 1)]
    for r in ran:
        cells = [
            _cell(r["by_category"].get(c, {}).get("relation_false_positives")) for c in categories
        ]
        lines.append(f"| {_row_label(r)} | " + " | ".join(cells) + " |")
    lines += ["", "Denied relations extracted (wrong graph edges), by wording:", ""]
    lines += [
        "| arm | " + " | ".join(NEGATION_FORMS) + " |",
        "|" + " --- |" * (len(NEGATION_FORMS) + 1),
    ]
    for r in results:
        if r["available"]:
            cells = [_cell(r["denied_relations_extracted"].get(f)) for f in NEGATION_FORMS]
            lines.append(f"| {_row_label(r)} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def hardware() -> dict[str, Any]:
    return {
        "machine": platform.machine(),
        "system": platform.platform(),
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
    }


def dataset_name(path: Path) -> str:
    """A dataset as a run file names it: by its path in the repository when it is inside
    it, so the file does not hold the directory the repository is checked out in."""
    resolved = path.resolve()
    return str(resolved.relative_to(ROOT)) if resolved.is_relative_to(ROOT) else str(path)


def rescore_dataset(stored: dict[str, Any], given: Path | None) -> Path:
    """The dataset `--rescore` reads a run file against: the one the file names, in the
    repository when the name is relative, which must be there. A `given` one (`--dataset`,
    or `--typed`'s corpus) that is another is refused; a file that names none is read
    against `given`, else the corpus."""
    named = stored.get("dataset")
    if not named:
        return given or FIXTURE
    if given is not None and dataset_name(given) != named:
        raise SystemExit(
            f"the run file was scored against {named}, not {dataset_name(given)}; "
            "leave out --dataset and --typed to read it against its own"
        )
    path = Path(named) if Path(named).is_absolute() else ROOT / named
    if not path.exists():
        raise SystemExit(f"the run file was scored against {named}, which is not here")
    return path


def _save(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dataset", type=Path, help="default: the corpus, or with --typed its typed corpus"
    )
    parser.add_argument(
        "--typed",
        action="store_true",
        help=f"the typed corpus ({TYPED_FIXTURE.name}): --write-fixture writes it, a run reads it",
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="run N notes spread evenly over the dataset; 0: all"
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="run the arms in turn N times; with --check-drafts, call namespace.tune N times",
    )
    parser.add_argument(
        "--one-namespace",
        action="store_true",
        help="a Loom extract arm writes every note to one namespace and reads it after the last",
    )
    parser.add_argument("--arms", default="writer,rules")
    parser.add_argument("--span-model", default="fastino/gliner2-base-v1")
    parser.add_argument("--threshold", type=float, default=0.5)
    parser.add_argument("--chat-base-url", default="http://localhost:11434/v1")
    parser.add_argument("--chat-model", default="")
    parser.add_argument("--chat-timeout-s", type=float, default=120.0)
    parser.add_argument(
        "--chat-token-env",
        default="",
        help="variable holding a bearer token for --chat-base-url; none is sent by default",
    )
    parser.add_argument(
        "--loom-url",
        default="http://localhost:7777",
        help="the Loom server of a Loom arm; its token is read from LOOM_API_KEY",
    )
    parser.add_argument("--loom-org", default="default", help="org a Loom arm writes to")
    parser.add_argument(
        "--loom-run",
        default=f"bench-lre-{int(time.time())}",
        help="namespace prefix of a Loom arm; one registered bench namespace per note, "
        "erased when the arm ends",
    )
    parser.add_argument(
        "--keep-namespaces",
        action="store_true",
        help="keep a Loom arm's namespaces after the run; --check-retire erases its own",
    )
    parser.add_argument("--out", type=Path, help="write the results as JSON")
    parser.add_argument("--write-fixture", action="store_true", help="regenerate --dataset")
    parser.add_argument(
        "--check-retire",
        action="store_true",
        help="write, revise, delete and erase each note with 2+ relations on --loom-url",
    )
    parser.add_argument("--settle-s", type=float, default=5.0, help="wait before a settled read")
    parser.add_argument(
        "--check-drafts",
        action="store_true",
        help="ingest the dataset (--typed: the typed corpus) untyped into one namespace, draft "
        "entity types with namespace.tune, accept them and ingest again into a second one, on "
        "--loom-url",
    )
    parser.add_argument(
        "--rescore",
        type=Path,
        metavar="FILE",
        help="recompute a run file's quality fields, a retirement file's verdicts or a drafts "
        "file's scores from the raw output it stores, against the dataset it names; no "
        "model, no server",
    )
    parser.add_argument("--arm", help=argparse.SUPPRESS)
    parser.add_argument("--result-json", help=argparse.SUPPRESS)
    args = parser.parse_args()
    given = args.dataset or (TYPED_FIXTURE if args.typed else None)
    args.dataset = given or FIXTURE

    if args.rescore:
        stored = json.loads(args.rescore.read_text())
        report, copied = rescore(stored, load_notes(rescore_dataset(stored, given)))
        if "check_retire" in report:
            print(render_retire(report["check_retire"]))
        elif "tunes" in report:
            print(render_drafts(report))
        else:
            print(render_report(report["arms"]))
            if "typed" in report:
                print("\n" + render_typed(report["typed"]))
        if copied:
            print("\n" + "\n".join(f"copied unchanged: {line}" for line in copied))
        if args.out:
            _save(args.out, report)
            print(f"\n-> {args.out}")
        return 0
    if args.check_retire:
        report = check_retire(load_notes(args.dataset), args)
        print(render_retire(report["check_retire"]))
        if args.out:
            _save(args.out, report)
        return 0
    if args.check_drafts:
        report = check_drafts(spread(load_notes(args.dataset), args.limit), args)
        print(render_drafts(report))
        if args.out:
            _save(args.out, {"dataset": dataset_name(args.dataset), **report})
        return 0
    if args.write_fixture:
        print(f"wrote {write_fixture(args.dataset, args.typed)} notes -> {args.dataset}")
        return 0
    if args.arm:
        result = run_arm(args.arm, spread(load_notes(args.dataset), args.limit), args)
        Path(args.result_json).write_text(json.dumps(result))
        return 0
    names = [a.strip() for a in args.arms.split(",") if a.strip()]
    report = {
        "dataset": dataset_name(args.dataset),
        "hardware": hardware(),
        "plan": {"arms": names, "repeats": args.repeats},
        "arms": [],
    }

    def finished(results: list[dict[str, Any]]) -> None:
        # Each arm as it ends, so an arm that fails later leaves the finished ones in --out.
        if args.out:
            _save(args.out, {**report, "arms": results})

    results = run_arms(names, args, finished)
    print(render_report(results))
    report["arms"] = results
    if any(r.get("layout") for r in results):
        report["typed"] = typed_summary(load_notes(args.dataset), results, plan=report["plan"])
        print("\n" + render_typed(report["typed"]))
    if args.out:
        _save(args.out, report)
        print(f"\n-> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
