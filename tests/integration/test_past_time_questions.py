"""Sixty questions about other times, asked through `memory.ask` on the fake model.

Each line of `tests/fixtures/past_time_questions.jsonl` names its sources, the order
they arrive in, the question with its instants, and what the model must be given:
`results` and `memory_keys` are the context, `source` and `abstain` the outcome. The
fake model echoes its prompt, so the test reads the context and never an opinion.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.past_time_scenarios._harness import Place, Source, Store

pytestmark = pytest.mark.usefixtures("require_fake_llm")

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "past_time_questions.jsonl"
SHA256 = "977bf08d937a4b211689a101fa7ab97c67e4a934e6fc6ab7c0591dcc49ab64c4"
CATEGORIES = ("updates", "reasoning_over_time", "abstention")
# Questions written and asked at once: each is one user's keys in the category's namespace.
AT_ONCE = 5


def _lines() -> list[dict[str, Any]]:
    return [json.loads(line) for line in FIXTURE.read_text().splitlines()]


async def _answer(store: Store, line: dict[str, Any]) -> list[str]:
    """Write the line's sources in the order they arrive, ask its question, and answer
    what differs from what the line expects."""
    place = Place(f"questions-{line['category'].replace('_', '-')}", line["id"])
    by_arrival = sorted(line["sources"], key=lambda s: s["arrives"])
    sources = [Source(s["value"], s["valid_from_days"], s["valid_to_days"]) for s in by_arrival]
    # Every line holds one key, so the order of arrival is the order of the writes.
    recorded = await store.arrive(place, by_arrival[0]["key"], sources, range(len(sources)))
    ask, expect = line["ask"], line["expect"]
    after = ask["known_as_of_after"]
    known_as_of = None if after is None else recorded[after - 1]
    out = await store.ask(place, ask["question"], ask["as_of_days"], known_as_of)
    context = [item["content_excerpt"] for item in out["results"]]
    wrong = []
    for text in expect["context_has"]:
        if not any(text in excerpt for excerpt in context):
            wrong.append(f"the context lacks {text!r}: {context}")
    for text in expect["context_lacks"]:
        if text in json.dumps([out["results"], out.get("answer", "")]):
            wrong.append(f"the context holds {text!r}: {context}")
    keys = sorted({s["key"] for s in line["sources"]}) if expect["context_has"] else []
    if sorted(out["memory_keys"]) != keys:
        wrong.append(f"memory_keys {out['memory_keys']}, expected {keys}")
    for name in ("source", "abstain"):
        if out[name] != expect[name]:
            wrong.append(f"{name} {out[name]!r}, expected {expect[name]!r}")
    return [f"{line['id']}: {problem}" for problem in wrong]


@pytest.mark.parametrize("category", CATEGORIES)
async def test_questions(control_plane_url: str, category: str) -> None:
    """Every question of the category is answered from the context its line names. A
    search that serves today's text for another time, or text recorded after the time
    asked, fails the lines whose `context_lacks` names it."""
    store = Store(control_plane_url, unique_org("past-questions"))
    lines = [line for line in _lines() if line["category"] == category]
    assert len(lines) == 20
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(line: dict[str, Any]) -> list[str]:
        async with gate:
            return await _answer(store, line)

    failures = [problem for found in await asyncio.gather(*map(one, lines)) for problem in found]
    assert not failures, f"{category}: {len(failures)} differences\n" + "\n".join(failures)


def test_fixture_hash_is_pinned() -> None:
    """The question set is fixed: a changed, added or removed line changes the hash."""
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == SHA256
    lines = _lines()
    assert len(lines) == 60 and len({line["id"] for line in lines}) == 60
    assert all(len({s["key"] for s in line["sources"]}) == 1 for line in lines)
    assert {c: sum(line["category"] == c for line in lines) for c in CATEGORIES} == dict.fromkeys(
        CATEGORIES, 20
    )
