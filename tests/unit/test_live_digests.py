"""A live leg's digests are stable across key order and whitespace."""

from __future__ import annotations

from server.live.domain import digests


def test_an_operation_digest_ignores_key_order() -> None:
    a = digests.op_digest("recent", {"team": "a", "limit": 5})
    b = digests.op_digest("recent", {"limit": 5, "team": "a"})
    assert a == b and len(a) == 64
    assert a != digests.op_digest("older", {"team": "a", "limit": 5})
    assert a != digests.op_digest("recent", {"team": "b", "limit": 5})
    assert digests.params_digest({"x": 1, "y": 2}) == digests.params_digest({"y": 2, "x": 1})


def test_a_statement_digest_collapses_whitespace() -> None:
    assert digests.statement_digest("SELECT  1\n FROM t") == digests.statement_digest(
        "SELECT 1 FROM t"
    )
    assert digests.statement_digest("SELECT 1") != digests.statement_digest("SELECT 2")
