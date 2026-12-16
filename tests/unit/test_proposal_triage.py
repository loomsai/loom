"""`memory.proposals` as a triage read, on clickhouse-local against the real table: it
names who proposed each row, lists named keys only on request, stays inside the caller's
read scope, and serves no hash for a `high` row."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError as ModelError

from server.core import ch_params, errors
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_proposals import MemoryProposalsInput, MemoryProposalsOutput
from server.memory.app import proposals, proposals_ops
from server.memory.domain.proposal_policy import ProposalPolicy
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.proposal_history import no_text_history

_A, _B, _C, _D = (f"00000000-0000-0000-0000-00000000000{i}" for i in "abcd")
_HASH = "ab" * 32
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_id, memory_key, value, status, "
    "sensitivity, actor, content_sha256, version"
)


def _row(
    mid: str,
    key: str,
    *,
    status: str = "proposed",
    user: str = "-",
    actor: str = "human:alice",
    sensitivity: str = "",
) -> str:
    return (
        f"('o', 'n', 'a', '{user}', '-', '{mid}', '{key}', 'text of {key}', '{status}', "
        f"'{sensitivity}', '{actor}', '{_HASH}', 1)"
    )


def _memory(*rows: str) -> LocalCH:
    """loom.memory with `rows`, in a namespace that holds no regression suite: no
    proposal lists checks."""
    return LocalCH(
        ddl("memory"),
        ddl("knowledge_suites"),
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(rows),
    )


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs the handler over `rows` under `scope`, with the reads beside the listing
    (policy, graded runs, usage) answered empty."""

    async def _policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy()

    async def _empty(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(proposals, "policy_for", _policy)
    monkeypatch.setattr(proposals, "graded_counts", _empty)
    no_text_history(monkeypatch)
    monkeypatch.setattr(proposals_ops, "_usage_counts", _empty)

    async def read(
        rows: list[str], scope: ReadFilters = WHOLE_NAMESPACE, **asked: Any
    ) -> MemoryProposalsOutput:
        ch = _memory(*rows)
        monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
        monkeypatch.setattr(proposals_ops, "request_scope", lambda: scope)
        return await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", **asked)
        )

    return read


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@needs_clickhouse
async def test_the_listing_names_the_proposer(listing: Any) -> None:
    out = await listing(
        [
            _row(_A, "by_a_person", actor="human:alice"),
            _row(_B, "by_a_pipeline", actor="process:session_contrast"),
        ]
    )
    assert {p.memory_key: (p.actor, p.agent) for p in out.proposals} == {
        "by_a_person": ("human:alice", "a"),
        "by_a_pipeline": ("process:session_contrast", "a"),
    }


@needs_clickhouse
async def test_memory_keys_lists_only_those_pending_keys(listing: Any) -> None:
    rows = [
        _row(_A, "asked"),
        _row(_B, "asked_and_decided", status="active"),
        _row(_C, "not_asked"),
    ]
    # A key named twice lists its row once.
    out = await listing(rows, memory_keys=["asked", "asked_and_decided", "asked", "absent"])
    assert [(p.memory_key, p.memory_id) for p in out.proposals] == [("asked", _A)]
    assert out.total == 1
    assert {p.memory_key for p in (await listing(rows)).proposals} == {"asked", "not_asked"}
    # A repeated key is asked once: 500 copies of this one are longer than one parameter.
    long = "k" * 400
    assert not ch_params.fits([long] * 500)
    repeated = await listing([_row(_D, long)], memory_keys=[long] * 500)
    assert [p.memory_key for p in repeated.proposals] == [long]


@needs_clickhouse
async def test_memory_keys_narrows_count_only(listing: Any) -> None:
    rows = [_row(_A, "one"), _row(_B, "two"), _row(_C, "three"), _row(_D, "four", status="active")]
    counted = await listing(rows, memory_keys=["one", "three", "four"], count_only=True)
    assert counted.total == 2 and counted.proposals == []
    assert (await listing(rows, count_only=True)).total == 3


@needs_clickhouse
async def test_a_key_outside_the_read_scope_reads_as_missing(listing: Any) -> None:
    rows = [_row(_A, "mine", user="u"), _row(_B, "theirs", user="other")]
    own_user = ReadFilters(scope="own_user", user_id="u", session_id=None)
    listed = await listing(rows, own_user, memory_keys=["mine", "theirs"])
    assert [p.memory_key for p in listed.proposals] == ["mine"] and listed.total == 1
    # The same answer as for a key no proposal holds, in the list and in the count.
    for asked in (["theirs"], ["absent"]):
        out = await listing(rows, own_user, memory_keys=asked)
        assert out.proposals == [] and out.total == 0
        assert (await listing(rows, own_user, memory_keys=asked, count_only=True)).total == 0


@needs_clickhouse
async def test_a_high_proposal_is_listed_without_its_hash(listing: Any) -> None:
    out = await listing([_row(_A, "plain"), _row(_B, "secret", sensitivity="high")])
    assert {p.memory_key: (p.content_sha256, p.value_preview) for p in out.proposals} == {
        "plain": (_HASH, "text of plain"),
        "secret": ("", ""),
    }


async def test_keys_too_long_for_one_read_are_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_client() -> Any:
        raise AssertionError("the refusal reads nothing")

    monkeypatch.setattr(proposals_ops, "get_client", no_client)
    many = [f"{i:03d}" + "k" * 400 for i in range(500)]
    # One key is measured too: alone, or named twice, it is the whole parameter.
    one = ["k" * (ch_params.FIELD_BYTES + 1)]
    for keys in (many, one, one * 2):
        assert not ch_params.fits(sorted(set(keys)))
        for count_only in (False, True):
            asked = MemoryProposalsInput(
                org="o", namespace="n", memory_keys=keys, count_only=count_only
            )
            with pytest.raises(errors.ValidationError, match="memory_keys is too long"):
                await proposals_ops.handle_memory_proposals(asked)


def test_an_empty_key_is_refused_by_the_model() -> None:
    with pytest.raises(ModelError):
        MemoryProposalsInput(org="o", namespace="n", memory_keys=["k", ""])
    with pytest.raises(ModelError):
        MemoryProposalsInput(org="o", namespace="n", memory_keys=["k"] * 501)
    assert MemoryProposalsInput(org="o", namespace="n").memory_keys == []
