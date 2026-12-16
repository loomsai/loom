"""The sync engine's turn, against a scripted reader and a scripted server.

The server stands at the generic op tool, behind `ToolCallerLoom`: it checks every
request against the wire fixture before it answers, and every answer against the op's
output schema. No test waits on a real clock: `now` and the rate-limit wait are scripted.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import builtins
import gzip
import hashlib
import io
import json
import logging
import os
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

import jsonschema
import loom_source_worker
import pytest
from loom_source_worker import sync
from loom_source_worker.loom_client import ToolCallerLoom
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import (
    Listed,
    Page,
    ReaderError,
    SourceReader,
    SyncDocument,
    ToolResult,
)

_OPS = "knowledge.source.worker."
_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
# What starts the tags a copy carries as its source's: the server refuses a put with one.
_RESERVED = ("source:", "source-id:", "source-kind:")
_NO_COUNTS = dict.fromkeys(
    ("listed", "uploaded", "unchanged", "too_large", "failed", "over_cap", "over_budget", "absent"),
    0,
)


def _closed(schema: Any) -> Any:
    """`schema` with every object closed, so a field the op does not declare is refused."""
    if isinstance(schema, list):
        return [_closed(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    closed = {key: _closed(value) for key, value in schema.items()}
    if "properties" in schema:
        closed["additionalProperties"] = False
    return closed


_INPUT = {name: jsonschema.Draft202012Validator(_closed(op["input"])) for name, op in _WIRE.items()}
_OUTPUT = {name: jsonschema.Draft202012Validator(op["output"]) for name, op in _WIRE.items()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _ok(answer: dict[str, Any]) -> ToolResult:
    return ToolResult(answer, [json.dumps(answer)], False)


def _lean(value: Any, *, top: bool = False) -> Any:
    """`value` as the generic op tool answers it: without its empty strings, lists and
    objects, except a list at the top."""
    if isinstance(value, list):
        return [_lean(item) for item in value]
    if not isinstance(value, dict):
        return value
    trimmed = {key: _lean(item) for key, item in value.items()}
    return {
        key: item
        for key, item in trimmed.items()
        if item not in (None, "", [], {}) or (top and isinstance(item, list))
    }


def _refused(code: str, **extra: Any) -> ToolResult:
    """An op the server refused, or failed with a code, as `call_tool` answers it."""
    return ToolResult({"code": code, "message": "refused", **extra}, ["refused"], True)


class _Gate:
    """Counts how many calls are inside it at once."""

    def __init__(self) -> None:
        self.inside = self.most = 0

    async def __aenter__(self) -> None:
        self.inside += 1
        self.most = max(self.most, self.inside)
        await asyncio.sleep(0)  # a second call, if one was started, enters now

    async def __aexit__(self, *_: object) -> None:
        self.inside -= 1


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _Crash(Exception):
    """The worker died."""


class _Server:
    """One assigned source at a scripted server: its copies, its turn and its checkpoint."""

    def __init__(self, *, selection: str = "listed", full: bool = True) -> None:
        self.selection, self.full = selection, full
        self.turn_ends_in_s = 600
        self.cap = 10_000
        self.stored_page = 500
        # Whether `stored` reads `document_ids`; a build one release behind ignores them.
        self.reads_ids = True
        self.serves = self.due = True
        # Whether the channel to the server fails before a request reaches it.
        self.unreachable = False
        # Whether an answer leaves out its empty values, as the generic op tool's does.
        self.lean = True
        self.over_budget = False
        # The upstream ids on the source's exclusion list: a put of one stores nothing.
        # The claim names them unless `sends_excluded` is off, as a build one release
        # behind leaves the field out.
        self.excluded: list[str] = []
        self.sends_excluded = True
        # Whether the turn's `absent` observations are over the share one turn may
        # retire: none is applied, and every later commit answers the declared total as
        # `absent_held`. A build one release behind leaves that field out
        # (`answers_held` off).
        self.holds_absent = False
        self.answers_held = True
        self.held = 0
        self.copies: dict[str, dict[str, Any]] = {}
        # How many times each (document id, revision) was written.
        self.writes: Counter[tuple[str, str]] = Counter()
        self.checkpoint = ""
        self.claim = ""
        self.claims = self.seq = 0
        # Every op the server was sent with its arguments, and the commits it recorded.
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.commits: list[dict[str, Any]] = []
        # Answers an op gives instead of running, first in first out.
        self.scripted: dict[str, list[ToolResult]] = {}
        # Called after an op ran and before its answer leaves.
        self.seam: Any = None
        self.gate = _Gate()
        self.waits: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def hold(self, document_id: str, revision: str, text: str, *, searchable: bool = True) -> None:
        self.copies[document_id] = {
            "revision": revision,
            "sha": _sha(text),
            "searchable": searchable,
        }

    def sent(self, op: str) -> list[dict[str, Any]]:
        return [arguments for name, arguments in self.requests if name == op]

    def observed(self) -> list[tuple[str, str]]:
        return [
            (seen["document_id"], seen["kind"])
            for commit in self.commits
            for seen in commit["observations"]
        ]

    async def call_tool(self, request: dict[str, Any]) -> ToolResult:
        assert set(request) == {"op", "arguments"}
        name, arguments = request["op"], request["arguments"]
        async with self.gate:
            if self.unreachable:
                raise ReaderError("upstream_unavailable")
            if not self.serves:
                return _refused("UNKNOWN_OP")
            _INPUT[name].validate(arguments)
            assert arguments["org"] == "acme"
            op = name.removeprefix(_OPS)
            self.requests.append((op, arguments))
            if op == "commit":
                # A commit carries the next seq of its turn, whether or not it lands; one
                # sent again after a wait is the same request.
                again = self.requests[-2:-1] == [(op, arguments)]
                assert again or arguments["seq"] == self.seq + 1
                self.seq = arguments["seq"]
            if self.scripted.get(op):
                return self.scripted[op].pop(0)
            answer: ToolResult = getattr(self, "_" + op)(arguments)
            if not answer.is_error:
                _OUTPUT[name].validate(answer.structured)
                if self.lean:
                    answer = _ok(_lean(answer.structured, top=True))
            if self.seam is not None:
                self.seam(op, arguments)
            return answer

    def _claim(self, arguments: dict[str, Any]) -> ToolResult:
        if not self.due:
            waiting = {"namespace": "team", "name": "wiki", "status": "blocked", "reason": "x"}
            return _ok({"status": "none", "retry_after_s": 45, "attention": [waiting]})
        self.claims += 1
        self.seq = self.held = 0
        self.claim = f"w1.1.secret-claim-{self.claims}"
        source = {
            "namespace": "team",
            "name": "wiki",
            "source_id": "source-1",
            "reader": "mcp_mapped",
            "ref": "docs",
            "generation": 3,
            "profile_digest": "d" * 64,
            "selection": self.selection,
            "changed_since": False,
            "items": [{"id": "space"}],
            "full": self.full,
            "checkpoint": self.checkpoint,
            "remaining_documents": max(0, self.cap - len(self.copies)),
        }
        if self.sends_excluded:
            source["excluded"] = list(self.excluded)
        return _ok(
            {
                "status": "claimed",
                "claim": self.claim,
                "turn_ends_in_s": self.turn_ends_in_s,
                "source": source,
            }
        )

    def _lost(self, arguments: dict[str, Any]) -> bool:
        named = (arguments["namespace"], arguments["name"], arguments["claim"])
        return named != ("team", "wiki", self.claim)

    def _stored(self, arguments: dict[str, Any]) -> ToolResult:
        if self._lost(arguments):
            return _refused("CLAIM_LOST")
        asked = arguments.get("document_ids") if self.reads_ids else None
        order = sorted((_sha(held), held) for held in (asked or self.copies) if held in self.copies)
        rest = [(address, held) for address, held in order if address > arguments["after"]]
        page = rest[: self.stored_page]
        items = [
            {
                "document_id": held,
                "revision": self.copies[held]["revision"],
                "content_sha256": self.copies[held]["sha"],
                "searchable": self.copies[held]["searchable"],
            }
            for _, held in page
        ]
        return _ok({"items": items, "next": page[-1][0] if len(rest) > len(page) else ""})

    def _put(self, arguments: dict[str, Any]) -> ToolResult:
        if self._lost(arguments):
            return _refused("CLAIM_LOST")
        text = arguments["payload"]
        if arguments["payload_encoding"] == "gzip":
            text = gzip.decompress(base64.b64decode(text, validate=True)).decode()
        assert _sha(text) == arguments["text_sha256"]
        key, revision = arguments["document_id"], arguments["revision"]
        held = self.copies.get(key)
        same = held is not None and (held["revision"], held["sha"]) == (revision, _sha(text))
        if len(text.encode()) > 4_000_000:
            return _ok({"status": "too_large", "source_uri": ""})
        if any(tag.casefold().startswith(_RESERVED) for tag in arguments["tags"]):
            return _refused("VALIDATION_FAILED")
        if key in self.excluded or (held is not None and held["searchable"] and same):
            return _ok({"status": "unchanged", "source_uri": "source://" + key})
        if held is None and len(self.copies) >= self.cap:
            return _ok({"status": "over_cap", "source_uri": ""})
        if self.over_budget:
            return _ok({"status": "over_budget", "source_uri": ""})
        self.hold(key, revision, text)
        self.copies[key]["text"] = text
        self.copies[key]["tags"] = arguments["tags"]
        self.copies[key]["mime_type"] = arguments["mime_type"]
        self.writes[key, revision] += 1
        return _ok({"status": "stored", "source_uri": "source://" + key})

    def _commit(self, arguments: dict[str, Any]) -> ToolResult:
        if self._lost(arguments):
            return _refused("CLAIM_LOST")
        seen = arguments["observations"]
        whole = (
            self.selection == "listed"
            and self.full
            and arguments["listing"] == "complete"
            and not arguments["error"]
            and arguments["counts"]["listed"] > 0
        )
        absent = [one for one in seen if one["kind"] == "absent"]
        if len(seen) > 40 or (absent and not whole):
            return _refused("VALIDATION_FAILED")
        if absent and self.holds_absent:
            self.held = arguments["counts"]["absent"]
            seen = [one for one in seen if one["kind"] != "absent"]
        retired = sum(self.copies.pop(one["document_id"], None) is not None for one in seen)
        self.checkpoint = arguments["checkpoint"]
        self.commits.append(arguments)
        if arguments["done"]:
            self.claim = ""
        answer = {"status": "ok", "next_due_s": 0, "source_id": "source-1", "retired": retired}
        if self.answers_held:
            answer["absent_held"] = self.held
        return _ok(answer)


class _Upstream:
    """A scripted reader. It lists its documents by id, `page_size` a page; a page's
    checkpoint is the index the next page starts at, and a listing that ended starts
    over. Only a call that starts the listing reads it whole."""

    def __init__(self, documents: dict[str, str], *, page_size: int = 2) -> None:
        self.documents = dict(documents)
        self.page_size = page_size
        # The pages one call lists at most; None for a call that lists to the end.
        self.pages_per_call: int | None = None
        # Whether the last page says the listing named every document, and whether a
        # listed and a fetched document carry a revision.
        self.complete = self.revisions = self.fetched_revisions = True
        # The code a document's fetch raises, and the ids `removed` answers `gone` for.
        self.fails: dict[str, str] = {}
        self.gone: set[str] = set()
        # The ids the listing's first page reports removed.
        self.listed_gone: list[str] = []
        self.titles: dict[str, str] = {}
        # The tags a document is fetched with, and what every fetched text is.
        self.tags: dict[str, tuple[str, ...]] = {}
        self.mime_type = "text/plain"
        self.link = "https://docs.example.test/"
        # The code the listing raises instead of a page, and the pages it lists first.
        self.listing_fails = ""
        self.pages_before_failing = 1
        self.fetched: list[str] = []
        self.asked: list[str] = []
        self.started: list[str | None] = []
        self.gate = _Gate()
        # What a fetch costs on the clock.
        self.clock: _Clock | None = None
        self.fetch_s = 0.0

    def revision(self, document_id: str) -> str:
        text = self.documents[document_id].encode(errors="backslashreplace")
        return "r-" + hashlib.sha256(text).hexdigest()[:12]

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        self.started.append(checkpoint)
        ids = sorted(self.documents)
        start = int(checkpoint or 0)
        if start >= len(ids):
            start = 0
        whole, pages = start == 0, 0
        while True:
            async with self.gate:
                if self.listing_fails and start >= self.pages_before_failing * self.page_size:
                    raise ReaderError(self.listing_fails)
            chunk = ids[start : start + self.page_size]
            start += len(chunk)
            last = start >= len(ids)
            items = [
                Listed(key, self.revision(key) if self.revisions else "", "", "Title of " + key, "")
                for key in chunk
            ]
            gone = self.listed_gone if start <= self.page_size else []
            pages += 1
            yield Page(items, gone, str(start), self.complete and last and whole, not last)
            if last or pages == self.pages_per_call:
                return

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        async with self.gate:
            self.fetched.append(document_id)
            if self.clock is not None:
                self.clock.t += self.fetch_s
            if document_id in self.fails:
                raise ReaderError(self.fails[document_id])
            return SyncDocument(
                id=document_id,
                title=self.titles.get(document_id, "Title of " + document_id),
                text=self.documents[document_id],
                link=self.link + document_id,
                revision=self.revision(document_id) if self.fetched_revisions else "",
                modified_at="2026-01-02T03:04:05+00:00",
                tags=self.tags.get(document_id, ()),
                mime_type=self.mime_type,
            )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        self.asked.append(document_id)
        return "gone" if document_id in self.gone else "unknown"


class _Backend:
    def __init__(self, reader: SourceReader) -> None:
        self.reader = reader
        self.refusal = ""
        self.bound = True
        self.bindings: list[SyncBinding] = []

    async def bind(self, binding: SyncBinding) -> SourceReader:
        self.bindings.append(binding)
        if self.refusal:
            raise ReaderError(self.refusal)
        return self.reader

    async def still_bound(self, binding: SyncBinding) -> bool:
        return self.bound


async def _turn(
    server: _Server,
    upstream: _Upstream | _Backend,
    *,
    limits: SyncLimits | None = None,
    clock: _Clock | None = None,
) -> TurnReport:
    """One turn of a new engine: `run_turn` keeps nothing between calls."""
    backend = upstream if isinstance(upstream, _Backend) else _Backend(upstream)
    return await run_turn(
        ToolCallerLoom(server.call_tool, org="acme", sleep=server.sleep),
        backend,
        readers=["mcp_mapped"],
        digests=["d" * 64],
        limits=limits or SyncLimits(),
        now=clock or _Clock(),
    )


@pytest.fixture(autouse=True)
def _no_unavailable_line_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "_unavailable_logged_at", None)
    monkeypatch.setattr(sync, "_claim_failed_logged_at", {})


def _four() -> _Upstream:
    return _Upstream({"a": "text a", "b": "text b, edited", "c": "text c", "d": "text d"})


@pytest.mark.parametrize("lean", [True, False])
async def test_a_turn_uploads_what_changed_and_skips_what_is_stored(lean: bool) -> None:
    upstream, server = _four(), _Server()
    server.lean = lean
    server.hold("a", upstream.revision("a"), "text a")
    server.hold("b", "r-before", "text b")
    # A copy with no live chunks has the listed revision and cannot be searched.
    server.hold("c", upstream.revision("c"), "text c", searchable=False)
    backend = _Backend(upstream)

    report = await _turn(server, backend)

    assert upstream.fetched == ["b", "c", "d"]
    assert [put["document_id"] for put in server.sent("put")] == ["b", "c", "d"]
    # Each page asks for its own documents; the listing's end reads every copy once.
    assert [name for name, _ in server.requests] == [
        "claim",
        "stored",
        "put",
        "commit",
        "stored",
        "put",
        "put",
        "commit",
        "stored",
        "commit",
    ]
    assert [asked.get("document_ids") for asked in server.sent("stored")] == [
        ["a", "b"],
        ["c", "d"],
        None,
    ]
    counts = {**_NO_COUNTS, "listed": 4, "uploaded": 3, "unchanged": 1}
    assert report == TurnReport("done", listing="complete", counts=counts)
    assert [(c["seq"], c["checkpoint"], c["done"]) for c in server.commits] == [
        (1, "2", False),
        (2, "4", False),
        (3, "4", True),
    ]
    assert server.commits[-1]["listing"] == "complete" and server.commits[-1]["counts"] == counts
    assert {key: copy["revision"] for key, copy in server.copies.items()} == {
        key: upstream.revision(key) for key in upstream.documents
    }
    assert all(copy["searchable"] for copy in server.copies.values())
    # The reader is bound to the source the claim answered, and to nothing else.
    assert backend.bindings == [
        SyncBinding(
            org="acme",
            namespace="team",
            name="wiki",
            source_id="source-1",
            reader="mcp_mapped",
            profile_digest="d" * 64,
            ref="docs",
            generation=3,
            selection="listed",
            changed_since=False,
            items=("space",),
        )
    ]


async def test_a_listing_without_revisions_fetches_and_uploads_only_what_changed() -> None:
    upstream, server = _four(), _Server(selection="selected")
    upstream.revisions = upstream.complete = False
    server.hold("a", upstream.revision("a"), "text a")
    server.hold("b", "r-1", "an earlier text b")
    server.hold("z", "r-1", "text z")
    server.stored_page = 1  # an answer is read page by page

    report = await _turn(server, upstream)

    assert upstream.fetched == ["a", "b", "c", "d"]
    assert [put["document_id"] for put in server.sent("put")] == ["b", "c", "d"]
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 3, "unchanged": 1}
    assert [(page["document_ids"], page["after"]) for page in server.sent("stored")] == [
        (["a", "b"], ""),
        (["a", "b"], min(_sha("a"), _sha("b"))),
        (["c", "d"], ""),
    ]
    # A selected source's listing names its items: it ends, and proves no absence.
    assert report.listing == "complete" and "z" in server.copies


def _hold_unlisted(server: _Server, count: int) -> None:
    """`count` copies of documents no listing names."""
    for n in range(count):
        server.hold(f"held-{n:05d}", "r-1", "text")


def _asked(server: _Server) -> list[tuple[list[str] | None, str]]:
    """The ids and the cursor of each `stored` call; None for a call that named no id."""
    return [(sent.get("document_ids"), sent["after"]) for sent in server.sent("stored")]


async def test_a_cut_turn_asks_only_for_the_ids_it_lists() -> None:
    """Fails when a turn that lists 40 documents of a source holding 10,000 copies sends
    more than one `stored` call, or one that does not name those 40."""
    upstream = _Upstream({f"doc-{n:03d}": "text" for n in range(80)}, page_size=40)
    upstream.pages_per_call = 1  # the reader stops after one page
    server = _Server()
    server.cap = 20_000
    _hold_unlisted(server, 10_000)
    listed = sorted(upstream.documents)[:40]
    for key in listed[:20]:
        server.hold(key, upstream.revision(key), "text")

    report = await _turn(server, upstream)

    assert _asked(server) == [(listed, "")]
    assert (report.outcome, report.listing) == ("done", "partial")
    assert report.counts == {**_NO_COUNTS, "listed": 40, "uploaded": 20, "unchanged": 20}
    assert upstream.fetched == listed[20:] and len(server.copies) == 10_040


async def test_the_whole_list_is_read_once_in_the_turn_that_completes_a_full_listing() -> None:
    """Fails when the turn that ends a full listing of a `listed` source reads every copy
    more than once or before the listing's end, or when a turn that ends no such listing
    reads every copy at all."""
    upstream, server = _Upstream({key: "text " + key for key in "abcdef"}), _Server()
    _hold_unlisted(server, 1_200)

    report = await _turn(server, upstream)

    asked = _asked(server)
    assert [ids for ids, _ in asked] == [["a", "b"], ["c", "d"], ["e", "f"], None, None, None]
    # One pass over the 1,206 copies, 500 a page, after the last page of the listing.
    cursors = [after for _, after in asked[3:]]
    assert cursors[0] == "" and cursors == sorted(cursors) and len(set(cursors)) == 3
    names = [name for name, _ in server.requests]
    first = len(names) - 1 - names[::-1].index("put") + 2  # past the last page's commit
    assert names[first - 1 : first + 3] == ["commit", "stored", "stored", "stored"]
    assert server.requests[first - 1][1]["checkpoint"] == "6"
    assert set(names[first + 3 :]) == {"commit"}
    assert report.listing == "complete" and report.retired == 1_200

    # A listing the reader cut, one that is not full, and a `selected` source's: no
    # turn reads every copy.
    for cut, full, selection in (
        (2, True, "listed"),
        (None, False, "listed"),
        (None, True, "selected"),
    ):
        upstream = _Upstream({key: "text " + key for key in "abcdef"})
        upstream.pages_per_call = cut
        server = _Server(full=full, selection=selection)
        _hold_unlisted(server, 1_200)
        await _turn(server, upstream)
        assert all(ids is not None and after == "" for ids, after in _asked(server))
        assert len(_asked(server)) == (cut or 3) and server.observed() == []


async def test_absent_is_still_computed_from_the_whole_list() -> None:
    """Fails when a copy no page asked about is not reported absent after a full listing
    that ended, or when a copy the turn listed or uploaded is."""
    upstream, server = _four(), _Server()
    _hold_unlisted(server, 600)  # more than one page of the whole list
    server.hold("a", upstream.revision("a"), "text a")

    report = await _turn(server, upstream)

    assert sorted(server.observed()) == [(f"held-{n:05d}", "absent") for n in range(600)]
    assert sorted(server.copies) == ["a", "b", "c", "d"] and report.retired == 600
    counted = {"listed": 4, "uploaded": 3, "unchanged": 1, "absent": 600}
    assert report.counts == {**_NO_COUNTS, **counted}
    # No page asked about a copy it did not list.
    assert [ids for ids, _ in _asked(server)] == [["a", "b"], ["c", "d"], None, None]


async def test_an_answer_that_ignored_the_ids_is_read_as_the_whole_list() -> None:
    """Fails when, against a server that does not read `document_ids`, a document the
    source holds is fetched or uploaded again, a removal of a held copy is not reported,
    or every copy is read more than once in the turn."""
    for unlisted, pages in ((1_200, 3), (3, 1)):
        upstream = _Upstream({f"doc-{n:02d}": "text" for n in range(6)})
        upstream.listed_gone = ["held-00001"]
        server = _Server(full=False)
        server.reads_ids = False
        _hold_unlisted(server, unlisted)
        for key in upstream.documents:
            server.hold(key, upstream.revision(key), "text")

        report = await _turn(server, upstream)

        assert upstream.fetched == [] and server.sent("put") == []
        assert report.counts == {**_NO_COUNTS, "listed": 6, "unchanged": 6}
        assert server.observed() == [("held-00001", "gone")] and report.retired == 1
        # The first answer held a copy the call did not name: every copy is read once,
        # and the two pages that follow ask for nothing.
        asked = _asked(server)
        assert asked[0] == (["doc-00", "doc-01", "held-00001"], "")
        assert [ids for ids, _ in asked[1:]] == [None] * pages
        assert (report.outcome, report.error, report.listing) == ("done", "", "complete")


async def test_a_page_of_more_ids_than_a_call_takes_asks_in_calls_of_500() -> None:
    """Fails when a listing page of more than 500 documents is asked for in one call the
    op refuses, an id is asked for twice, or an id the op refuses is asked for."""
    upstream = _Upstream({f"doc-{n:04d}": "text" for n in range(1_100)}, page_size=1_100)
    upstream.listed_gone = ["doc-0000", "gone-1"]
    server = _Server(selection="selected")
    for key in upstream.documents:
        server.hold(key, upstream.revision(key), "text")
    # An id longer than a host id may be has no copy; its fetch is refused here.
    upstream.documents["x" * 2_049] = "text"
    upstream.fails = {"x" * 2_049: "denied"}

    report = await _turn(server, upstream)

    named = sorted(key for key in upstream.documents if len(key) <= 2_048)
    assert [ids for ids, _ in _asked(server)] == [
        named[:500],
        named[500:1_000],
        [*named[1_000:], "gone-1"],
    ]
    assert report.counts == {**_NO_COUNTS, "listed": 1_101, "unchanged": 1_100, "failed": 1}
    assert server.observed() == [("doc-0000", "gone")]


async def test_a_listing_cut_mid_page_resumes_without_reading_the_whole_source() -> None:
    """Fails when a turn that resumes a listing, after a turn cut inside a page and
    after the reader failed on the third page, pages every copy of the source or asks
    for a document outside the pages it lists."""
    upstream = _Upstream({f"doc-{n:02d}": "text" for n in range(8)})  # four pages of two
    upstream.listing_fails, upstream.pages_before_failing = "timeout", 2
    server = _Server()
    _hold_unlisted(server, 1_200)

    cut = await _turn(server, upstream, limits=SyncLimits(documents_per_turn=3))
    assert (cut.error, cut.listing, server.checkpoint) == ("", "partial", "2")
    failed = await _turn(server, upstream)
    assert (failed.error, failed.listing, server.checkpoint) == ("timeout", "partial", "4")
    upstream.listing_fails = ""
    report = await _turn(server, upstream)

    assert upstream.started == [None, "2", "4"]
    assert (report.error, report.listing) == ("", "complete")
    ids = sorted(upstream.documents)
    # One call a page listed, each for that page's two documents: 1,200 copies are
    # never paged.
    assert _asked(server) == [
        (ids[0:2], ""),
        (ids[2:4], ""),
        (ids[2:4], ""),
        (ids[4:6], ""),
        (ids[6:8], ""),
    ]
    assert set(server.writes.values()) == {1} and len(server.writes) == 8
    assert server.observed() == [] and len(server.copies) == 1_208


async def test_the_engine_sends_one_op_at_a_time() -> None:
    upstream, server = _four(), _Server()
    upstream.gate = server.gate  # reader calls and ops share one count

    await _turn(server, upstream)

    assert len(server.requests) > 4 and upstream.fetched
    assert server.gate.most == 1


async def test_the_engine_writes_no_file(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream, server = _four(), _Server()
    upstream.documents["big"] = "a long line of text\n" * 8_000  # sent as a gzip member
    opened: list[object] = []

    def refuse(*args: object, **_: object) -> None:
        opened.append(args[0])
        raise AssertionError("the engine opened a file")

    for owner, name in ((builtins, "open"), (io, "open"), (os, "open"), (os, "mkdir")):
        monkeypatch.setattr(owner, name, refuse)
    report = await _turn(server, upstream)
    monkeypatch.undo()

    assert report.counts["uploaded"] == 5 and opened == []


async def test_no_secret_claim_or_text_reaches_a_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    upstream, server = _four(), _Server()
    server.hold("d", "r-before", "text d")
    upstream.fails = {"b": "protocol", "d": "denied"}
    await _turn(server, upstream)
    # A turn that loses its claim, one that ends on an error, and a server without the ops.
    server.scripted["put"] = [_refused("CLAIM_LOST")]
    upstream.documents["e"] = "text e"
    await _turn(server, upstream)
    upstream.fails = {"b": "reconnect_required"}
    await _turn(server, upstream)
    server.serves = False
    await _turn(server, upstream)

    records = [record for record in caplog.records if record.name.startswith("loom_source")]
    assert server.claims == 3 and len(records) == 4
    logged = "\n".join(f"{record.getMessage()} {record.args!r}" for record in records)
    for secret in ("secret-claim", "Title of", "text ", "docs.example.test"):
        assert secret not in logged


async def test_a_turn_stops_at_its_document_bound_and_commits_partial() -> None:
    upstream, server = _Upstream({key: "text " + key for key in "abcde"}), _Server()

    report = await _turn(server, upstream, limits=SyncLimits(documents_per_turn=3))

    assert [put["document_id"] for put in server.sent("put")] == ["a", "b", "c"]
    assert report.outcome == "done" and report.listing == "partial" and report.error == ""
    # The page that was cut is not committed: the next turn lists it again.
    last = server.commits[-1]
    assert (last["done"], last["listing"], last["checkpoint"], last["error"]) == (
        True,
        "partial",
        "2",
        "",
    )
    again = await _turn(server, upstream, limits=SyncLimits(documents_per_turn=3))
    assert upstream.started == [None, "2"] and upstream.fetched == list("abcde")
    assert again.listing == "complete" and len(server.copies) == 5


async def test_a_turn_stops_reading_before_its_claim_ends() -> None:
    upstream, server, clock = (
        _Upstream({key: "text " + key for key in "abcde"}),
        _Server(),
        _Clock(),
    )
    server.turn_ends_in_s = 100  # reading stops 30 s before that
    upstream.clock, upstream.fetch_s = clock, 40.0

    report = await _turn(server, upstream, clock=clock)

    assert upstream.fetched == ["a", "b"]
    assert report.listing == "partial" and report.error == "" and server.commits[-1]["done"]


@pytest.mark.parametrize("reads_ids", [True, False])
async def test_a_read_of_every_copy_stops_before_the_claim_ends(reads_ids: bool) -> None:
    """Fails when the read of every copy goes on past the turn's deadline, at the end of
    a full listing or against a server that does not read `document_ids`: the claim
    ends inside the read and the turn's last commit is refused."""
    upstream, server, clock = _four(), _Server(), _Clock()
    server.turn_ends_in_s = 100  # reading stops 30 s before that
    server.reads_ids = reads_ids
    _hold_unlisted(server, 1_200)  # three pages of every copy
    for key in upstream.documents:
        server.hold(key, upstream.revision(key), upstream.documents[key])

    def spend(op: str, arguments: dict[str, Any]) -> None:
        # A page of every copy costs 40 s, and a claim past its end is lost.
        if op == "stored" and "document_ids" not in arguments:
            clock.t += 40.0
        if clock.t >= server.turn_ends_in_s:
            server.claim = ""

    server.seam = spend
    report = await _turn(server, upstream, clock=clock)

    # Two of the three pages: the second ends past the deadline and inside the claim.
    assert [ids for ids, _ in _asked(server)].count(None) == 2
    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    assert server.commits[-1]["done"] and server.observed() == []

    # The next turn has the time to read every copy, and reports what no page listed.
    server.seam = None
    report = await _turn(server, upstream, clock=clock)
    assert (report.outcome, report.listing, report.retired) == ("done", "complete", 1_200)
    assert sorted(server.copies) == ["a", "b", "c", "d"]


@pytest.mark.parametrize(
    "listing", ["not full", "selected", "undeclared", "cut", "empty", "failed", "resumed"]
)
async def test_absence_from_a_partial_or_empty_listing_reports_nothing(listing: str) -> None:
    upstream = _four()
    server = _Server(
        full=listing != "not full", selection="selected" if listing == "selected" else "listed"
    )
    for key in ("a", "b", "old"):
        server.hold(key, upstream.revision("a"), "text")
    if listing == "undeclared":
        upstream.complete = False  # the listing does not say it names every document
    if listing == "empty":
        upstream.documents = {}  # a lost scope may list nothing
    if listing == "failed":
        upstream.listing_fails = "timeout"
    if listing == "resumed":
        # The pages before the checkpoint named `a` and `b` to an earlier turn.
        server.checkpoint = "2"

    limits = SyncLimits(documents_per_turn=1 if listing == "cut" else 40)
    report = await _turn(server, upstream, limits=limits)

    assert (report.outcome, report.error) == ("done", "timeout" if listing == "failed" else "")
    assert server.commits[-1]["done"]
    assert server.observed() == [] and report.retired == 0
    assert {"a", "b", "old"} <= set(server.copies)


async def test_absent_is_reported_only_after_a_full_complete_listing() -> None:
    upstream, server = _four(), _Server()
    for n in range(45):
        server.hold(f"old-{n:02d}", "r-1", "text")
    server.hold("a", upstream.revision("a"), "text a")

    report = await _turn(server, upstream)

    assert sorted(server.observed()) == [(f"old-{n:02d}", "absent") for n in range(45)]
    # At most 40 a commit, each one declaring the listing complete.
    reporting = [commit for commit in server.commits if commit["observations"]]
    assert [len(commit["observations"]) for commit in reporting] == [40, 5]
    assert all(commit["listing"] == "complete" and not commit["done"] for commit in reporting)
    assert sorted(server.copies) == ["a", "b", "c", "d"]
    assert report.retired == 45 and report.listing == "complete"
    # The two commits of the listing's pages declare no total; every commit after the
    # listing completed, the last included, declares every copy the listing lacks.
    assert [commit["counts"]["absent"] for commit in server.commits] == [0, 0, 45, 45, 45]
    assert report.counts["absent"] == 45


@pytest.mark.parametrize("answers_held", [True, False])
async def test_a_held_retirement_sends_no_further_absent_observation(answers_held: bool) -> None:
    """Fails when the engine goes on reporting copies absent after the server answered
    that it holds them, ends that turn as anything but a complete listing without an
    error, or stops sending them to a server whose answer has no `absent_held`."""
    upstream, server = _four(), _Server()
    server.holds_absent, server.answers_held = answers_held, answers_held
    for n in range(90):
        server.hold(f"old-{n:02d}", "r-1", "text")

    report = await _turn(server, upstream)

    reporting = [commit for commit in server.commits if commit["observations"]]
    last = server.commits[-1]
    assert (last["done"], last["listing"], last["error"]) == (True, "complete", "")
    assert last["counts"]["absent"] == 90 and report.counts["absent"] == 90
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    if answers_held:
        assert [len(commit["observations"]) for commit in reporting] == [40]
        assert len(server.copies) == 94 and report.retired == 0
    else:
        assert [len(commit["observations"]) for commit in reporting] == [40, 40, 10]
        assert sorted(server.copies) == ["a", "b", "c", "d"] and report.retired == 90


async def test_a_later_full_turn_reports_what_left_the_listing() -> None:
    upstream, server = _four(), _Server()
    first = await _turn(server, upstream)
    assert first.listing == "complete" and server.checkpoint == "4"
    del upstream.documents["b"]

    report = await _turn(server, upstream)

    # The claim answers the checkpoint the last listing ended on: the reader starts
    # over, and reads the listing whole.
    assert upstream.started == [None, "4"]
    assert server.observed() == [("b", "absent")] and report.retired == 1
    assert sorted(server.copies) == ["a", "c", "d"] and report.listing == "complete"


async def test_a_listing_the_reader_cut_is_committed_partial_and_goes_on_next_turn() -> None:
    upstream, server = _Upstream({key: "text " + key for key in "abcdef"}), _Server()
    upstream.pages_per_call = 2  # the reader stops at its own page bound
    server.hold("old", "r-1", "text")

    report = await _turn(server, upstream)

    # More is left, so the turn is partial and the next one is due at once.
    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    last = server.commits[-1]
    assert (last["done"], last["listing"], last["checkpoint"]) == (True, "partial", "4")
    again = await _turn(server, upstream)
    assert upstream.started == [None, "4"] and upstream.fetched == list("abcdef")
    assert again.listing == "complete" and server.commits[-1]["checkpoint"] == "6"
    # Neither call read the listing whole: nothing is reported absent.
    assert server.observed() == [] and "old" in server.copies


async def test_gone_and_denied_are_reported_for_the_copy_the_upstream_answered_about() -> None:
    upstream, server = _four(), _Server(full=False)
    for key in ("a", "b", "c", "e"):
        server.hold(key, "r-before", "text")
    upstream.fails = {"a": "protocol", "b": "denied", "c": "protocol", "d": "denied"}
    upstream.gone = {"a"}
    upstream.listed_gone = ["e", "never-held"]

    report = await _turn(server, upstream)

    # `c` failed and is not known gone; `d` was denied and `never-held` reported removed,
    # and neither has a copy to retire.
    assert server.observed() == [("e", "gone"), ("a", "gone"), ("b", "denied")]
    assert upstream.asked == ["a", "c"]
    assert sorted(server.copies) == ["c"] and report.retired == 3
    assert report.counts == {**_NO_COUNTS, "listed": 4, "failed": 3}
    assert report.error == "" and report.listing == "complete"


async def test_text_that_is_not_utf8_counts_one_document() -> None:
    upstream, server = _four(), _Server()
    upstream.documents["b"] = "half a pair \ud83d"

    report = await _turn(server, upstream)

    assert sorted(server.copies) == ["a", "c", "d"]
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 3, "failed": 1}
    assert report.error == "" and report.listing == "complete"


async def test_a_document_without_a_revision_is_never_taken_as_stored() -> None:
    upstream, server = _four(), _Server()
    upstream.revisions = upstream.fetched_revisions = False
    server.hold("a", "", "an earlier text")

    report = await _turn(server, upstream)

    assert report.counts["uploaded"] == 4 and server.copies["a"]["text"] == "text a"


async def test_a_pages_checkpoint_is_committed_with_its_last_observation() -> None:
    upstream = _Upstream({f"doc-{n:02d}": "text" for n in range(45)}, page_size=45)
    server = _Server(full=False)
    for key in upstream.documents:
        server.hold(key, "r-before", "text")
    upstream.fails = dict.fromkeys(upstream.documents, "denied")

    report = await _turn(server, upstream)

    # The cursor passes the page only with the last of its removals.
    assert [(len(c["observations"]), c["checkpoint"], c["done"]) for c in server.commits] == [
        (40, "", False),
        (5, "45", False),
        (0, "45", True),
    ]
    assert report.retired == 45 and server.copies == {}

    # A page commit that does not land leaves the cursor before its page: the last
    # commit keeps the checkpoint the turn started from, so the next turn lists the
    # page, and reports its removals, again.
    for refusals, error in (
        ([_refused("VALIDATION_FAILED")], "internal"),
        ([_refused("RATE_LIMITED", retry_after_s=2)] * 2, ""),
    ):
        upstream, server = _four(), _Server(full=False)
        server.checkpoint = "2"
        for key in ("c", "d"):
            server.hold(key, "r-before", "text")
        upstream.fails = {"c": "denied", "d": "denied"}
        server.scripted["commit"] = list(refusals)

        report = await _turn(server, upstream)

        page = server.sent("commit")[0]
        assert (len(page["observations"]), page["checkpoint"]) == (2, "4")
        assert (report.outcome, report.error, report.listing) == ("done", error, "partial")
        assert [(c["observations"], c["checkpoint"], c["done"]) for c in server.commits] == [
            ([], "2", True)
        ]
        assert sorted(server.copies) == ["c", "d"] and report.retired == 0


async def test_a_document_that_fails_every_turn_does_not_stop_the_others() -> None:
    upstream, server = _four(), _Server()
    upstream.fails = {"b": "protocol"}

    for uploaded in (3, 0):
        report = await _turn(server, upstream)
        assert report.outcome == "done" and report.error == "" and report.listing == "complete"
        assert report.counts["failed"] == 1 and report.counts["uploaded"] == uploaded
    assert sorted(server.copies) == ["a", "c", "d"]


async def test_the_upload_sends_the_readers_media_type_and_tags() -> None:
    """Fails when a put declares another media type than the reader's document, drops
    or reorders its tags, or a document without tags sends any."""
    upstream, server = _four(), _Server()
    upstream.mime_type = "text/markdown"
    upstream.tags = {"a": ("label:tides", "state:open"), "c": ("state:closed",)}

    report = await _turn(server, upstream)

    assert report.outcome == "done" and report.counts["uploaded"] == 4
    assert [(put["document_id"], put["mime_type"], put["tags"]) for put in server.sent("put")] == [
        ("a", "text/markdown", ["label:tides", "state:open"]),
        ("b", "text/markdown", []),
        ("c", "text/markdown", ["state:closed"]),
        ("d", "text/markdown", []),
    ]
    assert server.copies["a"]["tags"] == ["label:tides", "state:open"]
    # A reader that says nothing of its text sends plain text.
    plain = SyncDocument(id="a", title="", text="text a", link="", revision="r", modified_at="")
    assert (sync._upload(plain)["mime_type"], sync._upload(plain)["tags"]) == ("text/plain", [])


async def test_a_refused_tag_fails_one_document_and_the_turn_goes_on() -> None:
    """Fails when a put the server refuses for a tag ends the turn, is counted as
    anything but one failed document, or keeps the documents after it from uploading."""
    upstream, server = _four(), _Server()
    upstream.tags = {"b": ("label:tides", "source:forged"), "c": ("label:tides",)}

    report = await _turn(server, upstream)

    assert report.outcome == "done" and report.error == "" and report.listing == "complete"
    counts = {**_NO_COUNTS, "listed": 4, "uploaded": 3, "failed": 1}
    assert report.counts == counts and server.commits[-1]["counts"] == counts
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b", "c", "d"]
    assert sorted(server.copies) == ["a", "c", "d"]
    assert server.copies["c"]["tags"] == ["label:tides"]


async def test_a_document_over_the_channel_request_cap_is_counted_and_the_turn_goes_on() -> None:
    upstream, server = _four(), _Server()
    upstream.documents["b"] = "".join(_sha(str(n)) for n in range(100))  # 6,400 characters
    upstream.documents["c"] = "a long line of text\n" * 8_000  # 160,000 bytes, small as gzip

    report = await _turn(server, upstream, limits=SyncLimits(max_put_bytes=4_000))

    puts = server.sent("put")
    assert [(put["document_id"], put["payload_encoding"]) for put in puts] == [
        ("a", "identity"),
        ("c", "gzip"),
        ("d", "identity"),
    ]
    assert all(len(json.dumps(put)) <= 4_000 for put in puts)
    assert server.copies["c"]["text"] == upstream.documents["c"]
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 3, "too_large": 1}
    assert report.error == "" and report.listing == "complete"


async def test_restart_resumes_from_the_committed_checkpoint() -> None:
    upstream, server = _Upstream({key: "text " + key for key in "abcdef"}), _Server()

    def die(op: str, arguments: dict[str, Any]) -> None:
        if op == "put" and arguments["document_id"] == "d":
            raise _Crash

    server.seam = die
    with pytest.raises(_Crash):
        await _turn(server, upstream)
    # Page one was committed; `c` and `d` were put and their page was not.
    assert server.checkpoint == "2" and sorted(server.copies) == ["a", "b", "c", "d"]
    server.seam = None

    report = await _turn(server, upstream)

    assert upstream.started == [None, "2"]
    assert upstream.fetched == list("abcdef")  # nothing is read a second time
    assert set(server.writes.values()) == {1} and len(server.writes) == 6
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 2, "unchanged": 2}
    # A copy the answer for its page did not show is put again and answers
    # `unchanged`: nothing is written twice.
    server.checkpoint = ""

    def shown(*keys: str) -> ToolResult:
        items = [
            {
                "document_id": key,
                "revision": server.copies[key]["revision"],
                "content_sha256": server.copies[key]["sha"],
                "searchable": True,
            }
            for key in keys
        ]
        return _ok({"items": items, "next": ""})

    server.scripted["stored"] = [shown("a", "b"), shown("c", "d"), shown("e")]
    puts = len(server.sent("put"))
    late = await _turn(server, upstream)
    assert [put["document_id"] for put in server.sent("put")[puts:]] == ["f"]
    assert late.counts == {**_NO_COUNTS, "listed": 6, "unchanged": 6}
    assert set(server.writes.values()) == {1}


async def test_a_lost_claim_sends_no_further_op() -> None:
    upstream, server = _four(), _Server()
    for op in ("stored", "put", "commit"):
        server.scripted[op] = [_refused("CLAIM_LOST")]
        before = len(server.requests)

        report = await _turn(server, upstream)

        sent = [name for name, _ in server.requests[before:]]
        assert report.outcome == "lost" and sent[-1] == op and sent.count(op) == 1
        server.copies.clear()
    # The last commit of a turn can lose the claim too.
    server.scripted["commit"] = [_ok({"status": "ok"}), _ok({"status": "ok"})]
    server.scripted["commit"].append(_refused("CLAIM_LOST"))
    before = len(server.requests)
    assert (await _turn(server, upstream)).outcome == "lost"
    assert [name for name, _ in server.requests[before:]][-1] == "commit"


_ENDS_THE_TURN = (
    "reconnect_required",
    "access_revoked",
    "mapping_changed",
    "tool_not_allowed",
    "server_off",
    "rate_limited",
    "upstream_unavailable",
    "timeout",
)


@pytest.mark.parametrize("code", [*_ENDS_THE_TURN, "protocol", "too_large", "denied"])
async def test_each_reader_error_ends_the_turn_or_counts_one_document(code: str) -> None:
    upstream, server = _four(), _Server()
    upstream.fails = {"b": code}

    report = await _turn(server, upstream)

    last = server.commits[-1]
    assert report.outcome == "done" and last["done"]
    if code in _ENDS_THE_TURN:
        assert upstream.fetched == ["a", "b"]
        assert (report.error, report.listing) == (code, "partial")
        assert (last["error"], last["listing"], last["checkpoint"]) == (code, "partial", "")
        assert sorted(server.copies) == ["a"] and server.observed() == []
    else:
        assert upstream.fetched == ["a", "b", "c", "d"]
        assert (report.error, report.listing) == ("", "complete")
        counted = "too_large" if code == "too_large" else "failed"
        assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 3, counted: 1}


@pytest.mark.parametrize(
    ("raised", "committed"),
    [(code, code) for code in (*_ENDS_THE_TURN, "protocol")] + [("denied", "protocol")],
)
async def test_a_refused_binding_or_a_failed_listing_is_the_turns_error(
    raised: str, committed: str
) -> None:
    upstream, server = _four(), _Server()
    backend = _Backend(upstream)
    backend.refusal = raised

    report = await _turn(server, backend)

    # Nothing is read: not the upstream, and not what the source holds.
    assert [name for name, _ in server.requests] == ["claim", "commit"]
    assert upstream.started == [] and upstream.fetched == []
    assert (report.outcome, report.error) == ("done", committed)
    assert (server.commits[0]["done"], server.commits[0]["error"]) == (True, committed)

    backend.refusal, upstream.listing_fails = "", raised
    report = await _turn(server, backend)
    assert (report.error, report.listing) == (committed, "partial")
    # The first page was committed before the listing failed.
    assert server.commits[-1]["checkpoint"] == "2" and sorted(server.copies) == ["a", "b"]


async def test_a_binding_that_no_longer_holds_stops_the_turn_before_a_put() -> None:
    upstream, server = _four(), _Server()
    backend = _Backend(upstream)
    backend.bound = False

    report = await _turn(server, backend)

    assert server.sent("put") == [] and upstream.fetched == ["a"]
    assert report.error == "reconnect_required" and server.commits[-1]["done"]


async def test_over_cap_and_over_budget_are_counts_and_never_a_turn_error() -> None:
    upstream, server = _four(), _Server()
    server.hold("d", "r-before", "text d")
    server.cap = 2  # `d` is held: one new address fits

    report = await _turn(server, upstream)

    # After the first `over_cap` no new address is sent; the update of `d` is.
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b", "d"]
    assert upstream.fetched == ["a", "b", "d"]
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 2, "over_cap": 2}
    assert (report.outcome, report.error, report.listing) == ("done", "", "complete")

    upstream, server = _four(), _Server(full=False)
    server.hold("c", "r-before", "text c")
    server.hold("d", "r-before", "text d")
    upstream.fails, upstream.gone = {"d": "protocol"}, {"d"}
    server.over_budget = True

    report = await _turn(server, upstream)

    # After the first `over_budget` no put is sent; a removal still is.
    assert [put["document_id"] for put in server.sent("put")] == ["a"]
    assert report.counts == {**_NO_COUNTS, "listed": 4, "over_budget": 3}
    assert server.observed() == [("d", "gone")]
    assert (report.outcome, report.error, report.listing) == ("done", "", "complete")


async def test_a_failed_channel_to_the_server_is_never_committed_as_the_upstreams() -> None:
    upstream, server = _four(), _Server()
    server.unreachable = True

    report = await _turn(server, upstream)

    assert report == TurnReport("none", retry_after_s=sync.POLL_INTERVAL_S)
    assert upstream.started == []

    def cut(op: str, arguments: dict[str, Any]) -> None:
        server.unreachable = op == "put"

    server.unreachable, server.seam = False, cut
    report = await _turn(server, upstream)
    # The channel went after the first put: the turn stops and its claim ends by age.
    assert report.outcome == "stopped" and sorted(server.copies) == ["a"]
    assert server.commits == [] and upstream.fetched == ["a", "b"]


async def test_an_answer_the_engine_does_not_know_ends_the_turn_with_internal() -> None:
    for op, answer in (
        ("put", _ok({"status": "merged", "source_uri": ""})),
        ("put", _refused("BACKEND_UNAVAILABLE")),
        ("stored", ToolResult(None, ["no structured content"], False)),
        ("stored", _ok({"items": [{"document_id": "a"}], "next": ""})),
    ):
        upstream, server = _four(), _Server()
        server.scripted[op] = [answer]

        report = await _turn(server, upstream)

        assert (report.outcome, report.error, report.listing) == ("done", "internal", "partial")
        assert server.commits[-1]["error"] == "internal" and server.copies == {}
    # A put the server refuses for its own document counts that document.
    upstream, server = _four(), _Server()
    server.scripted["put"] = [_refused("SOURCE_ADDRESS_TAKEN"), _refused("VALIDATION_FAILED")]
    report = await _turn(server, upstream)
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 2, "failed": 2}
    assert (report.error, report.listing) == ("", "complete")


@pytest.mark.parametrize("code", ["RATE_LIMITED", "MODEL_CALL_DEFERRED"])
async def test_a_rate_limit_answer_is_waited_out_once_then_the_turn_ends(code: str) -> None:
    upstream, server = _four(), _Server()
    server.scripted["put"] = [_refused(code, retry_after_s=2)]

    report = await _turn(server, upstream)

    assert server.waits == [2] and len(server.sent("put")) == 5
    assert report.counts["uploaded"] == 4 and report.listing == "complete"

    upstream, server = _four(), _Server()
    server.scripted["put"] = [_refused(code, retry_after_s=2)] * 2
    report = await _turn(server, upstream)
    # The second answer ends the turn without an error: the next one goes on, after
    # the wait the answer asked.
    assert server.waits == [2] and server.copies == {}
    assert (report.outcome, report.error, report.listing) == ("done", "", "partial")
    assert server.commits[-1]["done"] and server.commits[-1]["checkpoint"] == ""
    assert report.retry_after_s == 2

    # A hint too long to wait out ends the turn at once, and an answer that names no
    # wait asks for the engine's own.
    for hint, asked in (({"retry_after_s": 3_600}, 3_600), ({}, sync.POLL_INTERVAL_S)):
        upstream, server = _four(), _Server()
        server.scripted["stored"] = [_refused(code, **hint)]
        report = await _turn(server, upstream)
        assert server.waits == [] and (report.outcome, report.listing) == ("done", "partial")
        assert report.retry_after_s == asked

    # A turn the server did not pace asks for no wait.
    assert (await _turn(_Server(), _four())).retry_after_s == 0


async def test_a_claim_that_fails_is_logged_once_a_day_by_its_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    upstream, server, clock = _four(), _Server(), _Clock()

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name.startswith("loom_source")]

    # A worker whose every claim fails is not an idle one: its log says so.
    server.unreachable = True
    for at, logged in ((0.0, 1), (60.0, 1), (86_399.0, 1), (86_400.0, 2)):
        clock.t = at
        report = await _turn(server, upstream, clock=clock)
        assert report == TurnReport("none", retry_after_s=sync.POLL_INTERVAL_S)
        assert lines() == ["source claim failed: code=UNAVAILABLE"] * logged

    # Another code is another line, and the server's own words are in neither.
    server.unreachable = False
    for _ in range(2):
        server.scripted["claim"] = [_refused("AUTH_INVALID", message="token expired at noon")]
        await _turn(server, upstream, clock=clock)
    assert lines()[2:] == ["source claim failed: code=AUTH_INVALID"]
    assert server.sent("stored") == [] and upstream.started == []


async def test_the_engine_is_quiet_against_a_server_without_the_ops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    upstream, server, clock = _four(), _Server(), _Clock()
    server.serves = False

    for at, lines in ((0.0, 1), (3_600.0, 1), (86_399.0, 1), (86_400.0, 2)):
        clock.t = at
        report = await _turn(server, upstream, clock=clock)
        assert report == TurnReport("unavailable", retry_after_s=sync.POLL_INTERVAL_S)
        assert len([r for r in caplog.records if r.name.startswith("loom_source")]) == lines
    assert server.requests == [] and upstream.started == []

    # A server with nothing due answers the wait and the sources that need a person.
    server.serves, server.due = True, False
    report = await _turn(server, upstream)
    assert report == TurnReport(
        "none",
        retry_after_s=45,
        attention=[{"namespace": "team", "name": "wiki", "status": "blocked", "reason": "x"}],
    )
    assert [name for name, _ in server.requests] == ["claim"]


@pytest.mark.parametrize("op", ["stored", "put", "commit"])
async def test_an_op_a_build_does_not_serve_stops_the_turn_without_its_last_commit(op: str) -> None:
    # During a rolling upgrade one build serves the claim and an older one a later op.
    upstream, server = _four(), _Server()
    server.scripted[op] = [_refused("UNKNOWN_OP")]

    report = await _turn(server, upstream)

    sent = [name for name, _ in server.requests]
    assert report.outcome == "stopped" and sent[-1] == op and sent.count(op) == 1
    # Nothing records the source as failed: the claim ends by its age.
    assert server.commits == []


async def test_a_page_commit_stays_when_a_later_op_is_one_a_build_does_not_serve() -> None:
    upstream, server = _four(), _Server()
    for key in ("a", "b"):  # the first page needs no upload: its commit follows `stored`
        server.hold(key, upstream.revision(key), upstream.documents[key])
    server.scripted["put"] = [_refused("UNKNOWN_OP")]  # the second page's first upload

    report = await _turn(server, upstream)

    assert report.outcome == "stopped" and server.requests[-1][0] == "put"
    # The first page's commit landed, and no commit ends the turn.
    assert [(c["checkpoint"], c["done"]) for c in server.commits] == [("2", False)]
    assert server.checkpoint == "2" and server.claim


def _imports(package: Path, module: Path) -> set[str]:
    """The package's own modules `module` imports, as paths from the package root."""
    here = module.parent.relative_to(package).parts
    found: set[str] = set()
    for node in ast.walk(ast.parse(module.read_text())):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = here[: len(here) - (node.level - 1)]
                base = ".".join(("loom_source_worker", *up, *([base] if base else [])))
            names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
        for name in names:
            parts = name.split(".")
            if parts[0] != "loom_source_worker" or len(parts) < 2:
                continue
            path = package.joinpath(*parts[1:])
            if path.with_suffix(".py").is_file() or (path / "__init__.py").is_file():
                found.add("/".join(parts[1:]))
    return found


def _reach(package: Path, module: Path) -> set[str]:
    """Every module of the package `module` imports, directly or through another."""
    reached: set[str] = set()
    todo = [module]
    while todo:
        for name in _imports(package, todo.pop()) - reached:
            reached.add(name)
            path = package / name
            todo.append(
                path.with_suffix(".py")
                if path.with_suffix(".py").is_file()
                else path / "__init__.py"
            )
    return reached


def test_readers_import_no_engine() -> None:
    package = Path(loom_source_worker.__file__).parent
    readers = sorted((package / "readers").glob("*.py"))
    assert {"__init__.py", "mcp_mapped.py"} <= {reader.name for reader in readers}
    for reader in readers:
        assert not _reach(package, reader) & {"sync", "loom_client"}
    # The walk sees such an import where there is one.
    assert "sync_types" in _reach(package, package / "readers" / "mcp_mapped.py")
    assert {"loom_client", "sync_binding"} <= _reach(package, package / "sync.py")


async def test_every_request_the_engine_sends_validates_against_the_wire_fixture() -> None:
    # The scripted server validates each request before it answers; this turn sends all
    # four ops, each payload encoding, a removal, and a title and a link over the put's
    # bounds.
    upstream, server = _four(), _Server()
    server.hold("old", "r-1", "text")
    upstream.documents["c"] = "a long line of text\n" * 8_000
    upstream.titles["a"] = "t" * 5_000
    upstream.link = "https://docs.example.test/" + "p" * 2_100

    report = await _turn(server, upstream)

    assert report.counts["uploaded"] == 4 and server.observed() == [("old", "absent")]
    assert {name for name, _ in server.requests} == {"claim", "stored", "put", "commit"}
    by_id = {put["document_id"]: put for put in server.sent("put")}
    assert len(by_id["a"]["title"]) == 4_096 and by_id["a"]["source_link"] == ""
    assert by_id["c"]["payload_encoding"] == "gzip"
    assert by_id["b"]["mime_type"] == "text/plain"
    # The check refuses a field the op does not declare, and a value outside its bounds.
    commit = server.sent("commit")[0]
    for wrong in ({**commit, "sequence": 1}, {**commit, "seq": 0}, {**commit, "listing": "whole"}):
        with pytest.raises(jsonschema.ValidationError):
            await server.call_tool({"op": _OPS + "commit", "arguments": wrong})


async def test_a_crash_between_put_and_commit_loses_nothing() -> None:
    upstream = _Upstream({f"doc-{n:03d}": f"text {n}, round 0" for n in range(200)}, page_size=10)
    server = _Server()
    for round_, crash_at in enumerate((3, 17, 25, 39, 8)):
        if round_:
            for n in range(round_, 200, 4):  # fifty documents change
                upstream.documents[f"doc-{n:03d}"] = f"text {n}, round {round_}"
        puts = 0

        def die(op: str, arguments: dict[str, Any], crash_at: int = crash_at) -> None:
            nonlocal puts
            if op == "put":
                puts += 1
                if puts == crash_at:
                    raise _Crash

        first_commit, first_fetch = len(server.commits), len(upstream.fetched)
        server.seam = die
        with pytest.raises(_Crash):
            await _turn(server, upstream)
        server.seam = None
        for _ in range(12):
            report = await _turn(server, upstream)
            assert report.outcome == "done" and report.error == ""
            if report.listing == "complete":
                break
        else:
            pytest.fail("the source did not end complete")

        assert {key: copy["revision"] for key, copy in server.copies.items()} == {
            key: upstream.revision(key) for key in upstream.documents
        }
        # No document is stored or read twice, and the checkpoint never moves back.
        assert set(server.writes.values()) == {1}
        assert set(Counter(upstream.fetched[first_fetch:]).values()) == {1}
        marks = [int(commit["checkpoint"] or 0) for commit in server.commits[first_commit:]]
        assert marks == sorted(marks) and marks[-1] == 200


async def test_a_put_a_suite_holds_is_counted_and_the_turn_goes_on() -> None:
    """A required regression suite holds one document's text: the put answers
    `CHECKS_REQUIRED` once, the document is counted failed and not sent again in the
    turn, the others are uploaded and the turn commits with no error."""
    upstream, server = _four(), _Server()
    server.scripted["put"] = [_refused("CHECKS_REQUIRED")]

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 3, "failed": 1}
    assert (report.outcome, report.error, report.listing) == ("done", "", "complete")
    assert len(server.sent("put")) == 4 and len(server.copies) == 3
    assert server.commits[-1]["error"] == ""
