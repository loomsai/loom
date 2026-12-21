"""The token guard of knowledge.search's ranked lexical statements
(`server.knowledge.store.lexical`): the ranking and the tie-group statement ask the two
text indexes for the query's tokens as the indexes split them, so a part or granule that
holds none is skipped, and read with direct read off. The guard keeps every row the
candidate test keeps; tests/unit/test_lexical_candidate_rule.py runs both statements on
clickhouse-local over the bytes the two splits treat differently."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.store import lexical

DIRECT_READ_OFF = {"settings": {"query_plan_direct_read_from_text_index": 0}}


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {}), settings))
        return []


def _params(tokens: list[str]) -> dict[str, Any]:
    return {"org": "o", "toks": tokens, "idfs": [1.0] * len(tokens), "avgdl": 4.0, "q": [0.1]}


async def _statements(tokens: list[str]) -> list[tuple[str, dict[str, Any], Any]]:
    ch = _Recorder()
    where = ["org = {org:String}"]
    await lexical.ranked(ch, where, _params(tokens), window=10)
    await lexical.tie_group(ch, where, _params(tokens), bits=1, places=5)
    return ch.calls


@pytest.mark.parametrize(
    ("tokens", "pieces"),
    [
        (["a~b", "c\x01d", "e"], ["a", "b", "c", "d", "e"]),
        (["head~1", "head"], ["head", "1"]),
        (["x\x7fy", "x\x00z"], ["x", "y", "z"]),
        (["~~a~~"], ["a"]),
        (["deploy", "café"], ["deploy", "café"]),
        (["deploy", "~~~"], []),
        (["\x01\x02"], []),
        ([], []),
    ],
)
def test_each_token_is_split_as_the_text_indexes_split_it(
    tokens: list[str], pieces: list[str]
) -> None:
    assert lexical.index_tokens(tokens) == pieces


async def test_the_ranking_and_the_tie_group_carry_the_guard_with_direct_read_off() -> None:
    for sql, params, settings in await _statements(["head~1", "deploy"]):
        assert lexical.TOKEN_GUARD in sql and lexical.CANDIDATE in sql
        assert params["itoks"] == ["head", "1", "deploy"]
        assert params["toks"] == ["head~1", "deploy"]
        assert settings == DIRECT_READ_OFF["settings"]


@pytest.mark.parametrize("tokens", [["~~~"], ["deploy", "~~~"]])
async def test_a_token_with_no_index_piece_leaves_the_guard_out(tokens: list[str]) -> None:
    # A guard on the other tokens alone would drop the chunks that hold only this one.
    for sql, params, settings in await _statements(tokens):
        assert "hasAnyTokens" not in sql and "itoks" not in params
        assert settings is None
