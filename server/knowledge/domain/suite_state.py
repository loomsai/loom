"""The rules of a regression suite's result sets: what a set must name, the state of a
memory key's content under its suite, and each case's change between the published
state and the candidate. Pure: the handlers in server/knowledge/app/suite_results.py
read and write.

A result set records, for one exact content of a memory key, the outcome of every case
of one suite revision with the candidate and, when sent, on the published state. The
state is derived from the newest set's counts on every read and is never stored. No
evidence is no verdict: a case that could not run, a case whose pinned evidence drifted
and an absent set read `missing`, never `satisfied`."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from server.core.errors import ValidationError

SetState = Literal["satisfied", "failed", "missing"]
State = Literal["satisfied", "failed", "missing", "outdated"]
Change = Literal["fixed", "regressed", "same", "unavailable", "no_baseline"]

# The pairs of a set's `config`: what a runner may name, and how much it may say.
_CONFIG_KEY = re.compile(r"[a-z0-9_]{1,32}")
_CONFIG_VALUE_MAX = 128  # not a setting: the wire model documents it
# Case ids a refusal names, so its message stays short.
_NAMED = 5


@dataclass(frozen=True)
class Counts:
    """Cases of one result set by their outcome with the candidate; a case whose pinned
    evidence drifted is counted in `drifted` alone."""

    passed: int
    failed: int
    unavailable: int
    drifted: int = 0


def counts_excluding(
    case_ids: Sequence[str], candidate: Sequence[str], drifted: Collection[str]
) -> Counts:
    """The counts of one set whose cases are `case_ids` with the outcomes `candidate`,
    each case of `drifted` counted only in `drifted`."""
    kept = [
        outcome
        for case_id, outcome in zip(case_ids, candidate, strict=True)
        if case_id not in drifted
    ]
    return Counts(
        kept.count("pass"),
        kept.count("fail"),
        kept.count("unavailable"),
        len(candidate) - len(kept),
    )


def deciding_counts(row: Mapping[str, Any], drifted: Collection[str]) -> Counts:
    """The counts of one stored set: its stored `passed`, `failed` and `unavailable`, or,
    when a case drifted, a recount of its `case_ids` and `candidate` with each case of
    `drifted` counted only in `drifted`. `results` and the checks both count a set with
    it, so the two agree."""
    if drifted:
        return counts_excluding(row["case_ids"], row["candidate"], drifted)
    return Counts(int(row["passed"]), int(row["failed"]), int(row["unavailable"]))


def set_state(of: Counts) -> SetState:
    """What one result set says about the content it ran. A drifted case is no evidence,
    as one that could not run: it never lets a set read `satisfied`."""
    if of.failed:
        return "failed"
    if of.unavailable or of.drifted:
        return "missing"
    return "satisfied"


def state(deciding: Counts | None, *, other_set: bool) -> State:
    """The state of a key's content under the suite that covers it. `deciding` is the
    counts of the newest set for this content at the suite's current revision, None
    when there is none; `other_set` says a set names the key under the suite with
    another content or another revision."""
    if deciding is None:
        return "outdated" if other_set else "missing"
    return set_state(deciding)


def change(baseline: str, candidate: str) -> Change:
    """How one case moved between the published state (`baseline`, '' when the runner
    sent none) and the candidate, inside one set. A side that could not run says
    nothing: it is never a fix or a regression."""
    if "unavailable" in (baseline, candidate):
        return "unavailable"
    if not baseline:
        return "no_baseline"
    if baseline == candidate:
        return "same"
    return "fixed" if candidate == "pass" else "regressed"


def check_config(config: Mapping[str, str]) -> None:
    """Refuse a `config` with no model, or with a key or value out of shape. The runner
    states its trial rule here; the server computes no rate over it."""
    for key, value in config.items():
        if not _CONFIG_KEY.fullmatch(key):
            raise ValidationError(
                f"`config` key {key[:64]!r}: a key is 1 to 32 lower-case letters, digits and `_`"
            )
        if len(value) > _CONFIG_VALUE_MAX:
            raise ValidationError(
                f"`config` value of {key!r} is longer than {_CONFIG_VALUE_MAX} characters"
            )
    if not config.get("model", "").strip():
        raise ValidationError("`config` needs a non-empty `model`: a result set names its model")


def check_case_ids(case_ids: Sequence[str]) -> None:
    """Refuse outcomes that name one case twice."""
    seen: set[str] = set()
    for case_id in case_ids:
        if case_id in seen:
            raise ValidationError(f"case {case_id!r}: `case_id` appears twice in `outcomes`")
        seen.add(case_id)


def check_complete(revision: int, head_ids: Sequence[str], case_ids: Sequence[str]) -> None:
    """Refuse outcomes that leave out a case of the revision or name one it does not
    hold, with the first ids of each. A case that could not run is sent as
    `unavailable`, so a stored set is complete and its counts alone give the state."""
    missing = sorted(set(head_ids) - set(case_ids))
    unknown = sorted(set(case_ids) - set(head_ids))
    named = [
        f"{label} {ids[:_NAMED]}"
        for label, ids in (("missing", missing), ("unknown", unknown))
        if ids
    ]
    if named:
        raise ValidationError(
            f"`outcomes` must name every case of revision {revision} exactly once: "
            + ", ".join(named)
        )
