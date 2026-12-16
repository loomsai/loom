"""The fake model answers the consolidation merge prompt, so a local install on the fake
providers previews and applies a cluster."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.llm import customer
from server.llm.fake import FakeLLMClient
from server.memory.app import consolidate
from server.memory.domain.merge_guard import merge_preserves


def _row(key: str, value: str) -> dict[str, Any]:
    return {"memory_key": key, "value": value, "created_at": datetime(2024, 1, 1)}


@pytest.mark.asyncio
async def test_the_fake_merges_a_cluster_into_one_text_the_merge_guard_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An answer with no JSON object, or one that drops a value, fails every cluster.
    async def _named() -> None:
        return None

    monkeypatch.setattr(customer, "require", _named)
    cluster = [
        _row("dog_name", "The dog's name is Bowie, born 2019-04-02."),
        _row("dog's food", 'Bowie eats 120 g of "Acana" twice a day.\nNever chicken.'),
        _row("dog_again", "The dog's name is Bowie, born 2019-04-02."),
    ]
    _result, key, value, failure, lossy = await consolidate._ask_merge(FakeLLMClient(), cluster)
    assert (failure, lossy) == ("", "")
    assert key == "merged_dog_name"
    assert value == f"{cluster[0]['value']} {cluster[1]['value']}"
    assert merge_preserves([str(r["value"]) for r in cluster], value).ok
