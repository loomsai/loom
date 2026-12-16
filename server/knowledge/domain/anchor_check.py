"""The anchor worker's gate, its per-repository pass detail and a repository's check state.

The gate decides whether a pass may follow a trunk to its indexed head: only once the
repository documents of the fetch that brought the head are written (or documents are
off), so a fetch that fixes a section and changes its code never marks it. The pass
detail is the JSON a repository's `doc_anchors_pass` state row carries; the check state
is what a reader is told about a repository's marks.

Pure: no I/O.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import ClassVar, Literal

from server.code.domain.index.state import StateEntry
from server.knowledge.domain.marks import iso, parsed_at

log = logging.getLogger(__name__)

CURSOR_NS = "code_doc_anchors"  # the state namespace of the anchor worker's cursors
LINKS_CURSOR = "links"  # the state key of the links leg's cursor, every org's
CHECKED_MARK = "doc_anchors_checked"  # the state key of the commit a trunk's anchors are checked at
PASS_KEY = "doc_anchors_pass"  # the state key of a trunk's last pass: value outcome, detail JSON
# how long the documents clause may hold the gate before it is forced
FETCH_TRAIL_S = 600  # not a setting: the lag check's grace adds it (`anchor_lag.behind`)
# how long a repository's checked commit may trail its indexed head before it reads `behind`
BEHIND_AFTER_S = 1_800  # not a setting: what `behind` means to a reader, on every deployment
FAILING_AFTER = 2  # consecutive failed passes before a repository reads `failing`


@dataclass(frozen=True)
class Gate:
    advance: bool
    forced: bool = False
    waiting: Literal["", "documents"] = ""
    blocked_since: datetime | None = None  # what the gate cursor keeps (None clears it)

    @property
    def word(self) -> Literal["", "documents", "forced"]:
        return "forced" if self.forced else self.waiting


def gate(
    *,
    head: str,
    checked: str,
    documents_on: bool,
    documents_head: str,
    documents_reach_head: bool,
    blocked_since: datetime | None,
    now: datetime,
) -> Gate:
    """Advance to `head` when documents are off, or the documents leg wrote `head` or a
    commit after it. Otherwise wait, unless the clause has blocked for FETCH_TRAIL_S:
    then advance, forced."""
    if not head or head == checked:
        return Gate(advance=False)
    if not documents_on or documents_head == head or documents_reach_head:
        return Gate(advance=True)
    since = blocked_since or now
    if (now - since).total_seconds() >= FETCH_TRAIL_S:
        return Gate(advance=True, forced=True)
    return Gate(advance=False, waiting="documents", blocked_since=since)


Outcome = Literal["", "ok", "waiting", "skipped", "failed"]


@dataclass(frozen=True)
class PassDetail:
    """The `detail` JSON of a repository's `doc_anchors_pass` state row; its value is the
    outcome."""

    at: str = ""  # ISO 8601 UTC, when the pass finished the repository
    outcome: Outcome = ""
    error: str = ""  # failed: the error as `caller_text` shows it, first 500 characters
    skipped_reason: str = ""  # skipped: why (no git mirror on this host)
    failures: int = 0  # consecutive failed passes
    head: str = ""  # the indexed head the pass saw
    checked: str = ""  # the checked commit after it
    behind_since: str = ""  # first pass that saw head != checked; '' when equal
    gate: Literal["", "documents", "forced"] = ""
    rechecked: int = 0
    raised: int = 0
    returned: int = 0
    baselined: int = 0
    baselined_at_head: int = 0  # baselines taken at the head: their commit left the mirror
    resolved: int = 0
    expired: int = 0
    busy: int = 0
    doc_only: int = 0  # changed moves whose docstring-blind print was equal (no part)
    member_only: int = 0  # container moves whose own print was equal (no part)
    anchored: bool = False  # the trunk holds a live anchor
    scanned_until_ns: int = 0  # the dirty probe's watermark
    backlog: bool = False  # baselines or catch-up the repository's slice did not finish
    fingerprint_version: str = ""  # the fingerprint rules the baselines used
    body_marks: str = ""  # the option the open marks' stored flags follow; '' the default
    pending_swept_at: str = ""  # last expiry of automatic pending names

    EMPTY: ClassVar[PassDetail]

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | None) -> PassDetail:
        """The detail `to_json` stored. A key this build does not know, or of another type,
        is left out: another build may have written it. ValueError when `raw` is not a
        JSON object."""
        empty = asdict(cls.EMPTY)
        held = json.loads(raw or "{}")
        if not isinstance(held, dict):
            raise ValueError(f"a pass detail is a JSON object, not {type(held).__name__}")
        return cls(
            **{k: v for k, v in held.items() if k in empty and isinstance(v, type(empty[k]))}
        )

    def failed(self, error: str, *, at: datetime) -> PassDetail:
        return replace(
            self,
            outcome="failed",
            error=error[:500],
            skipped_reason="",
            failures=self.failures + 1,
            at=iso(at),
        )

    def differs_beyond_at(self, other: PassDetail) -> bool:
        """Whether the two differ in a field other than `at`: only then is it written."""
        return replace(self, at="") != replace(other, at="")


PassDetail.EMPTY = PassDetail()


def pass_details[K](entries: Mapping[K, StateEntry]) -> dict[K, PassDetail]:
    """The pass detail of each `PASS_KEY` entry. One that does not decode is logged and
    left out: its repository reads as one with no detail until a pass writes it again,
    and one bad row never fails a pass, `workers.status` or a health read."""
    details: dict[K, PassDetail] = {}
    for key, e in entries.items():
        try:
            details[key] = PassDetail.from_json(e.get("detail"))
        except ValueError as err:
            log.warning("document anchors: the pass detail of %s does not decode: %s", key, err)
    return details


CheckStateName = Literal["checked", "behind", "failing", "backfilling", "not_checked"]
NotCheckedReason = Literal["", "no_mirror", "worker_off", "not_indexed", "unknown"]


@dataclass(frozen=True)
class CheckState:
    """What a reader is told of a repository's marks: whether the anchor worker followed
    its trunk to the indexed head, and if not, why."""

    repo_id: str
    code_namespace: str
    state: CheckStateName
    reason: NotCheckedReason = ""
    checked_commit: str = ""
    indexed_head: str = ""
    lag_s: int = 0
    error: str = ""
    checked_at: datetime | None = None  # the last pass over the repository
    documents_off: bool = False
    anchored: bool = False  # the trunk holds a live anchor


def check_state(
    *,
    repo_id: str,
    cns: str,
    worker_on: bool,
    indexed_head: str,
    checked: str,
    detail: PassDetail,
    reconciled_once: bool,
    anchored: bool,
    documents_on: bool,
    now: datetime,
) -> CheckState:
    """A repository's check state, the first rule that applies: worker off; unknown or not
    indexed; nothing anchored (checked); no mirror; failing; backfilling; behind; else
    checked with its lag."""
    base = CheckState(
        repo_id=repo_id,
        code_namespace=cns,
        state="not_checked",
        checked_commit=checked,
        indexed_head=indexed_head,
        checked_at=_parsed(detail.at),
        documents_off=not documents_on,
        anchored=anchored,
    )
    if not worker_on:
        return replace(base, reason="worker_off")
    if not cns:
        return replace(base, reason="unknown")
    if not indexed_head:
        return replace(base, reason="not_indexed")
    if not anchored:
        return replace(base, state="checked", checked_commit=indexed_head)
    if detail.outcome == "skipped":
        return replace(base, reason="no_mirror")
    if detail.outcome == "failed" and detail.failures >= FAILING_AFTER:
        return replace(base, state="failing", error=detail.error)
    if not reconciled_once or not checked:
        return replace(base, state="backfilling")
    since = _parsed(detail.behind_since)
    lag = int((now - since).total_seconds()) if since is not None else 0
    if checked != indexed_head and lag > BEHIND_AFTER_S:
        return replace(base, state="behind", lag_s=lag)
    return replace(base, state="checked", lag_s=max(lag, 0))


def _parsed(text: str) -> datetime | None:
    """An `iso` time as naive UTC; None for no time, or a text that is none."""
    if not text:
        return None
    try:
        return parsed_at(text)
    except ValueError:
        return None
