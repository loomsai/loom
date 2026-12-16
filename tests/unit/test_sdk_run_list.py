"""`Agent.run.list` sends run.list's paging inputs (offset, order_by, q) only
when the caller sets them: a call that names none sends no paging key, so a server
a release behind sees no key it does not know."""

from __future__ import annotations

import asyncio
from typing import Any

from loom import Agent


def _sent(**kwargs: Any) -> dict[str, Any]:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[dict[str, Any]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        assert op_path == "/v1/run.list"
        sent.append(payload)
        return {"runs": [], "total": 0}

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        asyncio.run(agent.run.list(**kwargs))
    finally:
        asyncio.run(agent.close())
    return sent[0]


def test_paging_inputs_reach_the_request() -> None:
    payload = _sent(limit=25, offset=50, order_by="duration_desc", q="deploy")
    assert payload["limit"] == 25
    assert payload["offset"] == 50
    assert payload["order_by"] == "duration_desc"
    assert payload["q"] == "deploy"


def test_a_call_without_them_sends_none_of_them() -> None:
    payload = _sent()
    assert "offset" not in payload and "order_by" not in payload and "q" not in payload


def test_order_by_offers_the_generated_orders() -> None:
    """The hand-written signature lists the same orders as the generated RunListInput."""
    from typing import Literal, get_args, get_origin, get_type_hints

    from loom.ops import RunListInput
    from loom.run import RunClient

    hand = get_type_hints(RunClient.list)["order_by"]
    generated = get_type_hints(RunListInput)["order_by"]
    assert get_origin(hand) is Literal
    assert get_args(hand) == get_args(generated)


def test_served_key_reaches_the_request_only_when_named() -> None:
    assert "served_key" not in _sent() and "served_kind" not in _sent()


def test_list_raises_when_the_answer_to_served_key_has_no_coverage() -> None:
    """A server that does not read `served_key` answers the unfiltered page with no
    `coverage`. Fails when the client returns that page as the runs that were served
    the item."""
    import pytest
    from loom import PastTimeNotAnswered

    with pytest.raises(PastTimeNotAnswered) as refused:
        _sent(served_key="deploy_window", served_kind="memory")
    assert refused.value.fields == ("served_key",)
