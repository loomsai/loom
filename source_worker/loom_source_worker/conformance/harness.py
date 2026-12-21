"""The conformance harness: each word a spec claims runs its criterion on the spec's
recorded fixtures (`criteria`), and with stage `live` a word proven there runs its live
check against the upstream itself. The report names each word once, never upstream
text: a reason is a code.

A word the spec does not claim is `not_claimed`. Without fixtures every claimed word
fails `no_fixtures`; fixtures that cannot be read fail it `fixtures_<rule>`. A word with
no criterion fails `no_criterion`, a criterion that raises fails its own word alone
(`harness_error`), and a word whose time ran out fails `deadline`.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from ..sync_types import ReaderError, SourceReader
from . import criteria
from .fake_upstream import Faults, FixtureMiss, Recorded
from .fixtures import FixtureRefused, FixtureSet, load_fixtures
from .spec import WORDS, Conformance, Word

QUALIFY_BUDGET_S: Final = 300  # not a setting: one qualification's bound inside a turn
REASON_MAX: Final = 64  # not a setting: the commit op's bound on a reason
FIXTURE_NAME_MAX: Final = 128  # not a setting: the commit op's bound on a fixture name
VERSION_MAX: Final = 64  # not a setting: the commit op's bound on an API version
Stage = Literal["offline", "live"]
Outcome = Literal["proven", "failed", "not_claimed"]
_NOT_REASON = re.compile(r"[^a-z0-9_:.-]")
_NOT_FIXTURE = re.compile(r"[^A-Za-z0-9_./-]")
_NOT_VERSION = re.compile(r"[^A-Za-z0-9._:-]")


class ReaderFactory(Protocol):
    async def __call__(self, upstream: Recorded | None, faults: Faults) -> SourceReader:
        """A fresh reader of the spec over `upstream`; None: the live upstream."""
        ...


class LiveOperation(Protocol):
    """A named read the spec runs live; its golden run's parameters are recorded."""

    @property
    def name(self) -> str: ...

    @property
    def deadline_s(self) -> float: ...

    @property
    def golden(self) -> Mapping[str, Any]: ...

    @property
    def result_schema(self) -> Mapping[str, Any] | None: ...

    def binding_read_only(self) -> bool: ...

    async def run(
        self, params: Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any: ...


class IdentityReader(Protocol):
    """The people, groups and memberships an upstream lists."""

    async def users(self, *, deadline: float) -> list[str]: ...

    async def groups(self, *, deadline: float) -> list[str]: ...

    async def memberships(self, *, deadline: float) -> list[tuple[str, str]]: ...


async def _holds_nothing() -> None:
    """`Subject.aclose` for a subject whose readers hold nothing to close."""


@dataclass(frozen=True, slots=True)
class Subject:
    """What is qualified: a spec, by its digest, and how to read through it. `aclose`
    closes what the readers `make_reader` built hold, once `qualify` is done with them."""

    spec_digest: str
    conformance: Conformance
    make_reader: ReaderFactory
    credential_mode: Literal["service", "connected", "none"]
    live_ops: tuple[LiveOperation, ...] = ()
    identities: IdentityReader | None = None
    api_version: str = ""
    aclose: Callable[[], Awaitable[None]] = _holds_nothing


@dataclass(frozen=True, slots=True)
class WordResult:
    word: Word
    outcome: Outcome
    reason: str = ""  # a code, never upstream text
    fixture: str = ""  # the fixture directory's name


@dataclass(frozen=True, slots=True)
class CheckResult:
    """A check the report carries beside the words, which proves no word."""

    name: Literal["mcp_conformance"]
    outcome: Literal["passed", "failed", "not_run"]
    reason: str = ""


@dataclass(frozen=True, slots=True)
class CapabilityResult:
    spec_digest: str
    stage: Stage
    api_version: str
    results: tuple[WordResult, ...]
    checks: tuple[CheckResult, ...]
    ran_at: datetime

    def declared_proven(self) -> bool:
        """Whether every claimed word is proven."""
        return all(r.outcome == "proven" for r in self.results if r.outcome != "not_claimed")

    def wire(self) -> dict[str, Any]:
        """The commit's `qualification`, every value within the op's bounds."""
        return {
            "spec_digest": self.spec_digest,
            "stage": self.stage,
            "api_version": _bounded(_NOT_VERSION, self.api_version, VERSION_MAX),
            "results": [
                {
                    "word": r.word,
                    "outcome": r.outcome,
                    "reason": _bounded(_NOT_REASON, r.reason, REASON_MAX),
                    "fixture": _bounded(_NOT_FIXTURE, r.fixture, FIXTURE_NAME_MAX),
                }
                for r in self.results
            ],
            "checks": [
                {
                    "name": c.name,
                    "outcome": c.outcome,
                    "reason": _bounded(_NOT_REASON, c.reason, REASON_MAX),
                }
                for c in self.checks
            ],
            "ran_at": self.ran_at.isoformat(),
        }


def _bounded(outside: re.Pattern[str], text: str, most: int) -> str:
    return outside.sub("_", text)[:most]


async def _judged(
    word: Word,
    subject: Subject,
    fixtures: FixtureSet,
    *,
    stage: Stage,
    deadline: float,
) -> WordResult:
    criterion = criteria.CRITERIA.get(word)
    if criterion is None:
        return WordResult(word, "failed", "no_criterion", fixtures.name)
    bench = criteria.Bench(subject, fixtures, deadline)
    reason = await _checked(criterion.offline, bench)
    if not reason and stage == "live" and criterion.live is not None:
        live = await _checked(criterion.live, bench)
        reason = f"live:{live}" if live else ""
    return WordResult(word, "failed" if reason else "proven", reason, fixtures.name)


async def _checked(check: criteria.Check, bench: criteria.Bench) -> str:
    """The check's failed rule, '' when it holds; a request the fixtures did not record
    fails it whatever the reader made of the miss."""
    missed = bench.fixtures.misses()
    try:
        async with asyncio.timeout_at(bench.deadline):
            reason = await check(bench)
    except TimeoutError:
        reason = "deadline"
    except FixtureMiss:
        reason = "fixture_miss"
    except criteria.NoEvidence:
        reason = "no_fixtures"
    except criteria.TooManyPages:
        reason = "too_many_pages"
    except ReaderError as e:
        reason = f"reader:{e.code}"
    except Exception:  # noqa: BLE001 — a criterion that fails costs only its own word
        reason = "harness_error"
    return "fixture_miss" if bench.fixtures.misses() != missed else reason


async def run(
    subject: Subject,
    fixtures: FixtureSet | None,
    *,
    stage: Stage,
    deadline: float,
    now: Callable[[], datetime],
) -> CapabilityResult:
    """Each claimed word runs its criterion on `fixtures`; with stage `live`, a word
    proven there then runs its live check, and a live failure fails it `live:<rule>`.
    `deadline` is on the running loop's clock."""
    claimed = frozenset(subject.conformance.words)
    results: list[WordResult] = []
    for word in WORDS:
        if word not in claimed:
            results.append(WordResult(word, "not_claimed"))
        elif fixtures is None:
            results.append(WordResult(word, "failed", "no_fixtures"))
        else:
            results.append(await _judged(word, subject, fixtures, stage=stage, deadline=deadline))
    return CapabilityResult(
        subject.spec_digest, stage, subject.api_version, tuple(results), (), now()
    )


def failed(
    subject: Subject, reason: str, *, stage: Stage, now: Callable[[], datetime]
) -> CapabilityResult:
    """Every claimed word failed with `reason`: the report of a qualification that could
    not run."""
    claimed = frozenset(subject.conformance.words)
    results = tuple(
        WordResult(word, "failed", reason) if word in claimed else WordResult(word, "not_claimed")
        for word in WORDS
    )
    return CapabilityResult(subject.spec_digest, stage, subject.api_version, results, (), now())


async def qualified(
    subject: Subject, *, stage: Stage, deadline: float, now: Callable[[], datetime]
) -> tuple[CapabilityResult, FixtureSet | None]:
    """`run` on the fixtures the subject's block names, read only when their digest is
    the one it pins, and those fixtures; fixtures that cannot be read fail every claimed
    word `fixtures_<rule>` and are None. The caller closes the subject's readers."""
    block = subject.conformance
    if block.fixtures is None or block.fixtures_sha256 is None:
        return await run(subject, None, stage=stage, deadline=deadline, now=now), None
    try:
        fixtures = await asyncio.to_thread(
            load_fixtures, Path(block.fixtures), sha256=block.fixtures_sha256
        )
    except FixtureRefused as e:
        return failed(subject, f"fixtures_{e.rule}", stage=stage, now=now), None
    return await run(subject, fixtures, stage=stage, deadline=deadline, now=now), fixtures


async def qualify(
    subject: Subject, *, stage: Stage, deadline: float, now: Callable[[], datetime]
) -> CapabilityResult:
    """`qualified`'s report. The subject's readers are closed before it returns."""
    try:
        result, _fixtures = await qualified(subject, stage=stage, deadline=deadline, now=now)
        return result
    finally:
        await subject.aclose()
