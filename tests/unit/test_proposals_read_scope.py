"""`memory.proposals` under a read scope below the namespace, on clickhouse-local against
the real tables: it names no contradicting row and counts no graded run outside the scope,
and the namespace's policy still judges a proposal on every run."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_proposals import MemoryProposal, MemoryProposalsInput
from server.memory.app import proposals, proposals_ops
from server.memory.domain.proposal_policy import ProposalPolicy
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_TRIAL, _MINE, _OTHER_SESSION, _THEIRS, _SHARED = (
    f"00000000-0000-0000-0000-00000000000{i}" for i in "abcde"
)
_OWN_USER = ReadFilters(scope="own_user", user_id="u", session_id=None)
_OWN_SESSION = ReadFilters(scope="own_session", user_id="u", session_id="s1")
_GRADED = "2026-01-02 03:04:05.000"


def _fact(mid: str, key: str, user: str, session: str) -> str:
    return f"('o', 'n', 'a', '{user}', '{session}', '{mid}', '{key}', 'a fact', 'active', [], 1)"


# The proposal of user `u` in session `s1` recorded a contradiction with each fact.
_MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
    "memory_key, value, status, conflict_with, version) VALUES "
    f"('o', 'n', 'a', 'u', 's1', '{_TRIAL}', 'trial', 'a fact on trial', 'proposed', "
    f"{[_MINE, _OTHER_SESSION, _THEIRS, _SHARED]}, 1), "
    + ", ".join(
        [
            _fact(_MINE, "mine", "u", "s1"),
            _fact(_OTHER_SESSION, "other_session", "u", "s2"),
            _fact(_THEIRS, "theirs", "v", "s1"),
            _fact(_SHARED, "shared", "-", "-"),
        ]
    )
)


def _run(run_id: str, user: str, session: str, grade: str) -> str:
    return (
        f"('o', 'n', 'a', '{user}', '{session}', '{run_id}', 'completed', ['trial'], "
        f"'{grade}', '{_GRADED}', 1)"
    )


def _runs(*rows: str) -> str:
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, user_id, session_id, run_id, "
        "status, memories_used, grade, graded_at, version) VALUES " + ", ".join(rows)
    )


# One pass in the caller's session, one in the caller's other session, and two fails
# by runs outside the scope of user `u`: another user's and one of no user.
_RUNS = _runs(
    _run("r1", "u", "s1", "pass"),
    _run("r2", "u", "s2", "pass"),
    _run("r3", "v", "s1", "fail"),
    _run("r4", "-", "-", "fail"),
)


@pytest.fixture
def trial(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handler's answer for the one proposal under `scope`, read from the real
    statements; the policy and the usage counters beside them are answered empty."""

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy()

    async def _empty(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    # The namespace holds no regression suite: no proposal lists checks.
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        ddl("agent_runs"),
        ddl("knowledge_suites"),
        _MEMORY,
        _RUNS,
    )
    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals_ops, "_usage_counts", _empty)
    monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)

    async def read(scope: ReadFilters) -> MemoryProposal:
        monkeypatch.setattr(proposals_ops, "request_scope", lambda: scope)
        out = await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n")
        )
        [proposal] = out.proposals
        assert proposal.memory_key == "trial"
        return proposal

    return read


async def test_a_contradiction_outside_a_narrowed_scope_is_not_named(trial: Any) -> None:
    # Another user's row and a row of no user are outside the scope of user `u`.
    assert (await trial(_OWN_USER)).conflict_with == [_MINE, _OTHER_SESSION]
    # Under `own_session` the caller's own row in another session is outside it too.
    assert (await trial(_OWN_SESSION)).conflict_with == [_MINE]


async def test_a_whole_namespace_reader_sees_every_recorded_contradiction(trial: Any) -> None:
    assert (await trial(WHOLE_NAMESPACE)).conflict_with == [
        _MINE,
        _OTHER_SESSION,
        _THEIRS,
        _SHARED,
    ]


async def test_graded_runs_outside_a_narrowed_scope_are_not_counted(trial: Any) -> None:
    def counted(p: MemoryProposal) -> tuple[int, int, str]:
        return p.graded_passes, p.graded_fails, p.ready

    # The two fails are outside the scope, so the caller's two passes read as `accept`.
    assert counted(await trial(_OWN_USER)) == (2, 0, "accept")
    # One pass is in the caller's other session: one short of the default `min_passes`.
    assert counted(await trial(_OWN_SESSION)) == (1, 0, "")
    # Control: the same runs, read by the whole namespace, hold the proposal back.
    assert counted(await trial(WHOLE_NAMESPACE)) == (2, 2, "")


async def test_the_policy_counts_the_whole_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two users' runs each failed the proposal once. `reject_after_fails=2` rejects it,
    also from a grading request bound to one of the two users."""

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy(mode="auto", reject_after_fails=2)

    async def _decide(_org: str, _ns: str, keys: list[str], decision: str, **_k: Any) -> Any:
        assert decision == "reject"
        return [proposals.DecideResult(key, True, "rejected") for key in keys]

    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals, "decide", _decide)
    # The policy reads the pending row of the key, which it judges, and its history: the
    # key never held other text, so every run counts.
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        ddl("agent_runs"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, value, status, content_sha256, version) VALUES ('o', 'n', 'a', '-', '-', "
        f"'00000000-0000-0000-0000-000000000001', 'trial', 'a fact', 'proposed', '{'a' * 64}', 1)",
        _runs(_run("r1", "u", "s1", "fail"), _run("r2", "v", "s1", "fail")),
    )
    with acting_as(principal("admin", org="o", namespaces=("n",), read_user_id="u")):
        assert request_scope() == _OWN_USER
        decided = await proposals.apply_policy("o", "n", ["trial"], ch=ch)
    assert decided == [
        ("trial", "reject", proposals.GradedCounts(passes=0, fails=2, last_graded_at=_GRADED))
    ]
