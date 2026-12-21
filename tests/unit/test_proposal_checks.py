"""`memory.proposals` lists, on each row it returns, the state of the regression suite
that covers the row's key for the row's stored content: read after `only` and `limit`,
in one statement when no listed key is covered, and otherwise one more for the pins of the
covering revisions and one for the counts, from the function and the deciding set
`knowledge.suites.results` answers with."""

from __future__ import annotations

import asyncio
import re
from dataclasses import astuple
from typing import Any

import pytest

from server.core import ch_params
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.app import suite_checks
from server.knowledge.store import suite_results as store
from server.memory.api.models_proposals import MemoryProposalsInput, MemoryProposalsOutput
from server.memory.app import proposals, proposals_ops
from server.memory.domain.proposal_policy import ProposalPolicy
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.proposal_history import no_text_history

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_SUITES = "FROM loom.knowledge_suites "
# The read of the pins a covering suite's revision holds: no case of these suites holds one.
_PINS = "AS pinned FROM loom.knowledge_suites"
_RESULTS = "FROM loom.knowledge_suite_results"
_PAIRS = "{pairs:Array(Tuple(UUID, UInt64))}"
_HASH, _OTHER_HASH = "a" * 64, "b" * 64
# The suite `billing` at revision 5, as `selections` reads it: one key and one prefix.
_BILLING = {
    "suite": "billing",
    "revision": 5,
    "required": 0,
    "memory_keys": ["billing/refunds"],
    "memory_key_prefixes": ["billing/plans/"],
}
_IDS = [f"00000000-0000-0000-0000-0000000000{i:02d}" for i in range(1, 7)]
_POLICY = ProposalPolicy(mode="auto", min_passes=2, max_fails=0, reject_after_fails=2)
_OWN_USER = ReadFilters(scope="own_user", user_id="u", session_id=None)
_NOT_READ = re.compile(r"\b(case_ids|case_kinds|cases|baseline|config|runner)\b")


def _located(n: int, key: str, *, sha: str = _HASH, sensitivity: str = "") -> dict[str, Any]:
    """A pending row as the locate statement answers it."""
    return {
        "memory_key": key,
        "mid": _IDS[n],
        "version": 1,
        "content_sha256": sha,
        "agent": "a",
        "actor": "human:alice",
        "memory_type": "lesson",
        "sensitivity": sensitivity,
        "tags": [],
        "created": "2026-01-01 00:00:00",
        "conflict_with": [],
    }


def _group(
    key: str,
    candidate: tuple[int, int, int],
    *,
    sha: str = _HASH,
    revision: int = 5,
    suite: str = "billing",
) -> dict[str, Any]:
    """One group as `newest_counts` answers it: its newest set's cases by outcome."""
    passed, failed, unavailable = candidate
    return {
        "memory_key": key,
        "suite": suite,
        "content_sha256": sha,
        "suite_revision": revision,
        "sets": 1,
        "passed": passed,
        "failed": failed,
        "unavailable": unavailable,
    }


def _previews(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The fetch's answer for every pair it names, with no text: a pair it does not
    answer is a row the listing reports as not read."""
    return [{"mid": mid, "version": version, "preview": ""} for mid, version in params["pairs"]]


def _ch(
    rows: list[dict[str, Any]],
    *,
    suites: Any = (_BILLING,),
    groups: Any = (),
) -> RecordingCH:
    """A client that holds the pending `rows`, the heads `suites` and the result `groups`
    (either may be a route that raises); the results route answers the groups of the keys
    it is asked for."""

    def _of_keys(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [g for g in groups if g["memory_key"] in params["keys"]]

    return (
        RecordingCH()
        # First: the results statement counts its sets, and the count route follows.
        .on(_RESULTS, groups if callable(groups) else _of_keys)
        .on(_PINS, [])
        .on(_SUITES, suites if callable(suites) else list(suites))
        # No two keys hold one text.
        .on("groupArraySorted", [])
        .on("count()", [{"n": len(rows)}])
        .on("FROM loom.memory FINAL", rows)
        .on(_PAIRS, _previews)
    )


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs the handler on `ch` under `scope`; `ready` names the keys the policy calls
    ready. The policy, the graded counts and the usage counters are answered in place of
    their statements, and `noted` collects the listing's degradations."""

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return _POLICY

    async def _no_usage(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals_ops, "_usage_counts", _no_usage)

    async def read(
        ch: RecordingCH,
        scope: ReadFilters = WHOLE_NAMESPACE,
        *,
        ready: tuple[str, ...] = (),
        noted: list[tuple[str, str]] | None = None,
        **asked: Any,
    ) -> MemoryProposalsOutput:
        async def _graded(*_a: Any, **_k: Any) -> dict[str, proposals.GradedCounts]:
            return dict.fromkeys(ready, proposals.GradedCounts(passes=2))

        def _note(op: str, effect: str, _reason: object) -> None:
            if noted is not None:
                noted.append((op, effect))

        monkeypatch.setattr(proposals, "graded_counts", _graded)

        no_text_history(monkeypatch)
        monkeypatch.setattr(proposals_ops.degradations, "partial", _note)
        monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
        monkeypatch.setattr(proposals_ops, "request_scope", lambda: scope)
        return await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", **asked)
        )

    return read


_FIVE = [_located(i, f"billing/plans/{name}") for i, name in enumerate("abcde")]


def _heads(ch: RecordingCH) -> list[Any]:
    """The statements that read the suites' heads, the pins read left out."""
    return [s for s in ch.statements(_SUITES) if _PINS not in s.sql]


def _states(out: MemoryProposalsOutput) -> dict[str, str | None]:
    return {p.memory_key: p.checks.state if p.checks else None for p in out.proposals}


async def test_the_listing_reads_checks_for_the_returned_rows_only(listing: Any) -> None:
    """Fails when keys beyond `limit`, or of rows `only` dropped, are sent to the
    results read."""
    ch = _ch(_FIVE, groups=[_group("billing/plans/b", (3, 0, 0))])
    out = await listing(ch, limit=2)
    [heads] = _heads(ch)
    [counts] = ch.statements(_RESULTS)
    assert counts.params["keys"] == ["billing/plans/a", "billing/plans/b"]
    for statement in (heads, counts):
        assert "org = {org:String} AND namespace = {ns:String}" in statement.sql
        assert (statement.params["org"], statement.params["ns"]) == ("o", "n")
    assert out.total == 5
    assert _states(out) == {"billing/plans/a": "missing", "billing/plans/b": "satisfied"}
    row = out.proposals[1].checks
    assert row is not None and row.model_dump() == {
        "suite": "billing",
        "revision": 5,
        "state": "satisfied",
        "passed": 3,
        "failed": 0,
        "unavailable": 0,
        "required": False,
        "drifted": 0,
    }

    # `only` drops rows before the page is cut: the read names what the answer keeps.
    ch = _ch(_FIVE)
    out = await listing(ch, ready=("billing/plans/c", "billing/plans/e"), only="ready", limit=1)
    [counts] = ch.statements(_RESULTS)
    assert counts.params["keys"] == ["billing/plans/c"]
    assert _states(out) == {"billing/plans/c": "missing"}

    # No pending row, or none the answer keeps: no suite table is read.
    for rows, asked in (([], {}), (_FIVE, {"only": "ready"})):
        ch = _ch(rows)
        assert (await listing(ch, **asked)).proposals == []
        assert ch.statements(_SUITES) == [] and ch.statements(_RESULTS) == []


async def test_count_only_reads_no_checks(listing: Any) -> None:
    """Fails when the count path reads a suite table."""
    ch = _ch(_FIVE)
    out = await listing(ch, count_only=True)
    assert out.total == 5 and out.proposals == []
    assert ch.statements(_SUITES) == [] and ch.statements(_RESULTS) == []


async def test_no_covering_suite_reads_one_statement(listing: Any) -> None:
    """Fails when results are read though no listed key is covered, or an uncovered row
    carries checks."""
    rows = [_located(0, "lesson_deploy"), _located(1, "billing/refunds-old")]
    for suites in ([_BILLING], []):
        ch = _ch(rows, suites=suites)
        out = await listing(ch)
        assert len(_heads(ch)) == 1 and ch.statements(_RESULTS) == []
        assert _states(out) == {"lesson_deploy": None, "billing/refunds-old": None}

    # One covered key beside an uncovered one: the results read names the covered key.
    ch = _ch([*rows, _located(2, "billing/refunds")])
    out = await listing(ch)
    [counts] = ch.statements(_RESULTS)
    assert counts.params["keys"] == ["billing/refunds"]
    assert _states(out) == {
        "lesson_deploy": None,
        "billing/refunds-old": None,
        "billing/refunds": "missing",
    }


async def test_the_listing_selects_no_case_ids_or_text(listing: Any) -> None:
    """Fails when a read of the listing selects `case_ids`, `baseline` or `cases`."""
    ch = _ch(_FIVE[:1], groups=[_group("billing/plans/a", (2, 1, 0))])
    await listing(ch)
    [heads] = _heads(ch)
    [counts] = ch.statements(_RESULTS)
    for statement in (heads, counts):
        assert _NOT_READ.search(statement.sql) is None, statement.sql
    assert "memory_keys, memory_key_prefixes" in heads.sql
    assert "argMax(candidate, " in counts.sql and "LIMIT {lim:UInt32}" in counts.sql
    # The pins read reads the case text inside the statement and answers a pinned case's
    # id and pins alone.
    [pins] = ch.statements(_PINS)
    assert pins.params["revisions"] == [("billing", 5)]
    selected = pins.sql.split(" FROM ")[0]
    assert "JSONExtractRaw(c, 'case_id')" in selected and "JSONExtractRaw(c, 'pins')" in selected
    assert not re.search(r"\b(prompt|expectation|withdrawn|origin)\b", pins.sql)


async def test_an_unreadable_checks_read_degrades_the_listing(listing: Any) -> None:
    """Fails when the listing errors, or serves a state it did not read."""

    def _down(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("suite tables unreadable")

    for broken in ({"suites": _down}, {"groups": _down}):
        noted: list[tuple[str, str]] = []
        out = await listing(_ch(_FIVE, **broken), noted=noted)
        assert noted == [("memory.proposals", "checks_unread")]
        assert out.total == 5 and len(out.proposals) == 5
        assert all(p.checks is None for p in out.proposals)
        # The rest of each row is the listing's own.
        assert [p.memory_key for p in out.proposals] == [r["memory_key"] for r in _FIVE]

    # A read that answers notes nothing.
    noted = []
    await listing(_ch(_FIVE), noted=noted)
    assert noted == []


async def test_a_high_row_lists_its_state_and_no_hash(listing: Any) -> None:
    """Fails when the state is dropped with the hash, or the hash is served."""
    rows = [
        _located(0, "billing/plans/a", sensitivity="high"),
        _located(1, "billing/plans/b", sha=_OTHER_HASH, sensitivity="high"),
    ]
    groups = [_group("billing/plans/a", (3, 0, 0)), _group("billing/plans/b", (3, 0, 0))]
    out = await listing(_ch(rows, groups=groups))
    assert [(p.memory_key, p.content_sha256, p.value_preview) for p in out.proposals] == [
        ("billing/plans/a", "", ""),
        ("billing/plans/b", "", ""),
    ]
    # Each state is of the row's stored hash: the second row's sets are for other content.
    assert _states(out) == {"billing/plans/a": "satisfied", "billing/plans/b": "outdated"}
    assert _HASH not in out.model_dump_json() and _OTHER_HASH not in out.model_dump_json()


async def test_two_proposals_of_one_key_each_read_their_own_state(listing: Any) -> None:
    """Fails when the state is read per key: the second proposal of a key would take the
    first one's."""
    rows = [_located(0, "billing/refunds"), _located(1, "billing/refunds", sha=_OTHER_HASH)]
    groups = [
        _group("billing/refunds", (3, 0, 0)),
        _group("billing/refunds", (2, 1, 0), sha=_OTHER_HASH),
        # Results under a suite that no longer covers the key decide nothing.
        _group("billing/refunds", (0, 3, 0), suite="retired"),
    ]
    ch = _ch(rows, groups=groups)
    out = await listing(ch)
    assert [(p.memory_id, p.checks.state, p.checks.failed) for p in out.proposals if p.checks] == [
        (_IDS[0], "satisfied", 0),
        (_IDS[1], "failed", 1),
    ]
    [counts] = ch.statements(_RESULTS)
    assert counts.params["keys"] == ["billing/refunds"]


async def test_a_scope_below_the_namespace_reads_no_checks(listing: Any) -> None:
    """Fails when a token narrowed to one user reads a suite table, whose rows name no
    user: a set for another user's content of the key would show in the caller's state."""
    ch = _ch(_FIVE[:2], groups=[_group("billing/plans/a", (3, 0, 0))])
    out = await listing(ch, _OWN_USER)
    assert ch.statements(_SUITES) == [] and ch.statements(_RESULTS) == []
    assert _states(out) == {"billing/plans/a": None, "billing/plans/b": None}


@pytest.mark.parametrize(
    ("groups", "state", "counts"),
    [
        ([], "missing", (0, 0, 0)),
        ([_group("k", (3, 0, 0))], "satisfied", (3, 0, 0)),
        ([_group("k", (2, 1, 0))], "failed", (2, 1, 0)),
        ([_group("k", (1, 1, 1))], "failed", (1, 1, 1)),
        ([_group("k", (2, 0, 1))], "missing", (2, 0, 1)),
        ([_group("k", (3, 0, 0), sha=_OTHER_HASH)], "outdated", (0, 0, 0)),
        ([_group("k", (3, 0, 0), revision=4)], "outdated", (0, 0, 0)),
        (
            [_group("k", (3, 0, 0)), _group("k", (0, 3, 0), sha=_OTHER_HASH)],
            "satisfied",
            (3, 0, 0),
        ),
    ],
)
def test_the_state_is_the_one_the_results_read_derives(
    groups: list[dict[str, Any]], state: str, counts: tuple[int, int, int]
) -> None:
    """Fails when `for_keys` derives a state `suite_state.state` would not from the
    deciding group and the presence of another."""
    suites = [{**_BILLING, "memory_keys": ["k"]}]
    ch = RecordingCH().on(_PINS, []).on(_SUITES, suites).on(_RESULTS, groups)
    out = asyncio.run(suite_checks.for_keys("o", "n", [("k", _HASH), ("free", _HASH)], ch=ch))
    # The key no suite covers has no entry.
    assert {content: astuple(c) for content, c in out.items()} == {
        ("k", _HASH): ("billing", 5, state, *counts, False, 0)
    }


async def test_long_keys_are_read_in_slices() -> None:
    """Fails when one statement binds every key of a page whose keys pass the field
    limit, or a slice's groups are lost."""
    keys = [f"billing/plans/{i:04d}" + "k" * 1000 for i in range(120)]
    assert not ch_params.fits(keys)
    ch = RecordingCH().on(_PINS, []).on(_SUITES, [_BILLING])
    ch.on(_RESULTS, lambda _sql, params: [_group(key, (3, 0, 0)) for key in params["keys"]])
    out = await suite_checks.for_keys("o", "n", [(key, _HASH) for key in keys], ch=ch)
    reads = ch.statements(_RESULTS)
    assert len(reads) > 1 and all(ch_params.fits(read.params["keys"]) for read in reads)
    assert sorted(key for read in reads for key in read.params["keys"]) == keys
    assert {state.state for state in out.values()} == {"satisfied"} and len(out) == len(keys)


async def test_a_read_past_the_group_bound_is_refused_not_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a slice with more groups than the statement's limit answers the groups
    it kept: the one that decides a state may be among those cut."""
    monkeypatch.setattr(store, "_MAX_GROUPS", 2)
    groups = [_group("k", (3, 0, 0), revision=revision) for revision in (1, 2, 3)]
    ch = RecordingCH().on(_RESULTS, lambda _sql, params: groups[: params["lim"]])
    with pytest.raises(RuntimeError, match="more than 2 groups"):
        await store.newest_counts("o", "n", ["k"], target_kind="memory", ch=ch)
    [read] = ch.statements(_RESULTS)
    assert read.params["lim"] == 3
    # At the bound the groups are answered whole.
    ch = RecordingCH().on(_RESULTS, groups[:2])
    assert await store.newest_counts("o", "n", ["k"], target_kind="memory", ch=ch) == groups[:2]


async def test_a_slice_past_the_group_bound_is_read_again_in_halves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when keys whose groups together pass one statement's bound are refused
    although each key's groups fit: a batch write of many covered keys would be refused
    on every retry. A key whose own groups pass the bound is still refused, by name."""
    monkeypatch.setattr(store, "_MAX_GROUPS", 2)
    keys = ["k1", "k2", "k3", "k4", "k5"]

    def _answer(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [_group(key, (3, 0, 0)) for key in params["keys"]][: params["lim"]]

    ch = RecordingCH().on(_RESULTS, _answer)
    rows = await store.newest_counts("o", "n", keys, target_kind="memory", ch=ch)
    assert [row["memory_key"] for row in rows] == keys
    assert [read.params["keys"] for read in ch.statements(_RESULTS)] == [
        keys,
        ["k1", "k2"],
        ["k3", "k4", "k5"],
        ["k3"],
        ["k4", "k5"],
    ]

    def _crowded(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        groups = [
            _group(key, (3, 0, 0), revision=revision)
            for key in params["keys"]
            for revision in ((1, 2, 3) if key == "k2" else (1,))
        ]
        return groups[: params["lim"]]

    ch = RecordingCH().on(_RESULTS, _crowded)
    with pytest.raises(store.GroupBoundError, match="more than 2 groups"):
        await store.newest_counts("o", "n", ["k1", "k2"], target_kind="memory", ch=ch)
    assert ch.statements(_RESULTS)[-1].params["keys"] == ["k2"]


# --- the statement, on clickhouse-local ------------------------------------------------


def _set(
    candidate: list[str],
    at: str,
    *,
    key: str = "billing/refunds",
    sha: str = _HASH,
    revision: int = 5,
    suite: str = "billing",
    namespace: str = "n",
) -> str:
    ids = ["card-number", "old-window", "refund-window"]
    # The columns a result set names; `target_kind` takes its default.
    return (
        "INSERT INTO loom.knowledge_suite_results (org, namespace, suite, memory_key, "
        "content_sha256, suite_revision, case_ids, candidate, baseline, config, runner, "
        "recorded_at) VALUES "
        f"('o', '{namespace}', '{suite}', '{key}', '{sha}', {revision}, {ids}, {candidate}, "
        f"['pass', '', 'fail'], {{'model': 'm-1'}}, 'runner', '{at}')"
    )


@needs_clickhouse
def test_the_counts_are_those_of_the_set_the_results_read_takes() -> None:
    """Fails when a group's counts are not its newest set's, when two sets recorded at
    one instant do not answer the worse, or when a group of another key or namespace is
    read. Each group is compared with `sets_for`, the read behind
    `knowledge.suites.results`."""
    at = "2026-10-22 09:30:00.000"
    sets = [
        # Retried until green: the newest set decides.
        _set(["fail", "pass", "pass"], "2026-10-22 09:00:00.000"),
        _set(["pass", "pass", "pass"], "2026-10-22 09:20:00.000"),
        # One instant: the failing set before the one with a case that could not run.
        _set(["pass", "pass", "pass"], at, sha=_OTHER_HASH),
        _set(["pass", "unavailable", "pass"], at, sha=_OTHER_HASH),
        _set(["pass", "pass", "fail"], at, sha=_OTHER_HASH),
        _set(["pass", "unavailable", "pass"], at, revision=4),
        _set(["pass", "pass", "pass"], at, key="billing/plans/pro"),
        # Not asked for: another key and another namespace.
        _set(["fail", "fail", "fail"], at, key="billing/vat"),
        _set(["fail", "fail", "fail"], at, namespace="other"),
    ]
    local = LocalCH(ddl("knowledge_suite_results"), *sets)
    keys = ["billing/refunds", "billing/plans/pro", "billing/none"]
    rows = asyncio.run(store.newest_counts("o", "n", keys, target_kind="memory", ch=local))
    read = {
        (r["memory_key"], r["content_sha256"], int(r["suite_revision"])): tuple(
            int(r[column]) for column in ("sets", "passed", "failed", "unavailable")
        )
        for r in rows
    }
    assert {r["suite"] for r in rows} == {"billing"}
    assert read == {
        ("billing/refunds", _HASH, 5): (2, 3, 0, 0),
        ("billing/refunds", _OTHER_HASH, 5): (3, 2, 1, 0),
        ("billing/refunds", _HASH, 4): (1, 2, 0, 1),
        ("billing/plans/pro", _HASH, 5): (1, 3, 0, 0),
    }
    for (key, sha, revision), counts in read.items():
        deciding, _ = asyncio.run(
            store.sets_for("o", "n", key, "billing", sha, revision, target_kind="memory", ch=local)
        )
        assert deciding is not None
        assert counts == tuple(
            int(deciding[column]) for column in ("sets", "passed", "failed", "unavailable")
        )
