"""The fields a source provides, read beside a full listing of it that completes: the tag
prefixes of its live copies kept in a `fields` row, what an example's fields are, which of
them are missing, and the probe that runs again when the verdict may change. Which
listings read them: test_source_worker_ops.py and test_knowledge_source_sync.py."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError
from server.knowledge.app import catalog_probe, catalog_stats
from server.knowledge.domain import catalog_card as card
from server.knowledge.domain.catalog_card import CardExample, examples_json, parse_examples
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store

ORG, NS = "acme", "support"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
SRC = KnowledgeSource(org=ORG, namespace=NS, name="tickets", kind="mcp", source_id="s_1")
EXAMPLES = examples_json([CardExample(query="incidents by severity", fields=["severity"])])

# ---- what an example's fields are, and which are missing ----


def test_a_copys_fields_are_its_tag_prefixes_less_loom_marks() -> None:
    tags = ["source:tickets", "repo:r1", "label:bug", "state:open", "plain", "Bad:x"]
    assert card.fields_of(tags) == {"label", "state"}


def test_an_examples_fields_include_its_tags_prefixes() -> None:
    examples = [CardExample(query="q", tags=["state:open"], fields=["severity", "label"])]
    assert card.named_fields(examples) == {"state", "severity", "label"}


def test_nothing_is_missing_without_a_listings_evidence() -> None:
    assert card.missing(frozenset({"severity"}), None) == []
    assert card.missing(frozenset({"severity", "a"}), ["a"]) == ["severity"]


@pytest.mark.parametrize(
    ("outcomes", "absent", "failing", "line"),
    [
        (["ok", "ok"], [], False, ""),
        (["ok", "no_hit"], [], True, "1 of 2 examples found nothing"),
        (["unknown", "ok"], [], False, ""),
        (["ok"], ["severity"], True, "fields missing: severity"),
        (["no_hit"], ["a", "b"], True, "1 of 1 examples found nothing; fields missing: a, b"),
    ],
)
def test_a_probe_fails_on_a_no_hit_or_a_missing_field_and_says_which(
    outcomes: list[Any], absent: list[str], failing: bool, line: str
) -> None:
    assert card.failing(outcomes, absent) is failing
    assert card.probe_line(outcomes, absent) == line


# ---- reading the fields after a complete listing ----


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.prefixes = ["source", "label", "state", "source-id"]
        self.probe: catalog_probe.Probe | None = None
        self.examples = EXAMPLES
        self.reads: list[tuple[str, str, str]] = []
        self.sequential: list[bool] = []  # whether each read of the copies was sequential
        self.written: list[dict[str, Any]] = []
        self.started: list[str] = []
        self.fails = False

        async def copy_fields(org: str, namespace: str, *, tag: str, actor: str) -> Any:
            if self.fails:
                raise BackendUnavailableError("the copies could not be read")
            self.reads.append((namespace, tag, actor))
            self.sequential.append(sequential_reads_active())
            return list(self.prefixes)

        async def write_stats(rows: Any) -> None:
            self.written += [dict(r) for r in rows]

        async def newest_of(org: str, namespace: str, ids: Any, kinds: Any) -> Any:
            if self.probe is None:
                return {}
            return {(SRC.source_id, "probe"): (NOW, self.probe.body())}

        async def read_shown_cards(org: str, namespace: str, keys: Any, **_: Any) -> Any:
            return {k: {"examples": self.examples} for k in keys}

        async def fleet() -> bool:
            return True

        monkeypatch.setattr(catalog_store, "copy_fields", copy_fields)
        monkeypatch.setattr(catalog_store, "write_stats", write_stats)
        monkeypatch.setattr(catalog_store, "newest_of", newest_of)
        monkeypatch.setattr(catalog_store, "read_shown_cards", read_shown_cards)
        monkeypatch.setattr(catalog_stats, "require_stats_fleet", fleet)
        monkeypatch.setattr(catalog_probe, "start", lambda s: self.started.append(s.name))

    def ran(self, *, missing: tuple[str, ...] = (), failing: bool = False) -> None:
        sha = catalog_probe.examples_sha256(parse_examples(self.examples))
        self.probe = catalog_probe.Probe(sha, (), missing, failing)

    def record(self, src: KnowledgeSource = SRC, read: int = 10) -> bool:
        """Whether the listing started a read, which ran to its end."""

        async def listed() -> bool:
            task = catalog_probe.record_fields(src, read=read)
            if task is not None:
                await task
            return task is not None

        return asyncio.run(listed())

    def seen(self) -> Any:
        [row] = self.written
        assert (row["kind"], row["namespace"], row["source_id"]) == ("fields", NS, "s_1")
        return json.loads(row["body"])["seen"]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def test_a_complete_listing_keeps_the_fields_its_copies_carry(world: _World) -> None:
    """Fails when Loom's own marks count as fields, or when the read leaves the source's
    copies or the sync worker's writes."""
    assert world.record()
    assert world.seen() == ["label", "state"]
    assert world.reads == [(NS, "source:tickets", "worker:knowledge-source-sync")]
    assert world.started == []  # no probe ran yet: the catalogue leg runs the first


def test_the_copies_are_read_past_the_listings_last_writes(world: _World) -> None:
    """The pool spreads reads over replicas. Fails when the read of the copies the listing
    just wrote is not sequential, so a field only those copies carry is missed."""
    world.record()
    assert world.sequential == [True]


def test_a_read_past_its_bound_holds_no_fields(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_store, "FIELDS_READ_MAX", 2)
    world.record()
    assert world.seen() is None


def test_a_field_gone_since_the_last_probe_runs_the_examples_again(world: _World) -> None:
    world.ran()
    world.prefixes = ["label"]
    world.record()
    assert world.started == ["tickets"]


def test_a_field_back_runs_a_failing_probe_again(world: _World) -> None:
    world.ran(missing=("severity",), failing=True)
    world.prefixes = ["severity"]
    world.record()
    assert world.started == ["tickets"]


def test_a_flagged_card_runs_again_after_a_listing_that_changes_no_field(world: _World) -> None:
    """A card flagged before its source's first listing is cleared once it ends."""
    world.ran(failing=True)
    world.prefixes = ["severity"]
    world.record()
    assert world.started == ["tickets"]


def test_a_passing_probe_with_the_same_fields_runs_nothing(world: _World) -> None:
    world.ran(missing=("severity",), failing=True)
    world.ran()
    world.prefixes = ["severity"]
    world.record()
    assert world.started == []


def test_a_mirrored_source_or_an_empty_listing_reads_nothing(world: _World) -> None:
    assert not world.record(dataclasses.replace(SRC, access=MIRRORED_ACCESS))
    assert not world.record(read=0)
    assert world.reads == [] and world.written == []


def test_the_listing_does_not_wait_for_the_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the commit or the sync turn that completes a listing waits on the scan
    of its source's copies."""

    async def listed() -> None:
        gate = asyncio.Event()

        async def slow(org: str, namespace: str, *, tag: str, actor: str) -> list[str]:
            await gate.wait()
            world.reads.append((namespace, tag, actor))
            return ["severity"]

        monkeypatch.setattr(catalog_store, "copy_fields", slow)
        task = catalog_probe.record_fields(SRC, read=3)
        assert task is not None and not task.done()
        await asyncio.sleep(0)
        assert world.reads == [] and world.written == []
        gate.set()
        await task
        assert world.seen() == ["severity"]

    asyncio.run(listed())


def test_a_failed_read_is_logged_and_the_listing_stands(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    world.fails = True
    world.record()
    assert world.written == []
    assert "card fields: not read after a complete listing: BACKEND_UNAVAILABLE" in caplog.text
