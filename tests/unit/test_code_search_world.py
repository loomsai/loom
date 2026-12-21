"""The code search world's index ranks three units of one file ahead of one of another on
both legs and answers copies of its rows; its pick model keeps the pick calls and the cause
calls apart."""

from __future__ import annotations

from server.code.app.search import rerank as cs_rerank
from tests.unit.code_search_world import ISSUE, ChunkRepo, Embedder, PickModel, chunk_row


async def test_both_legs_rank_the_same_four_units_and_answer_copies() -> None:
    repo = ChunkRepo()
    lexical = await repo.lexical_search_chunks()
    vector = await repo.vector_search_chunks()
    order = ["a1", "a2", "a3", "b1"]
    assert [r["chunk_id"] for r in lexical] == [r["chunk_id"] for r in vector] == order
    lexical[0]["path"] = "changed"
    assert (await repo.lexical_search_chunks())[0]["path"] == "src/a.py"
    row = chunk_row("x", "p.py", "m::f", 3, lex_score=1.0)
    assert (row["end_line"], row["lex_score"]) == (11, 1.0) and "def f(" in row["content"]


async def test_the_pick_model_keeps_the_pick_and_the_cause_calls_apart() -> None:
    model = PickModel('{"picks": [1]}', cause="a cause")
    pick = await model.complete(cs_rerank._PICK_SYSTEM, ISSUE)
    cause = await model.complete("another system", "places")
    assert (pick.text, cause.text) == ('{"picks": [1]}', "a cause")
    assert [c["user"] for c in model.calls] == [ISSUE]
    assert [c["user"] for c in model.cause_calls] == ["places"]
    assert await Embedder().embed("q") == [0.1, 0.2, 0.3]
