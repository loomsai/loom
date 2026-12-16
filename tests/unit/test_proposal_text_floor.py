"""A proposal's graded counts are of its current text: the floor statement and the count
statement on clickhouse-local against the real tables, the floors that reach the counts
of the listing and of the owner policy, and a key and its floor bound together."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import ch_params
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import proposals
from server.memory.domain.proposal_policy import ProposalPolicy
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_A, _B, _C = "a" * 64, "b" * 64, "c" * 64
# 2026-01-01 00:00:00 UTC, the minute every fixture time is in.
_EPOCH = 1767225600
_GRADED = "2026-01-02 03:04:05.000"


def _at(second: int) -> str:
    return f"2026-01-01 00:00:{second:02d}"


def _version(key: str, version: int, sha: str, second: int, user: str = "-") -> str:
    """One stored version of `key`, written at `second`, holding the text of `sha`."""
    return (
        f"('o', 'n', 'a', '{user}', '-', '{key}', {version}, '{sha}', '{_at(second)}', '{_at(0)}')"
    )


def _versions(*rows: str) -> str:
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, version, content_sha256, updated_at, created_at) VALUES " + ", ".join(rows)
    )


def _run(
    run_id: str, key: str, grade: str, second: int, *, ms: int = 0, graded: str = _GRADED
) -> str:
    """A graded run that relied on `key` and started at `second`."""
    return (
        f"('o', 'n', 'a', '-', '-', '{run_id}', 'completed', ['{key}'], '{grade}', "
        f"'{_at(second)}.{ms:03d}', '{graded}', 1)"
    )


def _runs(*rows: str) -> str:
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, user_id, session_id, run_id, "
        "status, memories_used, grade, started_at, graded_at, version) VALUES " + ", ".join(rows)
    )


def _pending(key: str, sha: str, user: str = "-") -> dict[str, Any]:
    """A pending row as the listing locates it: its identity and its stored hash."""
    return {
        "agent": "a",
        "user_id": user,
        "session_id": "-",
        "memory_key": key,
        "content_sha256": sha,
    }


async def _counts(
    versions: list[str], runs: list[str], current: str
) -> tuple[dict[str, int], proposals.GradedCounts]:
    """The floors and the graded counts of key `k`, whose pending row holds `current`,
    read by the two statements from a namespace of `versions` and `runs`."""
    # Not folded on insert: a version a retried insert repeats is stored twice, as it is
    # until a merge.
    ch = LocalCH(
        "SET optimize_on_insert = 0",
        ddl("memory_versions"),
        ddl("agent_runs"),
        _versions(*versions),
        _runs(*runs),
    )
    floors = await proposals.text_floors(ch, "o", "n", [_pending("k", current)])
    counts = await proposals.graded_counts(ch, "o", "n", ["k"], WHOLE_NAMESPACE, floors=floors)
    return floors, counts.get("k", proposals.GradedCounts())


@needs_clickhouse
async def test_a_run_started_while_the_key_held_other_text_is_set_aside() -> None:
    """Fails on a floor taken from the first text's write, which would count the run."""
    floors, counts = await _counts(
        [_version("k", 1, _A, 10), _version("k", 2, _B, 30)], [_run("r1", "k", "pass", 20)], _B
    )
    assert floors == {"k": _EPOCH + 30}
    assert counts == proposals.GradedCounts(passes=0, fails=0, last_graded_at="", set_aside=1)


@needs_clickhouse
async def test_a_pin_of_the_pending_row_sets_no_run_aside() -> None:
    """A later version with the same hash and a later write time. Fails on a floor taken
    from the newest write, which would discard the run of the text's first version."""
    floors, counts = await _counts(
        [_version("k", 1, _A, 10), _version("k", 2, _B, 30), _version("k", 3, _B, 50)],
        [_run("r1", "k", "pass", 40)],
        _B,
    )
    assert floors == {"k": _EPOCH + 30}
    assert counts == proposals.GradedCounts(passes=1, last_graded_at=_GRADED)


@needs_clickhouse
async def test_a_key_that_never_held_other_text_counts_every_run() -> None:
    """Fails when a key with one text gets a floor: a run that started before the stored
    history begins would be set aside."""
    floors, counts = await _counts(
        [_version("k", 1, _A, 30), _version("k", 2, _A, 50)], [_run("r1", "k", "fail", 5)], _A
    )
    assert floors == {}
    assert counts == proposals.GradedCounts(fails=1, last_graded_at=_GRADED)


@needs_clickhouse
async def test_text_a_then_b_then_a_counts_from_the_second_a() -> None:
    """Fails when a text that returns counts the runs of its earlier stay, or when the
    version an unmerged part repeats moves the floor."""
    floors, counts = await _counts(
        [
            _version("k", 1, _A, 10),
            _version("k", 2, _B, 20),
            _version("k", 3, _A, 30),
            _version("k", 3, _A, 30),
        ],
        [_run("r1", "k", "pass", 15), _run("r2", "k", "fail", 25), _run("r3", "k", "pass", 35)],
        _A,
    )
    assert floors == {"k": _EPOCH + 30}
    assert counts == proposals.GradedCounts(passes=1, last_graded_at=_GRADED, set_aside=2)


@needs_clickhouse
async def test_a_hundred_versions_of_one_text_count_from_its_first_write() -> None:
    """Fails when the history read stops before the oldest version of the present text:
    the floor would move to a later write and set aside runs that relied on this text."""
    kept = [_version("k", 2 + i, _A, 10 + i % 40) for i in range(100)]
    floors, counts = await _counts(
        [_version("k", 1, _B, 5), *kept],
        [_run("r1", "k", "pass", 7), _run("r2", "k", "pass", 10), _run("r3", "k", "pass", 12)],
        _A,
    )
    assert floors == {"k": _EPOCH + 10}
    assert counts == proposals.GradedCounts(passes=2, last_graded_at=_GRADED, set_aside=1)


@needs_clickhouse
async def test_a_history_without_the_current_hash_sets_every_run_so_far_aside() -> None:
    """The pending row holds text its history does not: the version is not published
    yet, or the row was written again after it was located. Fails when the run that
    started after the newest version the history holds counts: it may have relied on
    that version's text, not on the row's."""
    floors, counts = await _counts(
        [_version("k", 1, _A, 10), _version("k", 2, _B, 30)],
        [_run("r1", "k", "pass", 20), _run("r2", "k", "pass", 40)],
        _C,
    )
    # The present time, which is later than every fixture time.
    assert floors["k"] > _EPOCH + 40
    assert counts == proposals.GradedCounts(passes=0, fails=0, last_graded_at="", set_aside=2)


@needs_clickhouse
async def test_the_counts_statement_sets_aside_runs_before_the_floor() -> None:
    """A pass before the floor, a fail in the floor's second and a pass after. Fails on
    any count but 1 pass, 1 fail and 1 set aside, or on a `last_graded_at` taken from
    the run set aside, which was graded last."""
    ch = LocalCH(
        ddl("agent_runs"),
        _runs(
            _run("before", "k", "pass", 29, ms=999, graded="2026-01-09 00:00:00.000"),
            _run("within", "k", "fail", 30, ms=500, graded="2026-01-03 00:00:00.000"),
            _run("after", "k", "pass", 31, graded="2026-01-04 00:00:00.000"),
            # A key with no floor counts every run.
            _run("other", "plain", "fail", 1),
        ),
    )
    counts = await proposals.graded_counts(
        ch, "o", "n", ["k", "plain", "unused"], WHOLE_NAMESPACE, floors={"k": _EPOCH + 30}
    )
    assert counts == {
        "k": proposals.GradedCounts(
            passes=1, fails=1, last_graded_at="2026-01-04 00:00:00.000", set_aside=1
        ),
        "plain": proposals.GradedCounts(fails=1, last_graded_at=_GRADED),
    }


@needs_clickhouse
async def test_the_latest_floor_decides_for_a_key_several_pending_rows_hold() -> None:
    """Two users hold a pending row under one key, edited at different times. Fails when
    the earlier floor, or the floor of whichever row is read last, decides for the key."""
    ch = LocalCH(
        ddl("memory_versions"),
        _versions(
            _version("k", 1, _A, 10, "u1"),
            _version("k", 2, _B, 40, "u1"),
            _version("k", 1, _A, 10, "u2"),
            _version("k", 2, _C, 20, "u2"),
        ),
    )
    rows = [_pending("k", _B, "u1"), _pending("k", _C, "u2")]
    assert await proposals.text_floors(ch, "o", "n", rows) == {"k": _EPOCH + 40}
    assert await proposals.text_floors(ch, "o", "n", rows[::-1]) == {"k": _EPOCH + 40}
    # A row with no stored hash names no text: it is not read and has no floor.
    assert await proposals.text_floors(ch, "o", "n", [_pending("k", "0", "u1")]) == {}


async def test_the_floors_travel_as_pairs_across_slices() -> None:
    """Long keys that fill two slices. Fails when a key is bound in one parameter and its
    floor in another, so a key of the second slice is counted against the floor of a key
    of the first."""
    keys = [f"{i:04d}" + "k" * 400 for i in range(300)]
    assert not ch_params.fits(keys)
    floors = {key: 1000 + i for i, key in enumerate(keys) if i % 2}

    def _floors_back(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"key": key, "set_aside": floor} for key, floor in params["pairs"]]

    ch = RecordingCH().on("FROM loom.agent_runs FINAL", _floors_back)
    counts = await proposals.graded_counts(ch, "o", "n", keys, WHOLE_NAMESPACE, floors=floors)
    bound = [s.params["pairs"] for s in ch.statements("FROM loom.agent_runs FINAL")]
    assert len(bound) > 1 and all(ch_params.fits(part) for part in bound)
    assert all("{keys:" not in s.sql for s in ch.statements("FROM loom.agent_runs FINAL"))
    # Every key is bound once, beside its own floor, 0 for a key with none.
    assert [pair for part in bound for pair in part] == [(k, floors.get(k, 0)) for k in keys]
    assert {key: c.set_aside for key, c in counts.items()} == {k: floors.get(k, 0) for k in keys}


def _proposed(key: str, sha: str, n: int) -> str:
    return (
        f"('o', 'n', 'a', '-', '-', '00000000-0000-0000-0000-00000000000{n}', '{key}', "
        f"'a fact on trial', 'proposed', '{sha}', {n})"
    )


@needs_clickhouse
async def test_the_policy_rejection_reads_the_same_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two failed runs each for a proposal that was rewritten after them and for one that
    was not, under `reject_after_fails: 2`. Fails when the policy counts without the
    floors, or rejects the key whose fails all predate its current text."""
    decided: list[list[str]] = []

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy(mode="auto", reject_after_fails=2)

    async def _decide(_org: str, _ns: str, keys: list[str], decision: str, **_k: Any) -> Any:
        assert decision == "reject"
        decided.append(keys)
        return [proposals.DecideResult(key, True, "rejected") for key in keys]

    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals, "decide", _decide)
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        ddl("agent_runs"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, value, status, content_sha256, version) VALUES "
        + ", ".join([_proposed("edited", _B, 2), _proposed("steady", _A, 1)]),
        _versions(
            _version("edited", 1, _A, 10),
            _version("edited", 2, _B, 30),
            _version("steady", 1, _A, 10),
        ),
        _runs(
            _run("r1", "edited", "fail", 20),
            _run("r2", "edited", "fail", 25),
            _run("r3", "steady", "fail", 20),
            _run("r4", "steady", "fail", 25),
        ),
    )
    rejected = await proposals.apply_policy("o", "n", ["edited", "steady", "absent"], ch=ch)
    assert decided == [["steady"]]
    assert rejected == [
        ("steady", "reject", proposals.GradedCounts(fails=2, last_graded_at=_GRADED))
    ]


@needs_clickhouse
async def test_the_policy_judges_no_key_whose_pending_row_the_capped_read_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two proposals with two failed runs each under `reject_after_fails: 2`; the capped
    read of the pending rows answers one of them. Fails when the key it left out, whose
    fails all predate its current text, is counted with no floor and rejected."""
    import server.memory.store as memory_repo

    decided: list[list[str]] = []

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy(mode="auto", reject_after_fails=2)

    async def _decide(_org: str, _ns: str, keys: list[str], decision: str, **_k: Any) -> Any:
        decided.append(keys)
        return [proposals.DecideResult(key, True, "rejected") for key in keys]

    async def _one_head(_org: str, _ns: str, keys: list[str], **_k: Any) -> list[dict[str, Any]]:
        assert sorted(keys) == ["left_out", "read"]
        return [_pending("read", _A)]

    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals, "decide", _decide)
    monkeypatch.setattr(memory_repo, "pending_heads_by_keys", _one_head)
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        ddl("agent_runs"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, value, status, content_sha256, version) VALUES "
        + ", ".join([_proposed("left_out", _B, 2), _proposed("read", _A, 1)]),
        _versions(
            _version("left_out", 1, _A, 10),
            _version("left_out", 2, _B, 30),
            _version("read", 1, _A, 10),
        ),
        _runs(
            _run("r1", "left_out", "fail", 20),
            _run("r2", "left_out", "fail", 25),
            _run("r3", "read", "fail", 20),
            _run("r4", "read", "fail", 25),
        ),
    )
    rejected = await proposals.apply_policy("o", "n", ["left_out", "read"], ch=ch)
    assert decided == [["read"]]
    assert [key for key, _, _ in rejected] == ["read"]
