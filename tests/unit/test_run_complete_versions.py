"""run.complete's `used_versions`: the version a client names beside each key of
`memories_used`.

A version follows its key through every filter of a close, so the row stores no
versions or exactly one for each stored key, and never one key's version beside
another. The field's name is one the argument check of a build without it has no
guess for, so that build serves the call and names the field in `ignored_args`.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError as ModelValidationError

from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.tasks.api.models_run import RunBeginInput, RunCompleteInput, RunGradeInput
from server.tasks.store import runs as runs_store
from server.transport.arg_check import closest_field
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_run_ledger import _run_row

# A memory version: the write time of its row in nanoseconds, above 2^53.
V = 1_765_432_100_123_456_789
LIVE = ("a", "b", "c")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    """The run handlers over a recording store that holds the run `r1` and the live
    memories `a`, `b` and `c`, with the usage events they write."""
    from server.memory import store as memory_repo
    from server.tasks.app import run as h

    events: list[dict[str, Any]] = []

    async def record(**kw: Any) -> None:
        events.append(kw)

    def live(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"mid": f"id-{k}", "memory_key": k} for k in params["keys"] if k in LIVE]

    ch = RecordingCH(strict=False)
    ch.on("FROM loom.agent_runs FINAL", [_run_row()])
    ch.on("memory_key IN {keys:Array(String)}", live)
    ch.install(monkeypatch, "server.tasks.app.run")
    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    return ch, events, h


def _complete(h: Any, **body: Any) -> Any:
    return asyncio.run(
        h.handle_run_complete(
            RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed", **body)
        )
    )


def _stored(ch: RecordingCH) -> tuple[list[str], list[int]]:
    """The keys and versions of the newest run row written."""
    row = ch.inserted("agent_runs")[-1]
    return row["memories_used"], row["used_versions"]


# ------------------------------------------------------------------ the wire field


def test_the_released_argument_check_has_no_guess_for_the_field() -> None:
    """A build without the field refuses an unknown argument of a writing op that is
    close to a field it knows, and serves one it has no guess for. A guess here is a
    refused close on that build."""
    known = sorted(f for f in RunCompleteInput.model_fields if f != "used_versions")

    assert closest_field("used_versions", known) is None
    # The check does guess: a name built on the keys' field reads as its misspelling.
    assert closest_field("memories_used_versions", known) == "memories_used"


@pytest.mark.parametrize(
    "version",
    [-1, 2**64, "-1", "1.0", "", " 1", "١٢٣", "1e3", 1.5],
    ids=["negative", "over_uint64", "signed_text", "decimal_point", "empty", "padded"]
    + ["non_ascii_digits", "exponent", "fraction"],
)
def test_a_version_is_an_integer_or_its_decimal_text(version: Any) -> None:
    def body(*versions: Any) -> RunCompleteInput:
        return RunCompleteInput(
            org="o",
            namespace="n",
            run_id="r1",
            status="completed",
            memories_used=["k"] * len(versions),
            used_versions=list(versions),
        )

    with pytest.raises(ModelValidationError) as refused:
        body(version)
    assert refused.value.errors()[0]["loc"][0] == "used_versions"
    # The text and the integer are one version, exact above 2^53 and up to the column's top.
    assert body(str(V)).used_versions == body(V).used_versions == [V]
    assert body("0", 2**64 - 1, str(2**64 - 1)).used_versions == [0, 2**64 - 1, 2**64 - 1]
    assert body().used_versions == []
    with pytest.raises(ModelValidationError):
        body(*[1] * 501)


# ------------------------------------------------------------------ the length check


def test_versions_of_another_length_than_the_keys_are_refused(env) -> None:
    ch, events, h = env
    _complete(h, memories_used=["a"], used_versions=[V])  # a write that does land
    assert len(ch.inserted("agent_runs")) == 1 and len(events) == 2

    for keys, versions in ((["a", "b"], [V]), (["a"], [V, V]), ([], [V])):
        with pytest.raises(ValidationError) as refused:
            _complete(h, memories_used=keys, used_versions=versions)
        assert (refused.value.status_code, refused.value.code) == (422, "VALIDATION_FAILED")
        assert str(refused.value) == (
            f"used_versions has {len(versions)} entries for {len(keys)} memories_used: "
            "send one version for each key, 0 for unknown"
        )

    # Nothing was written by a refused call: no row, no usage event.
    assert len(ch.inserted("agent_runs")) == 1 and len(events) == 2


def test_the_length_is_checked_after_the_run_was_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller the run's scope refuses, and one that names no run, is told the run is
    missing: the refusal of its report would say that the run exists."""
    from server.tasks.app import run as h

    RecordingCH(strict=False).install(monkeypatch, "server.tasks.app.run")

    with pytest.raises(NotFoundError):
        _complete(h, memories_used=["a", "b"], used_versions=[V])


# ---------------------------------------------- a version follows its key through a close


def test_an_unresolved_key_between_two_resolved_keys_keeps_each_version_with_its_key(env) -> None:
    ch, events, h = env

    out = _complete(h, memories_used=["a", "gone", "b"], used_versions=[V, V + 1, str(V + 2)])

    assert out.used_applied == 2
    # `gone` names no live memory: it leaves with its version, and `b` keeps its own.
    assert _stored(ch) == (["a", "b"], [V, V + 2])


def test_a_key_that_was_not_delivered_takes_its_version_with_it(env) -> None:
    ch, _, h = env

    out = _complete(
        h,
        memories_used=["a", "b", "c"],
        used_versions=[V, V + 1, V + 2],
        memories_delivered=["c", "a"],
    )

    assert out.undelivered == 1
    assert _stored(ch) == (["a", "c"], [V, V + 2])


def test_a_scope_that_does_not_resolve_stores_no_versions(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch, events, h = env

    def unresolved() -> Any:
        raise AuthInsufficientError("the token's scope names no user")

    monkeypatch.setattr(h, "request_scope", unresolved)
    body = RunCompleteInput(
        org="o",
        namespace="n",
        run_id="r1",
        status="completed",
        memories_used=["a", "b"],
        used_versions=[V, V + 1],
    )

    # The close a server path makes for a run: it lands, and credits nothing.
    asyncio.run(h._complete(ch, body, _run_row(), scope=WHOLE_NAMESPACE))

    assert _stored(ch) == ([], []) and events == []


def test_a_duplicate_key_keeps_its_first_version(env) -> None:
    ch, _, h = env

    _complete(h, memories_used=["a", " a ", "b", "a"], used_versions=[V, V + 1, V + 2, V + 3])

    assert _stored(ch) == (["a", "b"], [V, V + 2])


def test_a_report_of_only_unknown_versions_stores_none(env) -> None:
    ch, _, h = env

    _complete(h, memories_used=["a", "b"], used_versions=[0, "0"])
    assert _stored(ch) == (["a", "b"], [])
    # The one key that had a version did not resolve: no kept key has one.
    _complete(h, memories_used=["a", "gone"], used_versions=[0, V])
    assert _stored(ch) == (["a"], [])
    # One known version keeps the list whole: 0 stands for the key that named none.
    _complete(h, memories_used=["a", "b"], used_versions=[0, V])
    assert _stored(ch) == (["a", "b"], [0, V])
    # A report with no versions at all stores the keys alone.
    _complete(h, memories_used=["a", "b"])
    assert _stored(ch) == (["a", "b"], [])


# ------------------------------------------------------------ the other writers of the row


def test_a_begin_sent_again_and_a_curator_row_start_with_no_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.tasks.app import run as h

    ch = RecordingCH(strict=False)
    held = _run_row(status="completed", memories_used=["a"], used_versions=[V])
    ch.on("FROM loom.agent_runs FINAL", [held])
    ch.install(monkeypatch, "server.tasks.app.run")

    asyncio.run(
        h.handle_run_begin(
            RunBeginInput(org="o", namespace="n", agent="claude", run_id="r1", goal="again")
        )
    )
    asyncio.run(h.open_pass("o", "n", 1_800_000_000, {}))

    begun, opened = ch.inserted("agent_runs")
    assert (begun["memories_used"], begun["used_versions"]) == ([], [])
    assert (opened["memories_used"], opened["used_versions"]) == ([], [])
    assert set(begun) == set(runs_store.RUN_COLUMNS)


def test_a_grade_writes_the_versions_it_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import proposals
    from server.tasks.app import run as h

    async def no_policy(*_: Any, **__: Any) -> list[Any]:
        return []

    ch = RecordingCH(strict=False)
    held = _run_row(status="completed", memories_used=["a", "b"], used_versions=[V, 0])
    ch.on("FROM loom.agent_runs FINAL", [held])
    ch.install(monkeypatch, "server.tasks.app.run")
    monkeypatch.setattr(proposals, "apply_policy", no_policy)

    asyncio.run(
        h.handle_run_grade(RunGradeInput(org="o", namespace="n", run_id="r1", grade="pass"))
    )

    assert _stored(ch) == (["a", "b"], [V, 0])
    assert ch.inserted("agent_runs")[-1]["grade"] == "pass"


def test_a_row_read_without_the_column_still_closes_and_reads_no_versions(env) -> None:
    ch, _, h = env
    assert "used_versions" not in _run_row()  # as a replica behind the migration reads it

    _complete(h, memories_used=["a"])

    assert _stored(ch) == (["a"], [])
    assert h._row_to_model(_run_row(memories_used=["a"])).used_versions == []
    assert h._row_to_model(
        _run_row(memories_used=["a", "b"], used_versions=[V, 0])
    ).used_versions == [str(V), "0"]
