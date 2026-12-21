"""Each native kind's CI adapter proves, with the worker's conformance harness over the
kind's recorded client fixtures, exactly the words the release says it proves
(`NATIVE_PROVEN`); and the worker's capability words are the server's."""

from __future__ import annotations

import asyncio
import importlib
from datetime import UTC, datetime

import pytest

from server.knowledge.domain import source_contract
from server.knowledge.domain.native_proof import NATIVE_PROVEN
from tests.integration.native_conformance import ADAPTERS, FIXTURES


@pytest.mark.parametrize("kind", sorted(ADAPTERS))
async def test_the_harness_proves_what_the_release_claims(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from loom_source_worker.conformance.harness import qualify

    module, _, factory = ADAPTERS[kind].partition(":")
    subject = getattr(importlib.import_module(module), factory)(FIXTURES / kind, monkeypatch)
    deadline = asyncio.get_running_loop().time() + 60
    result = await qualify(
        subject, stage="offline", deadline=deadline, now=lambda: datetime.now(UTC)
    )
    failed = [(r.word, r.reason) for r in result.results if r.outcome == "failed"]
    assert not failed
    assert {r.word for r in result.results if r.outcome == "proven"} == NATIVE_PROVEN[kind]


def test_the_worker_words_are_the_servers() -> None:
    from loom_source_worker.conformance.spec import WORDS

    assert WORDS == source_contract.WORDS
