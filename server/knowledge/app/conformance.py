"""A source's qualification: when a worker turn is asked to qualify its spec, how the
report its last commit carries is stored on the source's sync state, and the capability
words a card shows from it (docs/architecture/source-contract.md#qualification). Pure:
the callers read and write the state.

A report proves words only for the spec digest it judged, and only from the live stage:
no report, an unreadable one, one for another digest and an offline one prove nothing.
A native kind's words are proven by the release (`native_proof`). The report's reasons
are shown to the namespace's admins alone.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Final, Literal

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerQualification,
    KnowledgeSourceWorkerWordResult,
)
from server.knowledge.domain.assigned_source import AssignedSourceRefused, assigned_config
from server.knowledge.domain.native_proof import NATIVE_PROVEN, native_digest
from server.knowledge.domain.source_contract import (
    NATIVE_WORDS,
    PARTIAL_WORDS,
    WORDS,
    Capabilities,
    QualificationReport,
    Word,
    WordState,
    capabilities_from,
    parse_report,
)
from server.knowledge.domain.source_worker_schedule import parsed_time
from server.knowledge.domain.sources import KnowledgeSource, is_worker_source

# The word of a claim answer's `server_features` that says the server stores the report a
# turn's last commit carries.
CONTRACT_V2: Final = "contract_v2"
REPORT_KEY: Final = "qualification"  # the stored report, in the sync detail
# {digest, at, timed_out}: the last report a turn sent, and with `timed_out` how many of
# the digest's stored reports in a row ran out of time.
TRIED_KEY: Final = "qualify_tried"
# not a setting: the most a stored report takes as JSON, which the commit model's bounds
# keep every report under (a unit test holds it), so the state row stays small.
MAX_REPORT_BYTES: Final = 8192
# not a setting: a digest a turn reported on is not asked for again sooner, so a report
# that was not stored, or failed on what a later run may not meet, costs one run a day.
RETRY_AFTER_S: Final = 86_400
# The failures a later run of the same spec may not meet: a live check's, which read the
# upstream as it was then, a reader's error, fixtures as the worker found them mounted,
# the run's deadline and a harness that could not run. A criterion's verdict on the
# recording stands until the spec changes, `live_ops`'s `deadline:<op>` included.
_RETRIED_PREFIXES: Final = ("live:", "reader:", "fixtures_")
_RETRIED: Final = frozenset({"deadline", "harness_error"})
# The failures of a run whose time ran out. A reader that waits longer between requests
# than the run's bound allows meets them on every run.
_TIMED_OUT: Final = frozenset(
    {"deadline", "reader:timeout", "live:deadline", "live:reader:timeout"}
)
# not a setting: the stored reports in a row that ran out of time after which the digest
# is not asked for again until the spec changes: one retry for a run a slow upstream cut.
TIMED_OUT_RUNS: Final = 2
# The rule a `document_permissions` pass is held on until the server's leak probe confirms
# it: the worker alone never proves the word.
LEAK_PROBE_PENDING: Final = "leak_probe_pending"

Status = Literal["stored", "other_digest", "not_last_commit"]


def _retried(report: QualificationReport) -> bool:
    """Whether the report failed a word on what a later run may not meet."""
    return any(
        r.outcome == "failed" and (r.reason in _RETRIED or r.reason.startswith(_RETRIED_PREFIXES))
        for r in report.results
    )


def _timed_out(report: QualificationReport | KnowledgeSourceWorkerQualification) -> bool:
    """Whether the report's run ran out of time."""
    return any(r.outcome == "failed" and r.reason in _TIMED_OUT for r in report.results)


def _tried(detail: Mapping[str, Any], profile_digest: str) -> Mapping[str, Any]:
    """The record of the last turn that reported on `profile_digest`; empty for none."""
    tried = detail.get(TRIED_KEY)
    return tried if isinstance(tried, Mapping) and tried.get("digest") == profile_digest else {}


def _timed_out_runs(tried: Mapping[str, Any]) -> int:
    runs = tried.get("timed_out")
    return runs if type(runs) is int else 0


def qualify_due(
    detail: Mapping[str, Any], profile_digest: str, *, now: datetime
) -> Literal["first", "retry"] | None:
    """Why a turn of the source on `profile_digest` should qualify its spec: `first`
    while no report is stored for the digest, `retry` while the stored one failed a word
    on what a later run may not meet; None otherwise, within RETRY_AFTER_S of a turn
    that reported on the digest, and once TIMED_OUT_RUNS of its reports in a row ran out
    of time."""
    report = parse_report(detail.get(REPORT_KEY))
    if report is not None and report.spec_digest != profile_digest:
        report = None
    if report is not None and not _retried(report):
        return None
    tried = _tried(detail, profile_digest)
    if _timed_out_runs(tried) >= TIMED_OUT_RUNS:
        return None
    at = parsed_time(tried.get("at"))
    if at is not None and now - at < timedelta(seconds=RETRY_AFTER_S):
        return None
    return "first" if report is None else "retry"


def _held(result: KnowledgeSourceWorkerWordResult) -> dict[str, str]:
    """The stored form of a result; a `document_permissions` pass is held as failed
    until the leak probe confirms it."""
    if result.word == "document_permissions" and result.outcome == "proven":
        return {"word": result.word, "outcome": "failed", "reason": LEAK_PROBE_PENDING}
    return {"word": result.word, "outcome": result.outcome, "reason": result.reason}


def report_json(report: KnowledgeSourceWorkerQualification, *, now: datetime) -> dict[str, Any]:
    """The report as the sync detail stores it."""
    return {
        "spec_digest": report.spec_digest,
        "stage": report.stage,
        "api_version": report.api_version,
        "results": [{**_held(r), "fixture": r.fixture} for r in report.results],
        "checks": [c.model_dump() for c in report.checks],
        "ran_at": report.ran_at.isoformat(),
        "stored_at": now.replace(microsecond=0).isoformat(),
    }


def recorded(
    detail: dict[str, Any],
    report: KnowledgeSourceWorkerQualification,
    *,
    profile_digest: str,
    done: bool,
    now: datetime,
) -> tuple[dict[str, Any], Status]:
    """The sync detail with the report a commit carried applied, and the commit answer's
    status: stored for the assigned digest on the turn's last commit; another digest's
    is not stored. Either counts as the turn's try, so the next turn does not ask again
    before RETRY_AFTER_S. A stored report whose run ran out of time extends the digest's
    run of such reports; any other report ends it."""
    if not done:
        return detail, "not_last_commit"
    stored = report.spec_digest == profile_digest
    tried: dict[str, Any] = {"digest": profile_digest, "at": now.replace(microsecond=0).isoformat()}
    if stored and _timed_out(report):
        tried["timed_out"] = _timed_out_runs(_tried(detail, profile_digest)) + 1
    after = {**detail, TRIED_KEY: tried}
    if not stored:
        return after, "other_digest"
    after[REPORT_KEY] = report_json(report, now=now)
    return after, "stored"


def spec_digest(src: KnowledgeSource) -> str:
    """The digest of the spec the source runs: its assigned profile's, a native kind's
    release digest, '' for any other source."""
    if is_worker_source(src):
        history = src.worker_history
        if history is None:
            return ""
        try:
            return assigned_config(history.config_json).profile_digest
        except AssignedSourceRefused:
            return ""
    return native_digest(src.kind) if src.kind in NATIVE_WORDS else ""


def _native(kind: str, digest: str) -> Capabilities:
    """A native kind's words under its release `digest`: proven by the release as
    `NATIVE_PROVEN` says, with no run time; a declared word without that proof is
    unproven, `no_release_proof`."""
    declared = NATIVE_WORDS.get(kind, frozenset())
    proven, partial = NATIVE_PROVEN.get(kind, frozenset()), PARTIAL_WORDS.get(kind, frozenset())
    states: dict[Word, WordState] = {}
    for word in WORDS:
        if word not in declared:
            states[word] = WordState(declared=False, proven=False, proven_at=None)
        elif word in proven:
            reason = "partial" if word in partial else ""
            states[word] = WordState(declared=True, proven=True, proven_at=None, reason=reason)
        else:
            states[word] = WordState(
                declared=True, proven=False, proven_at=None, reason="no_release_proof"
            )
    return Capabilities(MappingProxyType(states), digest)


def _pending(caps: Capabilities, claimed: Iterable[Word]) -> Capabilities:
    """`caps` with every claimed word unproven, `live_pending`: an offline report has not
    met the upstream."""
    pending = frozenset(claimed)
    states = {
        word: WordState(declared=True, proven=False, proven_at=None, reason="live_pending")
        if word in pending
        else state
        for word, state in caps.words.items()
    }
    return Capabilities(MappingProxyType(states), caps.spec_digest)


def _shown(caps: Capabilities) -> Capabilities:
    """`caps` without its reasons, for a reader who is no admin."""
    states = {
        word: WordState(state.declared, state.proven, state.proven_at)
        for word, state in caps.words.items()
    }
    return Capabilities(MappingProxyType(states), caps.spec_digest)


def capabilities_for(
    src: KnowledgeSource, detail: Mapping[str, Any], *, admin: bool
) -> Capabilities:
    """The source's words as its card shows them. A native kind's are the release's; a
    worker source's are those of the report its sync state holds, read fail closed: none
    or an unreadable one proves nothing, another digest's proves none of the words it
    claims, and an offline one none either. Without `admin` no reason is shown."""
    digest = spec_digest(src)
    if not is_worker_source(src):
        caps = _native(src.kind, digest)
    else:
        raw = detail.get(REPORT_KEY)
        report = parse_report(raw)
        if report is None:
            caps = capabilities_from((), None, digest, unreadable=raw is not None)
        else:
            claimed = [r.word for r in report.results if r.outcome != "not_claimed"]
            caps = capabilities_from(claimed, report, digest)
            if report.stage != "live" and digest and report.spec_digest == digest:
                caps = _pending(caps, claimed)
    return caps if admin else _shown(caps)
