"""What a source can prove, what its terms allow and how stale each of its four clocks may
get (docs/architecture/source-contract.md). Pure: no I/O and no settings; callers pass the
bounds they read.

A capability word is proven only by a qualification report run against the source's
current spec digest, or for a native kind by its release (`native_proof`). No report, an
unreadable one or one for another digest proves nothing, so no word a reader merely
declares lifts its mode.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Literal, get_args

Word = Literal[
    "listing",
    "search",
    "revisions",
    "removal_evidence",
    "subscriptions",
    "list_changes",
    "complete_enumeration",
    "document_permissions",
    "identities",
    "service_auth",
    "live_ops",
    "relations",
    "facets",
]
WORDS: tuple[Word, ...] = get_args(Word)
# The words a worker's capability read answers, in the order of `WorkerCapabilitiesOutput`'s
# fields: reordering `Word` changes it, and a unit test pins it.
WORKER_WORDS: tuple[Word, ...] = WORDS[:8]
CredentialMode = Literal["service", "connected", "obo", "none"]
Stage = Literal["offline", "live", "release"]  # release: a native kind proven in CI
Outcome = Literal["proven", "failed", "not_claimed"]
_STAGES: tuple[Stage, ...] = get_args(Stage)
_OUTCOMES: tuple[Outcome, ...] = get_args(Outcome)
REPORT_RESULTS_MAX = 64  # not a setting: thirteen words, a few fixtures each
REPORT_TEXT_MAX = 200  # not a setting: a reason, fixture or API version in a stored report
REASON_MAX = 80  # not a setting: a word's reason in its state, a failed rule's name included
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class WordState:
    declared: bool
    proven: bool
    proven_at: datetime | None  # the proving report's run; None when unproven
    # '' when proven or not declared; else no_report, unreadable, other_digest,
    # not_claimed, failed:<rule>, live_pending (an offline report only) or
    # no_release_proof (a native kind's release does not prove it); partial when proven
    # with a limit
    reason: str = ""


@dataclass(frozen=True, slots=True)
class WordResult:
    word: Word
    outcome: Outcome
    reason: str  # the failed rule for `failed`
    fixture: str


@dataclass(frozen=True, slots=True)
class QualificationReport:
    spec_digest: str
    stage: Stage
    api_version: str
    results: tuple[WordResult, ...]
    ran_at: datetime


def _choice[T: str](value: object, choices: tuple[T, ...]) -> T | None:
    return next((choice for choice in choices if choice == value), None)


def _text(value: object) -> str | None:
    return value if type(value) is str and len(value) <= REPORT_TEXT_MAX else None


def _aware(value: object) -> datetime | None:
    if type(value) is str:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.tzinfo is not None else None


def _result(raw: object) -> WordResult | None:
    if not isinstance(raw, Mapping):
        return None
    word = _choice(raw.get("word"), WORDS)
    outcome = _choice(raw.get("outcome"), _OUTCOMES)
    reason, fixture = _text(raw.get("reason")), _text(raw.get("fixture"))
    if word is None or outcome is None or reason is None or fixture is None:
        return None
    return WordResult(word, outcome, reason, fixture)


def parse_report(raw: object) -> QualificationReport | None:
    """The stored report, or None for anything else: a missing or mistyped field, an
    unknown word, stage or outcome, more than REPORT_RESULTS_MAX results, a text longer
    than REPORT_TEXT_MAX, a naive or unparseable `ran_at`, or a digest that is not 64
    lowercase hex characters. A key it does not know is ignored."""
    if not isinstance(raw, Mapping):
        return None
    digest, results = raw.get("spec_digest"), raw.get("results")
    stage = _choice(raw.get("stage"), _STAGES)
    api_version, ran_at = _text(raw.get("api_version")), _aware(raw.get("ran_at"))
    if (
        type(digest) is not str
        or not _DIGEST.fullmatch(digest)
        or stage is None
        or api_version is None
        or ran_at is None
        or not isinstance(results, list | tuple)
        or len(results) > REPORT_RESULTS_MAX
    ):
        return None
    parsed = tuple(r for r in map(_result, results) if r is not None)
    if len(parsed) != len(results):
        return None
    return QualificationReport(digest, stage, api_version, parsed, ran_at)


@dataclass(frozen=True, slots=True)
class Capabilities:
    words: Mapping[Word, WordState]  # every word of WORDS, read-only
    spec_digest: str

    def proven(self, word: Word) -> bool:
        state = self.words.get(word)
        return state is not None and state.proven


def _unproven(reason: str) -> WordState:
    """A declared word that is not proven, and why."""
    return WordState(declared=True, proven=False, proven_at=None, reason=reason)


def _word_state(word: Word, report: QualificationReport, partial: frozenset[Word]) -> WordState:
    """A declared word's state under a report for the current digest: any failed result
    fails it, and it is proven only when it has results and every one is `proven`."""
    results = [r for r in report.results if r.word == word]
    failed = next((r for r in results if r.outcome == "failed"), None)
    if failed is not None:
        return _unproven(f"failed:{failed.reason}"[:REASON_MAX])
    if not results or any(r.outcome != "proven" for r in results):
        return _unproven("not_claimed")
    reason = "partial" if word in partial else ""
    return WordState(declared=True, proven=True, proven_at=report.ran_at, reason=reason)


def capabilities_from(
    declared: Iterable[Word],
    report: QualificationReport | None,
    spec_digest: str,
    *,
    unreadable: bool = False,
    partial: Iterable[Word] = (),
) -> Capabilities:
    """Every word's state. A word is proven only when it is declared, the report's digest
    equals `spec_digest` (never '') and its results are `proven`. No report proves nothing
    (reason `no_report`, or `unreadable` when the caller could not parse the stored one);
    another digest proves nothing (`other_digest`). A proven word in `partial` keeps reason
    `partial`: it holds with a limit."""
    claimed, limited = frozenset(declared), frozenset(partial)
    states: dict[Word, WordState] = {}
    for word in WORDS:
        if word not in claimed:
            states[word] = WordState(declared=False, proven=False, proven_at=None)
        elif report is None:
            states[word] = _unproven("unreadable" if unreadable else "no_report")
        elif not spec_digest or report.spec_digest != spec_digest:
            states[word] = _unproven("other_digest")
        else:
            states[word] = _word_state(word, report, limited)
    return Capabilities(MappingProxyType(states), spec_digest)


Storage = Literal["allowed", "bounded", "forbidden"]
_STRICTNESS: Mapping[Storage, int] = MappingProxyType({"allowed": 0, "bounded": 1, "forbidden": 2})


@dataclass(frozen=True, slots=True)
class Terms:
    """What the upstream's terms let Loom keep: copies without a bound, copies for
    `bounded_days`, or none."""

    storage: Storage
    bounded_days: int = 0  # >= 1 when storage is `bounded`, else 0
    note: str = ""


def tighter_terms(spec: Terms, admin: Terms | None) -> Terms:
    """The stricter of the two: an admin may only tighten. Both bounded: the fewer days."""
    if admin is None:
        return spec
    spec_rank, admin_rank = _STRICTNESS[spec.storage], _STRICTNESS[admin.storage]
    if admin_rank > spec_rank:
        return admin
    if admin_rank == spec_rank and admin.storage == "bounded":
        return admin if admin.bounded_days < spec.bounded_days else spec
    return spec


ClockName = Literal["content", "permissions", "discoverability", "deletion"]


@dataclass(frozen=True, slots=True)
class LagBounds:
    """How far, in seconds, each clock may fall behind before its state changes."""

    content_s: int
    permissions_s: int
    discoverability_s: int
    deletion_s: int


def tighter_bounds(spec: LagBounds, admin: Mapping[ClockName, int]) -> LagBounds:
    """Per clock, the smaller of the spec's bound and a positive admin value; a missing,
    zero or negative admin value leaves the spec's."""

    def tighter(name: ClockName, bound: int) -> int:
        value = admin.get(name, 0)
        return min(bound, value) if value > 0 else bound

    return LagBounds(
        content_s=tighter("content", spec.content_s),
        permissions_s=tighter("permissions", spec.permissions_s),
        discoverability_s=tighter("discoverability", spec.discoverability_s),
        deletion_s=tighter("deletion", spec.deletion_s),
    )


def content_bound_s(interval_s: int, factor: float) -> int:
    """Seconds past which a source's last sync is behind: its sync interval times
    `knowledge_source_age_objective_factor`, rounded up (after rounding away float noise,
    so 900 x 1.1 is 990). A read's coverage, the card's state and its content clock all
    read this bound."""
    return math.ceil(round(interval_s * factor, 6))


def default_bounds(
    *,
    sync_interval_s: int,
    content_factor: float,
    acl_stale_s: int,
    deletion_max_s: int,
    worker_withhold_s: int,
    worker: bool,
) -> LagBounds:
    """Content: the sync interval times `knowledge_source_age_objective_factor`
    (`content_factor`, `content_bound_s`). Permissions and discoverability: the access
    listing's stale bound. Deletion: the deployment maximum, or for a worker source its
    copies' withhold bound."""
    return LagBounds(
        content_s=content_bound_s(sync_interval_s, content_factor),
        permissions_s=acl_stale_s,
        discoverability_s=acl_stale_s,
        deletion_s=worker_withhold_s if worker else deletion_max_s,
    )


def clamp_deletion(bounds: LagBounds, deletion_max_s: int) -> LagBounds:
    """A declared deletion bound above the deployment maximum is clamped to it."""
    return replace(bounds, deletion_s=min(bounds.deletion_s, deletion_max_s))


@dataclass(frozen=True, slots=True)
class DataSet:
    """One addressable collection of a source (a channel, a repository, a table) and the
    words its reader declares for it."""

    name: str
    declared: frozenset[Word]


@dataclass(frozen=True, slots=True)
class Contract:
    version: int  # the contract's format version
    engine: str  # native or worker
    data_sets: tuple[DataSet, ...]
    capabilities: Capabilities
    lag_bounds: LagBounds
    terms: Terms
    credential_mode: CredentialMode
    rate_budget: float | None  # requests per second the spec allows; None: learned


# The words each native kind declares, a partially held word among them (PARTIAL_WORDS).
# `slack` declares what its private channels need; a public channel's items are
# namespace-wide and need no `document_permissions`. `recording` declares none.
NATIVE_WORDS: Mapping[str, frozenset[Word]] = MappingProxyType(
    {
        "slack": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "document_permissions",
                "identities",
                "service_auth",
                "live_ops",
                "revisions",
            }
        ),
        "linear": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "document_permissions",
                "identities",
                "service_auth",
                "live_ops",
                "revisions",
                "subscriptions",
            }
        ),
        "notion": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "service_auth",
                "live_ops",
                "revisions",
                "subscriptions",
            }
        ),
        "gdrive": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "document_permissions",
                "identities",
                "service_auth",
                "live_ops",
                "revisions",
                "subscriptions",
            }
        ),
        "recording": frozenset(),
        "repository": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "service_auth",
                "revisions",
            }
        ),
    }
)
# The native words a kind holds only in part: proven, each keeps reason `partial`.
PARTIAL_WORDS: Mapping[str, frozenset[Word]] = MappingProxyType(
    {
        "notion": frozenset({"listing"}),
        "linear": frozenset({"identities"}),
    }
)
# The p95 time from an upstream change to a searchable copy each kind aims for: a
# reporting target, not the content clock's bound, which `default_bounds` sets.
FRESHNESS_TARGET_S: Mapping[str, int] = MappingProxyType(
    {"slack": 1800, "linear": 1800, "gdrive": 1800, "notion": 3600, "repository": 86400}
)
