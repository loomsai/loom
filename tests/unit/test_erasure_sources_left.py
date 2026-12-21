"""`erasure.status` of a user erasure names the sources of collections no one can read
now: the handler over stand-ins for its four reads (the restricted set, the sources, the
collection tree, the grants). A failed read answers the status with the list null, never
a partial list or "none"; another scope makes no read. CH-free."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import sharing
from server.erasure.api.erasure import ErasureStatusInput, ErasureStatusOutput
from server.erasure.app import handlers
from server.identity.app import grants as grants_app
from server.knowledge.app import sources_unread
from server.observability import degradations

_AT = datetime(2026, 1, 2, tzinfo=UTC).replace(tzinfo=None)
_ID = "00000000-0000-4000-8000-000000000001"
_NOTE = "erasure.status: sources_without_reader_unread"


def _row(**over: Any) -> dict[str, Any]:
    row = {
        "id": _ID,
        "org": "acme",
        "scope_type": "user_id",
        "scope_value": "dana",
        "requester": "ops",
        "status": "completed",
        "current_step": 99,
        "failure_reason": "",
        "requested_at": _AT,
        "completed_at": _AT,
        "residue_count": 0,
        "verified_at": _AT,
        "residue": "{}",
        "census": '{"loom.memory": 0}',
        "purge": False,
    }
    row.update(over)
    return row


class _Reads:
    """Stand-ins for the four reads, each counting its calls and raising on request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.fail = ""
        self.hidden: list[str] = []
        self.sources = [
            ("col-child", "wiki", "notion"),
            ("col-read", "drive", "gdrive"),
            ("col-unread", "deck", "gdrive"),
            ("col-unread", "worker", "mcp"),
        ]
        self.parent = {"col-child": "col-parent", "col-parent": "", "col-read": ""}
        self.readers = {"col-parent": 1, "col-read": 2}
        self.asked: dict[str, Any] = {}

        async def restricted(org: str) -> list[str]:
            self._read("restricted")
            return self.hidden

        async def collection_sources(
            org: str, *, hidden: list[str], limit: int
        ) -> list[tuple[str, str, str]]:
            self._read("sources")
            self.asked.update(org=org, hidden=hidden, limit=limit)
            return self.sources[:limit]

        async def tree(org: str) -> sharing.Tree:
            self._read("tree")
            return sharing.Tree(parent=self.parent)

        async def reader_counts(org: str, namespaces: list[str]) -> dict[str, int]:
            self._read("grants")
            self.asked["names"] = namespaces
            return {name: n for name, n in self.readers.items() if name in namespaces}

        monkeypatch.setattr(
            sources_unread.auth_context, "restricted_namespaces_hidden_from", restricted
        )
        monkeypatch.setattr(sources_unread.sources_repo, "collection_sources", collection_sources)
        monkeypatch.setattr(sources_unread.sharing, "tree", tree)
        monkeypatch.setattr(grants_app.grants_repo, "reader_counts", reader_counts)

    def _read(self, name: str) -> None:
        self.calls.append(name)
        if self.fail == name:
            raise TimeoutError(f"{name} read timed out")


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    async def no_writes_left(*_: Any) -> tuple[list[Any], bool]:
        return [], False  # read apart: test_erasure_writes_left.py

    monkeypatch.setattr(handlers, "_written_left", no_writes_left)
    degradations.begin()
    return _Reads(monkeypatch)


async def _status(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, *, allowed: bool = True
) -> ErasureStatusOutput:
    async def fetch(*_: Any, **__: Any) -> dict[str, Any] | None:
        return row

    async def authorize(*_: Any, **__: Any) -> bool:
        return allowed

    monkeypatch.setattr(handlers.erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", authorize)
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id=_ID))


def _listed(out: ErasureStatusOutput) -> list[tuple[str, str, str]]:
    assert out.sources_without_reader is not None
    return [(s.namespace, s.name, s.kind) for s in out.sources_without_reader]


async def test_a_user_erasure_names_the_sources_no_grant_reaches(
    monkeypatch: pytest.MonkeyPatch, reads: _Reads
) -> None:
    """Fails when a collection read through its parent, or one with a reader of its own,
    is named, or an unread one is left out."""
    reads.hidden = ["col-secret"]
    out = await _status(monkeypatch, _row())
    assert _listed(out) == [("col-unread", "deck", "gdrive"), ("col-unread", "worker", "mcp")]
    assert out.sources_without_reader_truncated is False
    assert reads.calls == ["restricted", "sources", "tree", "grants"]
    # Bound to the erasure row's organization, the hidden names left out in the read, one
    # source past the bound asked for, and one grants read over every lineage's names.
    assert reads.asked == {
        "org": "acme",
        "hidden": ["col-secret"],
        "limit": 1001,
        "names": ["col-child", "col-parent", "col-read", "col-unread"],
    }
    assert degradations.current() == []


async def test_more_than_100_unread_sources_are_cut_and_said(
    monkeypatch: pytest.MonkeyPatch, reads: _Reads
) -> None:
    reads.sources = [(f"col-{n:04d}", "drive", "gdrive") for n in range(101)]
    out = await _status(monkeypatch, _row())
    assert _listed(out) == reads.sources[:100]
    assert out.sources_without_reader_truncated is True
    reads.sources = reads.sources[:100]
    out = await _status(monkeypatch, _row())
    assert len(_listed(out)) == 100 and out.sources_without_reader_truncated is False


async def test_more_than_1000_sources_are_said_even_when_few_are_unread(
    monkeypatch: pytest.MonkeyPatch, reads: _Reads
) -> None:
    """The source past the bound is not examined: it only says the list is not whole."""
    reads.sources = [("col-read", f"s{n:04d}", "gdrive") for n in range(1000)]
    reads.sources.append(("col-unread", "past-the-bound", "gdrive"))
    out = await _status(monkeypatch, _row())
    assert _listed(out) == [] and out.sources_without_reader_truncated is True


@pytest.mark.parametrize("failed", ["grants", "tree", "sources", "restricted"])
async def test_a_failed_read_answers_the_status_with_the_list_null(
    monkeypatch: pytest.MonkeyPatch,
    reads: _Reads,
    caplog: pytest.LogCaptureFixture,
    failed: str,
) -> None:
    """Fails when the status raises, or answers `[]`: "none" for a list nobody read."""
    reads.fail = failed
    with caplog.at_level("WARNING", logger=handlers.__name__):
        out = await _status(monkeypatch, _row())
    assert out.found is True and out.status == "completed" and out.census == {"loom.memory": 0}
    assert out.sources_without_reader is None
    assert out.sources_without_reader_truncated is False
    assert degradations.current() == [_NOTE]
    # The class name alone: the error's text can quote a statement.
    assert "TimeoutError" in caplog.text and "timed out" not in caplog.text


async def test_a_failed_grants_read_answers_the_status_with_the_list_null(
    monkeypatch: pytest.MonkeyPatch, reads: _Reads
) -> None:
    reads.fail = "grants"
    out = await _status(monkeypatch, _row())
    assert out.found is True and out.sources_without_reader is None
    assert reads.calls == ["restricted", "sources", "tree", "grants"]


async def test_a_failed_tree_read_answers_the_list_null(
    monkeypatch: pytest.MonkeyPatch, reads: _Reads
) -> None:
    reads.fail = "tree"
    out = await _status(monkeypatch, _row())
    assert out.found is True and out.sources_without_reader is None
    assert "grants" not in reads.calls


async def test_an_unreadable_restricted_set_answers_the_list_null(
    monkeypatch: pytest.MonkeyPatch, reads: _Reads
) -> None:
    """`["*"]` says the restricted set could not be read: no source is read, so none a
    caller is not shown elsewhere can be named."""
    reads.hidden = ["*"]
    out = await _status(monkeypatch, _row())
    assert out.found is True and out.sources_without_reader is None
    assert out.sources_without_reader_truncated is False
    assert reads.calls == ["restricted"]
    assert degradations.current() == [_NOTE]


async def test_another_scope_makes_no_read(monkeypatch: pytest.MonkeyPatch, reads: _Reads) -> None:
    for row in (
        _row(scope_type="namespace", scope_value="col-unread"),
        _row(scope_type="namespace_list", scope_value='["a", "b"]'),
    ):
        out = await _status(monkeypatch, row)
        assert out.found is True
        assert out.sources_without_reader == [] and out.sources_without_reader_truncated is False
    # An unknown id, and a user erasure its caller may not read: the two look alike.
    for out in (
        await _status(monkeypatch, None),
        await _status(monkeypatch, _row(), allowed=False),
    ):
        assert out.found is False
        assert out.sources_without_reader == [] and out.sources_without_reader_truncated is False
    assert reads.calls == []


async def test_a_marked_receipt_keeps_the_list(
    monkeypatch: pytest.MonkeyPatch, reads: _Reads
) -> None:
    """The receipt is withheld from a caller who is no platform administrator; the list
    states the organization's present collections and is no part of it."""
    out = await _status(monkeypatch, _row(mirror_marked=True, failure_reason="step x failed"))
    assert (out.census, out.verified_at, out.current_step) == (None, None, 0)
    assert out.failure_reason == "ERASURE_FAILED"
    assert _listed(out) == [("col-unread", "deck", "gdrive"), ("col-unread", "worker", "mcp")]
    assert out.sources_without_reader_truncated is False
