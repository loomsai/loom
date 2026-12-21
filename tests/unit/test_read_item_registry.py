"""Each source kind registers one fresh-read reader, found by kind; `item_of` names the
copy a document row is only when a reader can re-read it."""

from __future__ import annotations

import importlib
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.knowledge.app import read_item
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, mirror_uri, source_id_tag
from server.live.app import fresh

TEAM = "T0123ABCD"
SOURCE_ID = "5b0a3a0e-6f43-4b8e-9f43-1d2c3b4a5f60"
MIRROR = "acl-0123456789abcdef01234567"


def _document(uri: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "namespace": "team",
        "source_uri": uri,
        "actor": SYNC_WORKER_ACTOR,
        "tags": ["source:chat"],
        "metadata": {
            "source_kind": "slack",
            "source_name": "chat",
            "source_revision": "2026-01-02T03:04:05.000Z",
            "ingested_from": "C0123/1700000000.000100",
            "read_at": "2026-01-02T03:05:00.000Z",
            # JSON numbers, as the sync writes them.
            "source_reply_count": 2,
            "source_message_count": 3,
        },
        "content_sha256": "ab" * 32,
        "ingested_at": datetime(2026, 1, 2, tzinfo=UTC),
    }
    row.update(over)
    return row


def test_a_second_reader_of_one_kind_is_refused() -> None:
    entry = read_item.reader_for("slack")
    assert entry is not None
    with pytest.raises(RuntimeError):
        read_item.register("slack", entry.reader)


def test_the_readers_are_imported_once(monkeypatch: pytest.MonkeyPatch) -> None:
    imported: list[str] = []
    real = importlib.import_module

    def counting(name: str) -> Any:
        imported.append(name)
        return real(name)

    read_item._load.cache_clear()
    monkeypatch.setattr(read_item.importlib, "import_module", counting)
    assert read_item.reader_for("notion") is not None
    assert read_item.reader_for("gdrive") is not None
    assert imported == list(read_item._READER_MODULES)


def test_a_thread_binds_and_a_channel_day_does_not() -> None:
    thread = slack_domain.thread_address(TEAM, "C0123", "1700000000.000100")
    day = slack_domain.day_address(TEAM, "C0123", date(2026, 1, 2))
    item = fresh.item_of("acme", "team", _document(thread), (0, 10))
    assert item is not None
    assert (item.kind, item.source_name, item.upstream_id) == (
        "slack",
        "chat",
        "C0123/1700000000.000100",
    )
    assert (item.stored_revision, item.range, item.mirrored) == (
        "2026-01-02T03:04:05.000Z",
        (0, 10),
        False,
    )
    # The strings the sync's own read of its copies answers, the JSON numbers as text.
    assert item.stored == {
        "read_at": "2026-01-02T03:05:00.000Z",
        "reply_count": "2",
        "message_count": "3",
    }
    assert fresh.item_of("acme", "team", _document(day), None) is None


def test_a_copy_without_counts_holds_zero_counts() -> None:
    """A count the copy's metadata lacks reads "0", as the sync's read answers it."""
    thread = slack_domain.thread_address(TEAM, "C0123", "1700000000.000100")
    row = _document(thread)
    row["metadata"] = {
        k: v for k, v in row["metadata"].items() if k not in ("source_reply_count", "read_at")
    }
    item = fresh.item_of("acme", "team", row, None)
    assert item is not None
    assert item.stored == {"read_at": "", "reply_count": "0", "message_count": "3"}


def test_an_item_holds_only_what_its_reader_takes_read_only() -> None:
    """The values a kind's reader takes from the metadata are read-only and out of the
    item's hash; a kind whose reader takes none holds nothing."""
    thread = slack_domain.thread_address(TEAM, "C0123", "1700000000.000100")
    item = fresh.item_of("acme", "team", _document(thread), None)
    assert item is not None
    assert hash(item) == hash(replace(item, stored={}))
    with pytest.raises(TypeError):
        item.stored["read_at"] = ""  # type: ignore[index]
    page = _document("https://notion.example.com/Plan-1c2d")
    page["metadata"] = {**page["metadata"], "source_kind": "notion"}
    other = fresh.item_of("acme", "team", page, None)
    assert other is not None and other.stored == {}


def test_an_unknown_kind_has_no_reader() -> None:
    """A kind this build registers no reader for, as an older build reads a newer one."""
    assert read_item.reader_for("fixture_unknown") is None
    row = _document("https://docs.example.com/1")
    row["metadata"] = {**row["metadata"], "source_kind": "fixture_unknown"}
    assert fresh.item_of("acme", "team", row, None) is None


@pytest.mark.parametrize(
    "over",
    [
        {"actor": "alice@example.com"},  # a person's upload under a source's tag
        {"tags": []},  # no source's tag
        {"namespace": "other"},  # a source registered elsewhere
        {"metadata": "{}"},  # a row no sync stamped
    ],
)
def test_a_copy_no_sync_wrote_here_has_no_item(over: dict[str, Any]) -> None:
    thread = slack_domain.thread_address(TEAM, "C0123", "1700000000.000100")
    assert fresh.item_of("acme", "team", _document(thread, **over), None) is None


def test_a_mirrored_copy_names_its_registration() -> None:
    uri = mirror_uri("https://drive.example.com/file/d/abc", SOURCE_ID)
    row = _document(
        uri,
        namespace=MIRROR,
        tags=["source:drive", source_id_tag(SOURCE_ID)],
        # As the column stores it.
        metadata='{"source_kind": "gdrive", "source_name": "drive", "ingested_from": "abc"}',
    )
    item = fresh.item_of("acme", "team", row, None)
    assert item is not None and item.upstream_id == "abc"
    assert (item.mirrored, item.source_id, item.copy_namespace) == (
        True,
        SOURCE_ID,
        MIRROR,
    )
    # Without its registration's tag a mirrored copy is no source's.
    row["tags"] = ["source:drive"]
    assert fresh.item_of("acme", "team", row, None) is None
