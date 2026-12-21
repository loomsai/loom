"""Every version 1 mapping keeps the digest its sources are approved on, and a turn over
its recording sends byte for byte the puts it sent before mapping version 2, whether or
not the server lists `put_dates`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.loom_client import LoomOps
from loom_source_worker.mapping import Mapping, digest, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync import SyncLimits, run_turn
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import SourceReader
from record_mapped import Replay, expected
from turn_fakes import Loom

_MAPPED = Path(__file__).parent / "fixtures" / "mapped"
# The puts a turn over each recording sent before version 2, in the order sent. They sit
# outside the recordings: a qualification epoch copies a recording's `*.json` files and
# reads each but `tools.json` and `expected.json` as a recorded call, and they count in
# its digest.
_PUTS = Path(__file__).parent / "fixtures" / "mapped_puts"
_RECORDINGS = {
    "example": _MAPPED / "example" / "mapping.json",
    "wiki": Path(__file__).parents[1] / "mappings" / "wiki.json",
}
# The digests the two mappings had before version 2: their sources are approved on them.
_APPROVED = {
    "example": "235cfe53eb9275eb506ae3a73ae5c781893d76da41b838af5320b95756aedd58",
    "wiki": "b42b2b06e86362358dcad12c9ae8e247cb161c6946c12da5ed24984a9299e9f7",
}
_SCOPE = "scope-0001"
# The one document each recording fetches; every other listed one is held at its
# listed revision, so the turn fetches nothing the recording does not answer.
_FETCHED = "doc-0001"


def _mapping(name: str) -> Mapping:
    return load(_RECORDINGS[name].read_bytes())


class _Recorded:
    """`SyncBackend` that binds every source to the recording's reader."""

    def __init__(self, mapping: Mapping, directory: Path) -> None:
        self._mapping, self._directory = mapping, directory

    async def bind(self, binding: SyncBinding) -> SourceReader:
        return MappedReader(self._mapping, Replay(self._directory), items=[], scope=_SCOPE)

    async def still_bound(self, binding: SyncBinding) -> bool:
        return True

    def qualification_plan(self, binding: SyncBinding) -> None:
        return None


class _Held(Loom):
    """The scripted server, holding a searchable copy of each of `held` at its revision."""

    def __init__(self, held: dict[str, str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._held = held

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("stored", arguments)
        items = [
            {"document_id": id_, "revision": revision, "searchable": True}
            for id_, revision in self._held.items()
        ]
        return {"items": items, "next": ""}


async def _puts(name: str, features: list[str] | None) -> list[dict[str, Any]]:
    """The put arguments one turn over the recording `name` sends."""
    mapping, directory = _mapping(name), _MAPPED / name
    listed = json.loads((directory / "expected.json").read_text())["documents"]
    held = {one["id"]: one["revision"] for one in listed if one["id"] != _FETCHED}
    loom = _Held(held, reader="mcp_mapped", digest=digest(mapping))
    loom.features = features
    ops: LoomOps = loom
    report = await run_turn(
        ops,
        _Recorded(mapping, directory),
        readers=["mcp_mapped"],
        digests=[digest(mapping)],
        limits=SyncLimits(),
        now=asyncio.get_running_loop().time,
    )
    assert report.outcome == "done", report
    return loom.sent("put")


@pytest.mark.parametrize("name", sorted(_RECORDINGS))
def test_a_version_1_mapping_keeps_its_digest(name: str) -> None:
    """Fails when loading a version 1 mapping gives it another digest than the one its
    sources were approved on."""
    assert digest(_mapping(name)) == _APPROVED[name]


@pytest.mark.parametrize("features", [None, ["budget_reservations", "put_dates"]])
@pytest.mark.parametrize("name", sorted(_RECORDINGS))
async def test_a_version_1_turn_sends_the_puts_it_sent_before(
    name: str, features: list[str] | None
) -> None:
    """Fails when a turn over a version 1 mapping's recording sends a put that differs
    in any byte from the put it sent before version 2, also from a server that lists
    `put_dates`."""
    sent = await _puts(name, features)
    assert sent, "the sentinel: the turn fetched and put the recorded document"
    want = json.loads((_PUTS / f"{name}.json").read_text())
    # Key order counts: the put's body is the JSON of these arguments as sent.
    assert [json.dumps(put) for put in sent] == [json.dumps(put) for put in want]


@pytest.mark.parametrize("name", sorted(_RECORDINGS))
async def test_the_recording_reads_as_its_expected_documents(name: str) -> None:
    """Fails when a version 1 mapping reads its recording other than as `expected.json`
    holds it."""
    directory = _MAPPED / name
    read = await expected(_mapping(name), directory, _SCOPE, _FETCHED)
    assert read == json.loads((directory / "expected.json").read_text())
