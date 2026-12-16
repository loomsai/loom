"""U23, two writers, a retry and a restore: a lost precondition, a repeated write and a
dry run leave no version of their own, and an earlier text written back is a new one."""

from __future__ import annotations

import asyncio
import shlex
import uuid
from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Store,
    World,
    said,
    stamp_time,
)

KEY = "duty-officer"
FIRST = "the duty officer is Graca"
RIVALS = ("the duty officer is Heitor", "the duty officer is Ines")
RETRIED = "the duty officer is Joaquim"


async def _restore(
    store: Store, place: Place, version: int, text: str, current: str, stale: str
) -> dict[str, Any]:
    """The answer of `loom history restore` of `version`, whose text is `text`, over the
    text whose hash is `current`. The dry run prints both texts, that hash and the
    command that writes; the write under `stale`, the hash of an earlier text, is
    refused; the printed command's arguments are then run with `--json`."""
    row = [KEY, "--user-id", place.user_id, "--version", str(version)]
    shown = await store.cli("restore", *row, namespace=place.namespace, as_json=False)
    assert f"\ntext to restore:\n{text}\n\ncurrent text:\n{RETRIED}\n" in shown, shown
    assert f"\n  current sha256: {current}\n" in shown, shown
    command = shlex.split(shown.splitlines()[-1])
    assert command[:3] == ["loom", "history", "restore"], shown
    assert command[-3:] == ["--apply", "--if-match-sha256", current], shown
    refusal = await store.cli_refused(
        "restore", *row, "--apply", "--if-match-sha256", stale, namespace=place.namespace
    )
    assert "changed since it was read, so nothing was restored" in refusal, refusal
    return dict(await store.cli("restore", *command[3:], namespace=place.namespace))


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    first = await store.set(place, KEY, FIRST)
    body = {**store.key(place, KEY), "memory_type": "semantic"}
    precondition = {"if_match_sha256": first["content_sha256"]}
    answers = await asyncio.gather(
        *(store.post("memory.set", {**body, "value": text, **precondition}) for text in RIVALS)
    )
    assert sorted(r.status_code for r in answers) == [200, 409], [r.text for r in answers]
    won = next(r.json() for r in answers if r.status_code == 200)
    winner = next(t for t, r in zip(RIVALS, answers, strict=True) if r.status_code == 200)
    retry = {"Idempotency-Key": uuid.uuid4().hex}
    sent = [
        await store.post("memory.set", {**body, "value": RETRIED}, headers=retry) for _ in range(2)
    ]
    assert [r.status_code for r in sent] == [200, 200], [r.text for r in sent]
    assert sent[0].json()["version"] == sent[1].json()["version"], [r.text for r in sent]
    # A person writes the winner's text back over the retried one from a terminal.
    hashes = (sent[0].json()["content_sha256"], first["content_sha256"])
    restored = await _restore(store, place, won["version"], winner, *hashes)
    assert restored["updated"] and restored["content_sha256"] == won["content_sha256"], restored
    return {
        "first_sha": first["content_sha256"],
        "versions": [
            (first["version"], FIRST),
            (won["version"], winner),
            (sent[0].json()["version"], RETRIED),
            (restored["new_version"], winner),
        ],
    }


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    history = await store.ok("memory.history", **store.key(place, KEY))
    held = [(row["version"], row["value"]) for row in reversed(history["rows"])]
    # The history holds the versions that won and the one the restore wrote, and no other.
    assert held == facts["versions"], history
    for version, text in facts["versions"]:
        then = await store.exact(place, KEY, None, stamp_time(version))
        assert said(then) == text and then["version"] == version, then
    # The text written back is the current one.
    now = await store.ok("memory.get", **store.key(place, KEY))
    assert (now["version"], now["value"]) == facts["versions"][-1], now
    span = {"valid_from": store.at(-20), "valid_to": store.at(-10)}
    body = {"namespace": place.namespace, "user_id": place.user_id, "memory_key": KEY}
    stale = {"if_match_sha256": facts["first_sha"], "value": "the duty officer was Lidia"}
    r = await store.post("memory.amend", {**body, **span, **stale})
    assert r.status_code == 409, r.text
    after = await store.ok("memory.history", **store.key(place, KEY))
    assert len(after["rows"]) == len(facts["versions"]), after
    return {}


SCENARIO = Scenario(
    id="U23",
    write=_write,
    checks={"exact": _exact},
    commands=frozenset({"restore"}),
)
