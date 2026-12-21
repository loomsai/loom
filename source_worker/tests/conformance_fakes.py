"""The subjects of the conformance tests: each fixture pair under
`fixtures/conformance/<word>/<meets|breaks>/` holds the recording (`fixtures/`), the spec
under test (`spec.json`) and, for a `breaks` pair, the rule it breaks
(`expected_result.json`, read by the tests only).

A spec is a sitemap profile, qualified through `ServiceBackend.qualification_plan` and
the service's own `READERS` as the worker qualifies it, or a read mapping, read by
`MappedReader` over the recorded tools. A sitemap profile sets the longest delay between
requests, so a replay that waited for it would run past the test's deadline. The
identity reader and the live operations are scripted here: no reader of this build lists
people or runs an operation.

`fixtures/conformance_table/<meets|breaks>/` holds a `table` profile's pairs in the same
layout, recorded from the scripted table of `table_fakes`."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.conformance.fixtures import fixtures_digest
from loom_source_worker.conformance.harness import CapabilityResult, Stage, Subject, qualify
from loom_source_worker.conformance.spec import Conformance
from loom_source_worker.mapping import load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync_types import SourceReader
from site_fakes import BINDING

PAIRS = Path(__file__).parent / "fixtures" / "conformance"
TABLE_PAIRS = Path(__file__).parent / "fixtures" / "conformance_table"
RAN_AT = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


class ScriptedIdentities:
    """An identity reader that answers the lists it was given."""

    def __init__(self, listed: Mapping[str, Any]) -> None:
        self._users = list(listed["users"])
        self._groups = list(listed["groups"])
        self._memberships = [(user, group) for user, group in listed["memberships"]]

    async def users(self, *, deadline: float) -> list[str]:
        return list(self._users)

    async def groups(self, *, deadline: float) -> list[str]:
        return list(self._groups)

    async def memberships(self, *, deadline: float) -> list[tuple[str, str]]:
        return list(self._memberships)


class ScriptedOperation:
    """A live operation whose golden run calls one recorded tool, after `delay_s`."""

    def __init__(self, spec: Mapping[str, Any]) -> None:
        self._spec = spec

    @property
    def name(self) -> str:
        return str(self._spec["name"])

    @property
    def deadline_s(self) -> float:
        return float(self._spec["deadline_s"])

    @property
    def golden(self) -> Mapping[str, Any]:
        golden: Mapping[str, Any] = self._spec["golden"]
        return golden

    @property
    def result_schema(self) -> Mapping[str, Any] | None:
        schema: Mapping[str, Any] | None = self._spec.get("result_schema")
        return schema

    def binding_read_only(self) -> bool:
        return bool(self._spec.get("read_only", True))

    async def run(
        self, params: Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any:
        assert upstream is not None, "the tests run no operation live"
        await asyncio.sleep(float(self._spec["delay_s"]))
        result = await upstream.caller().call_tool(
            str(self._spec["tool"]), dict(params), deadline=deadline
        )
        return result.structured


def spec_of(pair: Path) -> dict[str, Any]:
    spec: dict[str, Any] = json.loads((pair / "spec.json").read_text())
    return spec


def block(
    pair: Path,
    *,
    fixtures: Path | None = None,
    sha256: str | None = None,
    words: list[str] | None = None,
) -> dict[str, Any]:
    """The `conformance` block of the pair's spec, naming `fixtures` (the pair's own by
    default) pinned at `sha256` (their digest by default)."""
    spec = spec_of(pair)
    directory = (fixtures or pair / "fixtures").resolve()
    return {
        "words": words or spec["words"],
        "fixtures": str(directory),
        "fixtures_sha256": sha256 or fixtures_digest(directory),
        "scopes": spec.get("scopes", []),
    }


def profile_document(
    pair: Path, *, password_file: Path | None = None, **changed: Any
) -> dict[str, Any]:
    """The pair's profile with its `conformance` block; a table profile reads its
    password from `password_file`."""
    profile = dict(spec_of(pair)["profile"])
    if password_file is not None:
        profile["password_file"] = str(password_file)
    return {**profile, "conformance": block(pair, **changed)}


async def _no_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
    raise AssertionError("this word's criterion reads through no reader")


def subject(pair: Path, backend: list[ServiceBackend] | None = None, **changed: Any) -> Subject:
    """The pair's spec as the harness qualifies it. A profile's backend is appended to
    `backend`, for the test to close."""
    spec = spec_of(pair)
    if "profile" in spec:
        profile = parse_profile(json.dumps(profile_document(pair, **changed)).encode())
        service = ServiceBackend([profile])
        if backend is not None:
            backend.append(service)
        plan = service.qualification_plan(
            dataclasses.replace(BINDING, profile_digest=profile.digest)
        )
        assert plan is not None
        return plan
    conformance = Conformance.model_validate_json(json.dumps(block(pair, **changed)))
    make_reader = _no_reader
    if "mapping" in spec:
        mapping = load(json.dumps(spec["mapping"]).encode())

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            assert upstream is not None, "the tests read no upstream live"
            caller = upstream.caller(faults)
            return MappedReader(mapping, caller, items=[], scope=upstream.scope or spec["scope"])

    identities = spec.get("identities")
    return Subject(
        spec_digest="a" * 64,
        conformance=conformance,
        make_reader=make_reader,
        credential_mode=spec.get("credential_mode", "none"),
        live_ops=tuple(ScriptedOperation(op) for op in spec.get("live_ops", ())),
        identities=None if identities is None else ScriptedIdentities(identities),
    )


async def qualified(subject: Subject, stage: Stage = "offline") -> CapabilityResult:
    deadline = asyncio.get_running_loop().time() + 60
    return await qualify(subject, stage=stage, deadline=deadline, now=lambda: RAN_AT)


def outcome(result: CapabilityResult, word: str) -> tuple[str, str]:
    """The word's outcome and reason."""
    (found,) = (r for r in result.results if r.word == word)
    return found.outcome, found.reason
