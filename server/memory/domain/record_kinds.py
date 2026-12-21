"""The kinds of development knowledge, declared once: requirement, hypothesis, experiment
and decision. A row of a kind is a memory row whose `memory_type` is the kind; its status
and whether it was set aside are server-owned tags on the row (`kind-status:`,
`set-aside:` and their companions), so a read that holds the row's tags holds its state.

A leaf: it imports `memory_types`, `decision_schema`, `server.core.datetimes` and the
standard library only. `state_of` reads a row's state; `state_value` and `cause_value` are
the Python twins of `state_sql` and `cause_sql`, which a statement selects to read the same
over stored rows.

Only the server writes a reserved tag: every write passes its tags through `carry_state`,
which drops a caller's reserved tags and keeps the head's, unless the write runs inside a
`state_writer` that owns their family.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, date, datetime
from typing import Any, Final, Literal, cast, get_args

from server.core.datetimes import as_aware_utc, end_of_second
from server.memory.domain.decision_schema import PEOPLE_FAMILY, PROPOSED_TAG
from server.memory.domain.decision_schema import SCHEMA_FIELDS as DECISION_FIELDS
from server.memory.domain.memory_types import KIND_TYPES

Kind = Literal["requirement", "hypothesis", "experiment", "decision"]
SetAsideReason = Literal["priority", "constraint", "scope", "premise", "other"]
# What an experiment found for one hypothesis it tests.
Outcome = Literal["supports", "refutes", "inconclusive"]
# What keeps a row from being pursued: refuted wins over set aside.
Pursuit = Literal["refuted", "set_aside", ""]

# The reserved tag prefixes; the value follows the colon.
STATUS: Final = "kind-status:"
STATUS_BY: Final = "kind-status-by:"
STATUS_ON: Final = "kind-status-on:"
SET_ASIDE: Final = "set-aside:"
SET_ASIDE_ON: Final = "set-aside-on:"
SET_ASIDE_NOTE: Final = "set-aside-note:"
# The `kind-status-by:` value of a status its writer stated.
WRITER: Final = "writer"
# not a setting: the longest set-aside note a row keeps, on one line
NOTE_CHARS: Final = 300
# A writer owns a family whole or prefix by prefix (`state_writer`); no prefix starts another.
STATUS_FAMILY: Final = (STATUS, STATUS_BY, STATUS_ON)
SET_ASIDE_FAMILY: Final = (SET_ASIDE, SET_ASIDE_ON, SET_ASIDE_NOTE)
# The decision people tags (`decision:owner:`, `decision:maker:`) are reserved too.
RESERVED: Final = (*STATUS_FAMILY, *SET_ASIDE_FAMILY, *PEOPLE_FAMILY)

# The migration that adds `operator_edges.declared_at`. A build that runs it carries reserved
# tags through every write, so nothing writes one until every live replica runs it.
KINDS_MIGRATION: Final = 257

# Each reason by its tag value; any other value reads `other`.
_REASONS: Final[Mapping[str, SetAsideReason]] = {r: r for r in get_args(SetAsideReason)}
# The `set-aside:` tag of each reason, which a row the server set aside holds: what a read
# finds a set-aside decision by through the tags' bloom filter index.
SET_ASIDE_TAGS: Final = tuple(f"{SET_ASIDE}{r}" for r in _REASONS)
# The words a set-aside label prints for each reason; `other` prints the note's first
# words instead (`served_label.set_aside_words`). A premise set aside or revised may still
# be right, so `premise` says it changed, not that it no longer holds.
REASON_WORDS: Final[Mapping[str, str]] = {
    "priority": "priorities changed",
    "constraint": "a constraint",
    "scope": "out of scope",
    "premise": "a premise changed",
}


@dataclass(frozen=True, slots=True)
class KindSpec:
    kind: Kind
    # The memory_schemas name of the kind's records; the kind's own name for all four.
    schema: str
    # The prefix a record op's key takes from the name; "" for a decision (`decision_key`).
    key_prefix: str
    statuses: tuple[str, ...]
    # The status a row with no status tag reads. An untagged experiment reads `done`: a
    # row written as one before any run state reports a result.
    default_status: str


KINDS: Final[Mapping[str, KindSpec]] = {
    spec.kind: spec
    for spec in (
        KindSpec("requirement", "requirement", "req:", (), ""),
        KindSpec("hypothesis", "hypothesis", "hyp:", ("open", "supported", "refuted"), "open"),
        KindSpec("experiment", "experiment", "exp:", ("planned", "done"), "done"),
        KindSpec("decision", "decision", "", ("proposed", "decided"), "decided"),
    )
}
# The kinds whose status only `kind_state` serves; a decision's stage is served as `stage`.
NON_DECISION_KINDS: Final = KIND_TYPES - {"decision"}
# The status each evidence relation from an experiment gives the hypothesis it points at;
# None for `tests`, which assesses nothing.
EVIDENCE: Final[Mapping[str, str | None]] = {
    "supports": "supported",
    "validates": "supported",
    "refutes": "refuted",
    "tests": None,
}
EVIDENCE_RELATIONS: Final = frozenset(EVIDENCE)
# The evidence relations that set a status: every one but `tests`, and only from an
# experiment that is done (`planned_experiment`).
OUTCOME_RELATIONS: Final = frozenset(r for r, status in EVIDENCE.items() if status)
# The edge an experiment's outcome for a hypothesis is written as.
OUTCOME_RELATION: Final[Mapping[str, str]] = {
    "supports": "supports",
    "refutes": "refutes",
    "inconclusive": "tests",
}
# Why `experiment.record` and `memory.link` refuse an outcome from a planned experiment.
PLANNED_HAS_OUTCOME: Final = (
    "a planned experiment cannot support or refute a hypothesis; record it as done with its result"
)
# A hypothesis record's stated status, when and by whom: only `hypothesis.record` writes
# them, at the server's time and as the caller's actor from its token (`writer_actor`).
STATED_FIELDS: Final = ("stated_status", "stated_at", "stated_by")
# An experiment record's assessment id: an opaque id the server sets, new whenever the
# result or the evidence references change. The evidence edges `experiment.record` writes
# name it, never the text, which an edge has no user to erase it by.
ASSESSMENT: Final = "assessment_id"
# The experiment record fields an assessment id stands for.
ASSESSED_FIELDS: Final = ("result", "evidence_refs")
# not a setting: the longest key a record op derives from a name, after its prefix
SLUG_CHARS: Final = 64


def _field(name: str, description: str, **contract: Any) -> dict[str, Any]:
    return {"name": name, "type": "string", "description": description, **contract}


def _name(kind: str) -> dict[str, Any]:
    return _field("name", f"A short name, the {kind}'s title.", required=True, identity=True)


# The fields of each kind's record schema (`memory_schemas`), registered at first use
# (`kind_records.ensure_kind_schema`).
SCHEMA_FIELDS: Final[Mapping[str, list[dict[str, Any]]]] = {
    "decision": DECISION_FIELDS,
    "requirement": [
        _name("requirement"),
        _field("statement", "What is required, as one or two sentences.", required=True),
        _field("rationale", "Why it is required."),
        _field("source", "Where it comes from: a customer, a contract, a regulation, a person."),
        _field("exception", "When it does not apply."),
    ],
    "hypothesis": [
        _name("hypothesis"),
        _field("claim", "The claim, as one or two sentences.", required=True),
        _field("refutation_criterion", "What result would show the claim wrong."),
        _field("rationale", "Why the team expects it to hold."),
        _field(
            "stated_status",
            "The status its writer stated: open, supported or refuted.",
            enum_values=["open", "supported", "refuted"],
        ),
        _field("stated_at", "When its writer stated that status, ISO 8601 UTC."),
        _field("stated_by", "The writer who stated that status."),
    ],
    "experiment": [
        _name("experiment"),
        _field("tried", "What was tried.", required=True),
        _field("conditions", "The conditions it ran under: data, load, versions."),
        _field("result", "What happened; empty while planned."),
        _field("status", "planned or done.", required=True, enum_values=["planned", "done"]),
        _field(
            "tests", "The hypotheses it tests, each with its outcome, as JSON [{key, outcome}]."
        ),
        _field("evidence_refs", "Links, run ids or file paths behind the result, one a line."),
        _field(
            ASSESSMENT,
            "Set by the server: an opaque id, new whenever result or evidence_refs changes.",
        ),
    ],
}

# The lines of a requirement, hypothesis or experiment row's text, by record field: each
# given field on a line of its own, after its label.
_ROW_LINES: Final[Mapping[str, tuple[tuple[str, str], ...]]] = {
    "requirement": (
        ("statement", ""),
        ("rationale", "Because: "),
        ("source", "Source: "),
        ("exception", "Unless: "),
    ),
    "hypothesis": (
        ("claim", ""),
        ("refutation_criterion", "Shown wrong if: "),
        ("rationale", "Because: "),
    ),
    "experiment": (("tried", "Tried: "), ("conditions", "Conditions: "), ("result", "Result: ")),
}


@dataclass(frozen=True, slots=True)
class SetAsideFacts:
    reason: SetAsideReason
    note: str
    on: str  # YYYY-MM-DD, UTC


@dataclass(frozen=True, slots=True)
class State:
    kind: Kind
    status: str
    status_by: str = ""
    status_on: str = ""
    set_aside: SetAsideFacts | None = None


@dataclass(frozen=True, slots=True)
class KindHead:
    """One row at a key, as `store.reads.kind_heads` returns it: live and served, or one
    that holds its value when read with `held`."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    memory_id: str
    memory_type: str
    tags: tuple[str, ...]
    actor: str
    created_at: datetime  # aware UTC
    version: int
    sensitivity: str
    text: str  # the decoded value, at most 400 characters

    @property
    def identity(self) -> tuple[str, str, str, str]:
        return (self.agent, self.user_id, self.session_id, self.memory_key)


@dataclass(frozen=True, slots=True)
class Assessment:
    """One assessment of a hypothesis: an experiment's evidence edge into it, or its
    writer's stated status."""

    source: Literal["experiment", "writer"]
    key: str  # the experiment's key; '' for the writer
    relation: str  # the evidence relation; '' for the writer
    outcome: str  # supported, refuted or open; '' assesses nothing (`tests`)
    at: datetime  # aware UTC: when it was declared or stated
    by: str = ""  # the edge's author, or the writer's actor


# The order of outcomes stated at one instant: refuted first.
_RANK: Final[Mapping[str, int]] = {"refuted": 3, "supported": 2, "open": 1}


def tag_value(tags: Iterable[str], prefix: str) -> str:
    """The rest of the first tag that starts with `prefix` (exact case), else ''."""
    return next((t[len(prefix) :] for t in tags if t.startswith(prefix)), "")


def planned_experiment(memory_type: str, tags: Iterable[str]) -> bool:
    """Whether a row is an experiment still planned, whose outcome edges assess nothing
    until it is done. An experiment row with no status tag reads done, so it assesses."""
    return memory_type == "experiment" and tag_value(tags, STATUS) == "planned"


def row_text(kind: str, fields: Mapping[str, Any]) -> str:
    """The value of a `kind` row (requirement, hypothesis or experiment) written from its
    record's `fields`. A redaction hashes it to find the records that state a version."""
    return "\n".join(
        f"{label}{text}"
        for name, label in _ROW_LINES[kind]
        if (text := str(fields.get(name) or "").strip())
    )


def is_reserved(tag: str) -> bool:
    """Whether `tag` is under a reserved prefix, in any case."""
    return tag.lower().startswith(RESERVED)


def holds_reserved(tags: Iterable[str]) -> bool:
    """Whether a tag of `tags` is under a reserved prefix in exact case, as `state_of`
    reads them; the Python twin of `reserved_sql`."""
    return any(t.startswith(RESERVED) for t in tags)


# The reserved prefixes the running write owns (`state_writer`).
_OWNED: ContextVar[frozenset[str]] = ContextVar("kind_state_owned", default=frozenset())


@contextmanager
def state_writer(prefixes: Collection[str]) -> Iterator[None]:
    """Inside, a write stores the caller's reserved tags under `prefixes` in place of the
    head's (`carry_state`). Only the server's own writers of a row's state enter it."""
    token = _OWNED.set(frozenset(prefixes))
    try:
        yield
    finally:
        _OWNED.reset(token)


def carry_state(new_tags: Iterable[str], head_tags: Iterable[str]) -> list[str]:
    """The tags a write stores over a head holding `head_tags`: the caller's plain tags, the
    caller's reserved tags under a prefix the running `state_writer` owns, and the head's
    reserved tags under every other prefix, each once. Any other reserved tag of the caller,
    in any case, is dropped. Reserved tags match in exact case (keys in them are
    case-sensitive), so a head's mixed-case one is inert and goes too."""
    owned = _OWNED.get()
    new = list(new_tags)
    plain = [t for t in new if not is_reserved(t)]
    mine = [t for t in new if t.startswith(tuple(owned))]
    kept = [t for t in head_tags if t.startswith(RESERVED) and _family(t) not in owned]
    return list(dict.fromkeys([*plain, *mine, *kept]))


def _family(tag: str) -> str:
    """The reserved prefix `tag` starts with."""
    return next(p for p in RESERVED if tag.startswith(p))


def with_status(tags: Iterable[str], win: Assessment | None) -> list[str]:
    """`tags` with the status family replaced by `win`'s outcome, what set it (the
    experiment's key, or `writer`) and its UTC day; with no winner, none (it reads open)."""
    kept = [t for t in tags if not t.startswith(STATUS_FAMILY)]
    if win is None:
        return kept
    return [
        *kept,
        f"{STATUS}{win.outcome}",
        f"{STATUS_BY}{win.key or WRITER}",
        f"{STATUS_ON}{win.at.astimezone(UTC).date().isoformat()}",
    ]


def with_set_aside(tags: Iterable[str], reason: str, note: str, on: date) -> list[str]:
    """`tags` set aside for `reason` with `note` (no note tag when it is '') on the UTC day
    `on`, the set-aside family replaced. Tags already set aside for that reason with that
    note come back unchanged, so a repeat keeps the day it was first set aside."""
    tags = list(tags)
    held = any(t.startswith(SET_ASIDE) for t in tags)
    if held and (tag_value(tags, SET_ASIDE), tag_value(tags, SET_ASIDE_NOTE)) == (reason, note):
        return tags
    return [
        *without_set_aside(tags),
        f"{SET_ASIDE}{reason}",
        f"{SET_ASIDE_ON}{on.isoformat()}",
        *([f"{SET_ASIDE_NOTE}{note}"] if note else []),
    ]


def without_set_aside(tags: Iterable[str]) -> list[str]:
    """`tags` without the set-aside family: a restored row, its status kept."""
    return [t for t in tags if not t.startswith(SET_ASIDE_FAMILY)]


def clean_note(note: str) -> str:
    """A set-aside note as a row keeps it: control characters dropped, each run of
    whitespace one space (so one line), stripped and cut to NOTE_CHARS."""
    kept = "".join(c for c in note if c.isspace() or unicodedata.category(c) != "Cc")
    return " ".join(kept.split())[:NOTE_CHARS].rstrip()


def status_from(assessments: Iterable[Assessment]) -> Assessment | None:
    """The assessment that sets a hypothesis's status: the latest that assesses anything;
    at one instant refuted, then supported, then open, then an experiment over its
    writer, then the experiment whose key sorts first. None when none assesses."""
    told = [a for a in assessments if a.outcome]
    if not told:
        return None
    # `max` keeps the first of equal items, so key order settles the last tie.
    return max(
        sorted(told, key=lambda a: a.key),
        key=lambda a: (a.at, _RANK.get(a.outcome, 0), a.source == "experiment"),
    )


def writer_assessment(record_json: str, created_at: datetime) -> Assessment | None:
    """The status a hypothesis's writer stated in a record written at `created_at`, if
    any, at the time stated and no later than the second the record was written: a stored
    later time would outrank every experiment until then. A time that does not parse reads
    as that second. A record that keeps the stated status forward stores this time. A
    status no hypothesis takes states nothing: an older build's `memory.record.write` under
    a schema registered by hand without the enum can store one, which would win over an
    experiment and tag the row with a status no read serves."""
    try:
        fields = json.loads(record_json or "{}")
    except ValueError:  # a record that does not parse states nothing
        return None
    if not isinstance(fields, dict):
        return None
    status = str(fields.get("stated_status") or "")
    if status not in KINDS["hypothesis"].statuses:
        return None
    written = end_of_second(as_aware_utc(created_at))
    try:
        at = min(as_aware_utc(datetime.fromisoformat(str(fields.get("stated_at")))), written)
    except ValueError:
        at = written
    return Assessment("writer", "", "", status, at, str(fields.get("stated_by") or ""))


def reaches(evidence: tuple[str, str], target: tuple[str, str]) -> bool:
    """Whether every reader of a row of `target`'s (user_id, session_id) can read a row of
    `evidence`'s: any row for a team row, since only namespace-wide readers see one; for a
    user's row, a row of that user, and of that session when the row is a session's."""
    user, session = target
    return user == "-" or (evidence[0] == user and (session == "-" or evidence[1] == session))


def slug(name: str) -> str:
    """`name` as a key: its ASCII letters and digits in lower case, each run joined by `-`,
    cut at a `-` to at most SLUG_CHARS characters; '' when it holds none."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    joined = "-".join(re.findall(r"[a-z0-9]+", text))
    if len(joined) <= SLUG_CHARS:
        return joined
    cut = joined.rfind("-", 0, SLUG_CHARS + 1)
    return joined[: cut if cut > 0 else SLUG_CHARS]


def record_key(spec: KindSpec, memory_key: str, name: str) -> str:
    """The key a record op writes: the caller's, else the kind's prefix and the name's
    slug; '' when neither gives one."""
    if key := memory_key.strip():
        return key
    words = slug(name)
    return f"{spec.key_prefix}{words}" if words else ""


def state_of(memory_type: str, tags: Iterable[str]) -> State | None:
    """The state a row of `memory_type` holding `tags` reads; None when it is of no kind.
    A status tag the kind does not know reads as the kind's default, and a set-aside reason
    it does not know reads `other`, so no stored tag makes a read fail."""
    spec = KINDS.get(memory_type)
    if spec is None:
        return None
    tags = tuple(tags)
    if spec.kind == "decision":
        status = "proposed" if PROPOSED_TAG in tags else "decided"
    else:
        stated = tag_value(tags, STATUS)
        status = stated if stated in spec.statuses else spec.default_status
    aside = None
    if any(t.startswith(SET_ASIDE) for t in tags):
        aside = SetAsideFacts(
            _REASONS.get(tag_value(tags, SET_ASIDE), "other"),
            tag_value(tags, SET_ASIDE_NOTE),
            tag_value(tags, SET_ASIDE_ON),
        )
    if spec.kind != "hypothesis":
        return State(spec.kind, status, set_aside=aside)
    return State(spec.kind, status, tag_value(tags, STATUS_BY), tag_value(tags, STATUS_ON), aside)


def fields_of(state: Any) -> Mapping[str, Any]:
    """The fields of a row's state, whichever shape holds it: a `State`, a `KindState`
    model or the dump of either, its `set_aside` a mapping or None; {} for None."""
    if state is None:
        return {}
    if isinstance(state, Mapping):
        return state
    if is_dataclass(state) and not isinstance(state, type):
        return asdict(state)
    return cast(Mapping[str, Any], state.model_dump())


def pursuit(state: Any) -> Pursuit:
    """Why a row (its state in any shape `fields_of` reads) is no longer pursued:
    `refuted` for a refuted hypothesis, else `set_aside` while it is set aside, else ''."""
    fields = fields_of(state)
    if fields.get("kind") == "hypothesis" and fields.get("status") == "refuted":
        return "refuted"
    return "set_aside" if fields.get("set_aside") is not None else ""


def state_value(memory_type: str, tags: Iterable[str]) -> Pursuit:
    """The Python twin of `state_sql`."""
    return pursuit(state_of(memory_type, tags))


def cause_value(memory_type: str, tags: Iterable[str]) -> str:
    """The Python twin of `cause_sql`: what refuted a hypothesis, or a set-aside row's
    reason and note on two lines; '' for a row that is neither."""
    state = state_of(memory_type, tags)
    if state is None:
        return ""
    if pursuit(state) == "refuted":
        return state.status_by
    aside = state.set_aside
    return f"{aside.reason}\n{aside.note}" if aside is not None else ""


# The SQL twins, built from the constants above, over a row's `memory_type` and `tags`.
_KIND_LIST: Final = ", ".join(f"'{k}'" for k in sorted(KIND_TYPES))
_REASON_LIST: Final = ", ".join(f"'{r}'" for r in get_args(SetAsideReason))


def _after(prefix: str, a: str) -> str:
    """The SQL twin of `tag_value`: '' when no tag starts with `prefix`."""
    return f"substring(arrayFirst(t -> startsWith(t, '{prefix}'), {a}tags), {len(prefix) + 1})"


def _refuted(a: str) -> str:
    return f"({a}memory_type = 'hypothesis' AND {_after(STATUS, a)} = 'refuted')"


def _set_aside(a: str) -> str:
    return (
        f"({a}memory_type IN ({_KIND_LIST}) "
        f"AND arrayExists(t -> startsWith(t, '{SET_ASIDE}'), {a}tags))"
    )


def _prefix(alias: str) -> str:
    return f"{alias}." if alias else ""


def state_sql(alias: str = "") -> str:
    """`refuted`, `set_aside` or '' for a stored row, as `state_value` reads it."""
    a = _prefix(alias)
    return f"multiIf({_refuted(a)}, 'refuted', {_set_aside(a)}, 'set_aside', '')"


def cause_sql(alias: str = "") -> str:
    """A stored row's cause, as `cause_value` reads it."""
    a = _prefix(alias)
    reason = _after(SET_ASIDE, a)
    return (
        f"multiIf({_refuted(a)}, {_after(STATUS_BY, a)}, {_set_aside(a)}, "
        f"concat(if({reason} IN ({_REASON_LIST}), {reason}, 'other'), '\\n', "
        f"{_after(SET_ASIDE_NOTE, a)}), '')"
    )


def not_current_sql(alias: str = "") -> str:
    """A stored row that is refuted or set aside: `state_sql` is not ''."""
    a = _prefix(alias)
    return f"({_refuted(a)} OR {_set_aside(a)})"


NOT_CURRENT_SQL: Final = not_current_sql()


def reserved_sql(alias: str = "") -> str:
    """A stored row that holds a reserved tag: the SQL twin of `holds_reserved`."""
    held = " OR ".join(f"startsWith(t, '{p}')" for p in RESERVED)
    return f"arrayExists(t -> {held}, {_prefix(alias)}tags)"
