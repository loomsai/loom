"""The table reader over a scripted ClickHouse: what a profile may serve, its session
rules, its statements, its listing, its fetch and its removal check, alone and through
the sync engine. No test sends a request."""

from __future__ import annotations

import asyncio
import dataclasses
import gzip
import ipaddress
import json
import logging
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker import service_backend
from loom_source_worker._mcp_transport import resolve_public_address
from loom_source_worker.loom_client import HttpLoom, LoomOps
from loom_source_worker.readers import table as table_reader
from loom_source_worker.readers.table import TableSource, kept_tags
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import Page, ReaderError, SourceReader
from table_fakes import BINDING, ORIGIN, PIN, START_MS, Row, Table, document, profile, secret
from turn_fakes import Loom, over_http

_LIMITS = {
    "max_execution_time": "30",
    "timeout_overflow_mode": "throw",
    "max_result_bytes": str(64 * 1024 * 1024),
    "result_overflow_mode": "throw",
}


@pytest.fixture
def password(tmp_path: Path) -> Path:
    return secret(tmp_path / "password", "first-password")


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


async def _pages(
    reader: SourceReader, checkpoint: str | None = None, *, full: bool = True
) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=full, deadline=_soon())]


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for listed in pages for item in listed.items]


def _rows(count: int, **keys: Any) -> list[Row]:
    """`count` rows a second apart from START_MS, `row-1` first."""
    return [
        Row(f"row-{n}", START_MS + n * 1000, body=f"The whole text of row {n}.", **keys)
        for n in range(1, count + 1)
    ]


async def _refused(call: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        await call
    return refused.value.code


class _Held(Loom):
    """`Loom` that keeps what a turn sent it: each copy's revision, the checkpoint and
    the copies a commit retired. `full` is what the next claim asks."""

    def __init__(self, item: str = "*") -> None:
        super().__init__(reader="table", due=10**6)
        self.item, self.full = item, True
        self.copies: dict[str, str] = {}
        self.checkpoint = ""
        self.retired: list[str] = []

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        answer["source"].update(
            checkpoint=self.checkpoint,
            full=self.full,
            changed_since=True,
            items=[{"id": self.item}],
        )
        return answer

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("stored", arguments)
        items = [
            {"document_id": held, "revision": revision, "searchable": True}
            for held, revision in sorted(self.copies.items())
        ]
        return {"items": items, "next": ""}

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = await super().put(arguments)
        self.copies[arguments["document_id"]] = arguments["revision"]
        return answer

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("commit", arguments)
        self.checkpoint = arguments["checkpoint"]
        gone = [seen["document_id"] for seen in arguments["observations"]]
        self.retired += [held for held in gone if self.copies.pop(held, None) is not None]
        return {"status": "ok", "next_due_s": 900, "source_id": "source-1", "retired": len(gone)}


async def _turn(
    loom: _Held, table: Table, held: Profile, *, http: bool = False, **limits: int
) -> TurnReport:
    """One turn of the engine over the reader class the backend builds for `held`. With
    `http`, its ops reach `loom` through the worker's HTTP client, which writes each as
    the JSON it sends the server."""
    backend = ServiceBackend(
        [held], {"table": partial(TableSource, transport=table, resolve=table.resolve)}
    )
    loom.digest = held.digest
    ops: LoomOps = loom
    if http:
        ops = HttpLoom(
            origin="https://loom.example",
            org=loom.org,
            token=lambda: "token",
            transport=over_http(loom),
        )
    try:
        return await run_turn(
            ops,
            backend,
            readers=backend.readers,
            digests=backend.digests,
            limits=SyncLimits(**limits),
            now=asyncio.get_running_loop().time,
        )
    finally:
        if isinstance(ops, HttpLoom):
            await ops.aclose()


async def test_a_binding_outside_the_profiles_namespaces_or_items_is_refused_before_any_request(
    password: Path,
) -> None:
    """Fails when an approved profile serves a namespace it does not name, a container
    it does not name, a container when it has no container column or a list of
    selected documents, or when any request is sent before the refusal."""
    table = Table(_rows(2, container="acme/widgets"))
    whole = table.source(profile(password))
    split = table.source(profile(password, "container", items=["acme/widgets"]))

    def bound(**keys: Any) -> Any:
        return dataclasses.replace(BINDING, **keys)

    refused = [
        (whole, bound(namespace="other")),
        (whole, bound(items=("acme/widgets",))),
        (whole, bound(items=("*", "*"))),
        (whole, bound(selection="selected", items=("row-1",))),
        (split, bound(items=("acme/gadgets",))),
        (split, bound(items=("*",))),
        (split, bound(items=("acme/widgets",), namespace="other")),
    ]
    for source, binding in refused:
        with pytest.raises(ReaderError) as error:
            source.reader(binding)
        assert error.value.code == "tool_not_allowed"
    # The engine ends such a turn on that code, with nothing listed.
    loom = _Held("acme/gadgets")
    report = await _turn(loom, table, profile(password, "container", items=["acme/widgets"]))
    assert (report.error, report.counts["listed"]) == ("tool_not_allowed", 0)
    assert table.requests == [] and table.resolved == []

    assert _ids(await _pages(whole.reader(BINDING))) == ["row-1", "row-2"]
    assert _ids(await _pages(split.reader(bound(items=("acme/widgets",))))) == ["row-1", "row-2"]

    # A profile says which namespaces it serves, and names its items exactly when it
    # maps a container column.
    for wrong in (
        document(password, namespaces=[]),
        {key: value for key, value in document(password).items() if key != "namespaces"},
        document(password, "container"),
        document(password, items=["acme/widgets"]),
    ):
        with pytest.raises(ValueError):
            TableSource(parse_profile(json.dumps(wrong).encode()))


@pytest.mark.parametrize("readonly", ["0", "1", ""])
async def test_a_session_that_is_not_readonly_2_is_refused(password: Path, readonly: str) -> None:
    """Fails when a turn lists or reads through a session whose user can write or
    cannot set a statement's limits, when the statement that reads the setting
    carries a limit, which a session at 1 refuses before it answers, when a statement
    after it is sent without its time limit and result bounds, or when the setting is
    read more than once a turn."""
    table = Table(_rows(3))
    table.readonly = readonly
    reader = table.reader(profile(password))
    assert await _refused(_pages(reader)) == "tool_not_allowed"
    assert await _refused(reader.fetch("row-1", deadline=_soon())) == "tool_not_allowed"
    assert await reader.removed("row-1", deadline=_soon()) == "unknown"
    assert set(table.kinds()) == {"readonly"}

    table = Table(_rows(3))
    reader = table.reader(profile(password, page_rows=2))
    await _pages(reader)
    await reader.fetch("row-1", deadline=_soon())
    assert table.kinds() == ["readonly", "listing", "listing", "body"]
    asked, *bounded = table.requests
    assert not {*_LIMITS, "max_result_rows"} & set(asked.url.params)
    for request, most in zip(bounded, ("2", "2", "1"), strict=True):
        settings = {name: request.url.params[name] for name in _LIMITS}
        assert (settings, request.url.params["max_result_rows"]) == (_LIMITS, most)


@pytest.mark.parametrize(
    "name",
    ["docs; DROP TABLE x", "a-b", "1abc", "a.b", "a`b", "", "name\n", "tïtle", "a b", "x" * 129],
)
def test_identifiers_outside_the_pattern_are_refused_at_load(password: Path, name: str) -> None:
    """Fails when a database, table or column name that is not a plain identifier
    reaches a statement, or when a worker starts with such a profile."""
    plain = document(password, "date", "revision", "tags", "deleted", "private", "fresh_until")
    for key in ("database", "table"):
        with pytest.raises(ValueError):
            TableSource(parse_profile(json.dumps({**plain, key: name}).encode()))
    for column in plain["columns"]:
        wrong = {**plain, "columns": {**plain["columns"], column: name}}
        held = parse_profile(json.dumps(wrong).encode())
        with pytest.raises(ValueError):
            TableSource(held)
        with pytest.raises(ValueError):
            ServiceBackend([held])
    # A key the profile does not have is refused too: no free text reaches a statement.
    with pytest.raises(ValueError):
        TableSource(parse_profile(json.dumps({**plain, "where": "1 = 1"}).encode()))
    with pytest.raises(ValueError):
        TableSource(parse_profile(json.dumps({**plain, "page_rows": 10_001}).encode()))


async def test_values_are_parameters_never_spliced(password: Path) -> None:
    """Fails when an id or an item reaches the text of a statement, when a statement's
    text differs between two calls, or when a value with a quote, a backslash or a
    tab does not come back as the row it names."""
    hostile = "it's \\ a\tid' OR 1 = 1 --"
    item = "acme/widgets' OR ''='"
    table = Table(
        [
            Row(hostile, START_MS, body="The hostile row.", container=item),
            Row("plain", START_MS + 1, body="The plain row.", container=item),
            Row(hostile, START_MS, body="Another container's row.", container="other"),
        ]
    )
    held = profile(password, "container", "deleted", "private", items=[item], page_rows=1)
    reader = table.reader(held, dataclasses.replace(BINDING, items=(item,)))
    assert _ids(await _pages(reader)) == [hostile, "plain"]
    assert (await reader.fetch(hostile, deadline=_soon())).text == "The hostile row."
    assert await reader.removed(hostile, deadline=_soon()) == "present"

    by_kind: dict[str, set[str]] = {}
    for kind, statement, values in table.sent:
        by_kind.setdefault(kind, set()).add(statement)
        assert hostile not in statement and item not in statement and " OR " not in statement
        if kind != "readonly":
            assert values["item"] == item
    assert {kind: len(texts) for kind, texts in by_kind.items()} == dict.fromkeys(
        ("readonly", "listing", "body", "marks"), 1
    )
    (listing,) = by_kind["listing"]
    # Every column is written with its table, so a column the profile maps is never
    # read as one of the statement's own aliases.
    table_name = "`feed`.`documents`"
    assert listing == (
        "SELECT <t>.`item_id` AS id, "
        "toString(toUnixTimestamp64Milli(toDateTime64(<t>.`changed_at`, 3))) AS at, "
        "<t>.`deleted` != 0 AS deleted, <t>.`is_private` != 0 AS private "
        "FROM <t> "
        "WHERE (<t>.`changed_at`, <t>.`item_id`) > ({at:DateTime64(3)}, {id:String}) "
        "AND <t>.`repository` = {item:String} "
        "AND length(<t>.`item_id`) BETWEEN 1 AND {id_bytes:UInt32} "
        "ORDER BY <t>.`changed_at`, <t>.`item_id` LIMIT {page_rows:UInt32} FORMAT JSON"
    ).replace("<t>", table_name)
    # The listing's cursor is two parameters: a time that reads the same in every time
    # zone, and the id as ClickHouse reads an escaped value.
    assert [(values["at"], values["id"]) for values in table.of("listing")] == [
        ("0.000", ""),
        (f"{START_MS // 1000}.000", hostile),
        (f"{START_MS // 1000}.001", "plain"),
    ]
    sent = table.requests[2].url.params["param_id"]
    assert sent == "it's \\\\ a\\tid' OR 1 = 1 --"
    # `FINAL` is the profile's to ask.
    final = Table(_rows(1))
    await _pages(final.reader(profile(password, final=True)))
    assert "FROM `feed`.`documents` FINAL WHERE" in final.sent[1][1]


async def test_the_password_is_read_each_turn_and_sent_in_a_header_only(password: Path) -> None:
    """Fails when the password is kept from one turn to the next, appears in a URL or
    in a statement, or when a turn whose password file cannot be read sends a
    request."""
    table = Table(_rows(2))
    source = table.source(profile(password))
    reader = source.reader(BINDING)
    await _pages(reader)
    await reader.fetch("row-1", deadline=_soon())
    secret(password, "second-password")
    await _pages(source.reader(BINDING))

    keys = [request.headers["x-clickhouse-key"] for request in table.requests]
    assert keys == ["first-password"] * 3 + ["second-password"] * 2
    for request in table.requests:
        assert request.headers["x-clickhouse-user"] == "reader"
        assert "authorization" not in request.headers
        assert "password" not in str(request.url) and b"password" not in request.content

    # A file any user may read is no secret file, and neither is one that is gone.
    del table.requests[:]
    for spoil in (partial(Path.chmod, password, 0o644), partial(Path.unlink, password)):
        spoil()
        assert await _refused(_pages(source.reader(BINDING))) == "reconnect_required"
    assert table.requests == []


async def test_a_private_row_is_listed_as_gone_unless_the_profile_allows_it(
    password: Path,
) -> None:
    """Fails when a row marked private, or one whose mark is NULL, is listed, read or
    uploaded under a profile that does not allow private rows, when it is counted as
    a failure, or when a profile that allows them does not upload it."""
    rows = _rows(4)
    rows[1].private = 1
    rows[3].private = None
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "private"))
    assert (report.listing, report.error) == ("complete", "")
    assert (report.counts["listed"], report.counts["uploaded"], report.counts["failed"]) == (
        2,
        2,
        0,
    )
    assert sorted(loom.copies) == ["row-1", "row-3"]
    assert [values["id"] for values in table.of("body")] == ["row-1", "row-3"]
    (page,) = await _pages(table.reader(profile(password, "private")))
    assert page.gone == ["row-2", "row-4"]
    # A read by key refuses the row too: a private row is no document.
    reader = table.reader(profile(password, "private"))
    for hidden in ("row-2", "row-4"):
        assert await _refused(reader.fetch(hidden, deadline=_soon())) == "protocol"

    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "private", allow_private=True))
    assert (report.counts["listed"], report.counts["uploaded"]) == (4, 4)
    # A profile that maps no `private` column reads no mark, and lists every row.
    table = Table(rows)
    listed = _ids(await _pages(table.reader(profile(password))))
    assert listed == ["row-1", "row-2", "row-3", "row-4"]


async def _retired_after(password: Path, mark: str) -> None:
    """Two turns over three rows; between them `row-2` gets `mark` and a new time."""
    rows = _rows(3)
    table, loom, held = Table(rows), _Held(), profile(password, "deleted", "private")
    await _turn(loom, table, held)
    assert sorted(loom.copies) == ["row-1", "row-2", "row-3"]

    setattr(rows[1], mark, 1)
    rows[1].at = START_MS + 10_000
    del table.sent[:]
    loom.full = False
    report = await _turn(loom, table, held)
    assert (loom.retired, report.retired) == (["row-2"], 1)
    assert (report.counts["failed"], report.counts["uploaded"], report.error) == (0, 0, "")
    # The marked row was not read.
    assert table.of("body") == []

    # A row that gets its mark between the listing and the read is no document, and
    # the removal check reports it gone; a row the table no longer holds is not.
    reader = table.reader(held)
    rows[1].deleted = rows[1].private = 0
    await _pages(reader)
    setattr(rows[1], mark, 1)
    assert await _refused(reader.fetch("row-2", deadline=_soon())) == "protocol"
    assert await reader.removed("row-2", deadline=_soon()) == "gone"
    assert await reader.removed("row-1", deadline=_soon()) == "present"
    assert await _refused(reader.fetch("row-9", deadline=_soon())) == "protocol"
    assert await reader.removed("row-9", deadline=_soon()) == "unknown"
    # A reader that listed nothing has no evidence, and an outage is none.
    assert await table.reader(held).removed("row-2", deadline=_soon()) == "unknown"
    table.down = True
    assert await reader.removed("row-2", deadline=_soon()) == "unknown"


async def test_a_row_turned_private_retires_its_copy(password: Path) -> None:
    """Fails when the copy of a row that was marked private stays, when the row is
    read again, or when the turn counts it as a failure."""
    await _retired_after(password, "private")


async def test_a_deleted_row_is_gone(password: Path) -> None:
    """Fails when the copy of a row that was marked deleted stays, when the row is
    read, or when a row that is merely absent by key is reported gone."""
    await _retired_after(password, "deleted")


async def test_the_body_read_repeats_the_container_predicate(password: Path) -> None:
    """Fails when a read by key answers a row of another container that has the same
    id, or when the listing, the read or the removal check leaves the container out
    of its statement."""
    table = Table(
        [
            Row("7", START_MS, body="The widgets issue.", container="acme/widgets"),
            Row("7", START_MS + 5, body="The gadgets issue.", container="acme/gadgets"),
            Row("8", START_MS + 6, body="Only in gadgets.", container="acme/gadgets"),
        ]
    )
    held = profile(password, "container", "deleted", items=["acme/widgets", "acme/gadgets"])
    reader = table.reader(held, dataclasses.replace(BINDING, items=("acme/widgets",)))
    assert _ids(await _pages(reader)) == ["7"]
    assert (await reader.fetch("7", deadline=_soon())).text == "The widgets issue."
    assert await _refused(reader.fetch("8", deadline=_soon())) == "protocol"
    assert await reader.removed("8", deadline=_soon()) == "unknown"
    for kind, statement, values in table.sent[1:]:
        assert "`feed`.`documents`.`repository` = {item:String}" in statement, kind
        assert values["item"] == "acme/widgets"
    assert table.kinds() == ["readonly", "listing", "body", "body", "marks"]


async def test_a_stale_table_ends_the_turn_and_retires_nothing(
    password: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a turn lists a table whose newest `fresh_until` has passed, reports
    its listing complete, retires a copy, or leaves the watermark out of the log."""
    table, loom, held = Table(_rows(2)), _Held(), profile(password, "fresh_until")
    loom.copies = {"row-1": "r", "row-2": "r", "row-7": "r"}
    table.stale = True
    with caplog.at_level(logging.WARNING, logger="loom_source_worker.readers.table"):
        report = await _turn(loom, table, held)
    assert (report.error, report.listing) == ("upstream_unavailable", "partial")
    assert (report.retired, loom.retired, len(loom.copies)) == (0, [], 3)
    assert table.kinds() == ["readonly", "stale"]
    assert "fresh_until=2026-01-04 23:00:00.000" in caplog.text and "team/wiki" in caplog.text
    (last,) = loom.sent("commit")
    assert (last["checkpoint"], last["observations"]) == ("", [])

    # A table whose feed runs lists whole, and the copy of the absent row goes.
    table.stale = False
    del table.sent[:]
    report = await _turn(loom, table, held)
    assert (report.error, report.listing, loom.retired) == ("", "complete", ["row-7"])
    assert table.kinds()[:3] == ["readonly", "stale", "listing"]
    assert table.sent[1][1].endswith("FROM `feed`.`documents` FORMAT JSON")
    # A profile that maps no `fresh_until` asks no such statement.
    plain = Table(_rows(1))
    await _pages(plain.reader(profile(password)))
    assert plain.kinds() == ["readonly", "listing"]


_WHOLE = b'{"meta":[],"data":[{"id":"row-1","at":"1767571201000"}],"rows":1}'
_EXCEPTION = (
    b'{"meta":[],"data":[{"id":"row-1","at":"1767571201000"}\n__exception__\nabcdefgh\n'
    b"Code: 159. DB::Exception: Timeout exceeded. (TIMEOUT_EXCEEDED)\n63 abcdefgh\n__exception__\n"
)


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.Response(200, content=_WHOLE[:-12]), "upstream_unavailable"),
        (httpx.Response(200, content=_EXCEPTION), "upstream_unavailable"),
        (
            httpx.Response(200, json={"data": [], "rows": 0, "exception": "Code: 159."}),
            "upstream_unavailable",
        ),
        (
            httpx.Response(200, json={"data": [{"id": "a", "at": "1"}], "rows": 2}),
            "upstream_unavailable",
        ),
        (httpx.Response(200, json=[{"id": "a", "at": "1"}]), "upstream_unavailable"),
        (httpx.Response(200, content=b""), "upstream_unavailable"),
        (
            httpx.Response(500, text="Code: 396. DB::Exception: Limit for result exceeded"),
            "upstream_unavailable",
        ),
        (
            httpx.Response(403, text="Code: 516. DB::Exception: Authentication failed"),
            "upstream_unavailable",
        ),
        (httpx.Response(503), "upstream_unavailable"),
        (httpx.Response(302, headers={"location": ORIGIN + "/elsewhere"}), "upstream_unavailable"),
        (
            httpx.Response(
                200, content=gzip.compress(_WHOLE), headers={"content-encoding": "gzip"}
            ),
            "upstream_unavailable",
        ),
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(503, headers={"retry-after": "30"}), "rate_limited"),
    ],
)
async def test_a_cut_body_or_an_exception_in_the_body_is_upstream_unavailable(
    password: Path, answer: httpx.Response, code: str
) -> None:
    """Fails when an answer that was cut, that an exception ended, that names another
    count of rows than it holds or that is no success lists a row, when a redirect is
    followed, or when an origin that asks for a wait is not reported as one, a removal
    check's included."""
    table = Table(_rows(1))
    table.instead[("listing", 1)] = answer
    reader = table.reader(profile(password))
    with pytest.raises(ReaderError) as refused:
        await _pages(reader)
    assert refused.value.code == code
    assert table.kinds() == ["readonly", "listing"]

    # The same answer to a read by key fails the turn, not the one document.
    table = Table(_rows(1))
    table.instead[("body", 1)] = answer
    assert await _refused(table.reader(profile(password)).fetch("row-1", deadline=_soon())) == code

    # A removal check reads it as `unknown`, but for a wait, which ends the turn.
    table = Table(_rows(1))
    reader = table.reader(profile(password, "deleted"))
    await _pages(reader)
    table.instead[("marks", 1)] = answer
    checked = reader.removed("row-1", deadline=_soon())
    if code == "rate_limited":
        assert await _refused(checked) == code
    else:
        assert await checked == "unknown"


@pytest.mark.parametrize(
    "row",
    [
        b'{"id":"a","at":"soon"}',
        b'{"id":"a","at":null}',
        b'{"id":"a","at":"-1"}',
        b'{"id":"","at":"1"}',
        b'{"id":null,"at":"1"}',
        b'{"id":"\\ud800","at":"1"}',
    ],
)
async def test_a_listed_row_without_a_time_or_an_id_ends_the_turn(
    password: Path, row: bytes
) -> None:
    """Fails when a listing goes on past a row its cursor cannot name, so the rows
    after it are listed again without end, when half of a surrogate pair in an id
    raises anything but a reader's refusal, or when the same answer to a read by key
    costs more than the one document."""
    answer = httpx.Response(200, content=b'{"data":[' + row + b'],"rows":1}')
    table = Table(_rows(1))
    table.instead[("listing", 1)] = answer
    assert await _refused(_pages(table.reader(profile(password)))) == "upstream_unavailable"

    table = Table(_rows(1))
    table.instead[("body", 1)] = answer
    assert await _refused(table.reader(profile(password)).fetch("row-1", deadline=_soon())) == (
        "protocol"
    )


async def test_an_origin_that_does_not_answer_is_upstream_unavailable(password: Path) -> None:
    """Fails when a connection failure ends a turn on another code, or when a turn
    whose deadline has passed sends a statement."""
    table = Table(_rows(1))
    table.down = True
    assert await _refused(_pages(table.reader(profile(password)))) == "upstream_unavailable"
    table = Table(_rows(1))
    reader = table.reader(profile(password))
    late = reader.fetch("row-1", deadline=asyncio.get_running_loop().time() - 1)
    assert await _refused(late) == "timeout"
    assert table.requests == []


async def test_the_listing_starts_60_seconds_before_the_checkpoint_and_skips_unchanged_rows(
    password: Path,
) -> None:
    """Fails when a listing by time starts at its checkpoint and so misses a row
    written just before it, starts at the table's start, reads a row whose revision
    its copy has, or moves the checkpoint back."""
    rows = [
        Row("old", START_MS, body="An old row."),
        Row("recent", START_MS + 100_000, body="A recent row."),
        Row("newest", START_MS + 120_000, body="The newest row."),
    ]
    table, loom, held = Table(rows), _Held(), profile(password)
    first = await _turn(loom, table, held)
    assert (first.listing, first.counts["uploaded"]) == ("complete", 3)
    # A copy's revision is the row's time when the profile maps no revision column.
    assert loom.copies["newest"] == str(START_MS + 120_000)
    closed = {"at": START_MS + 120_000, "id": "", "more": False, "whole": False}
    assert json.loads(loom.checkpoint) == closed

    # A row is written 30 seconds before the newest one, after the listing passed.
    table.rows.append(Row("late", START_MS + 90_000, body="A row written out of order."))
    del table.sent[:]
    loom.full = False
    second = await _turn(loom, table, held)
    assert [(values["at"], values["id"]) for values in table.of("listing")] == [
        (f"{(START_MS + 60_000) // 1000}.000", "")
    ]
    assert (second.counts["listed"], second.counts["unchanged"], second.counts["uploaded"]) == (
        3,
        2,
        1,
    )
    assert [values["id"] for values in table.of("body")] == ["late"]
    assert json.loads(loom.checkpoint) == closed

    # A listing by time that names nothing keeps its checkpoint.
    del table.rows[:]
    third = await _turn(loom, table, held)
    assert (third.counts["listed"], third.retired) == (0, 0)
    assert json.loads(loom.checkpoint) == closed
    # A row's own revision column decides when the profile maps one, and an empty one
    # falls back to the row's time.
    table = Table([Row("a", START_MS, revision="sha-1"), Row("b", START_MS + 1)])
    (page,) = await _pages(table.reader(profile(password, "revision")))
    assert [item.revision for item in page.items] == ["sha-1", str(START_MS + 1)]


async def test_the_cursor_passes_rows_with_equal_update_times_once(password: Path) -> None:
    """Fails when rows that share one update time are listed twice or skipped at a
    page's edge, when the cursor is the time alone, when a page that does not move
    the cursor is asked for again without end, or when a row that sorts before the
    cursor is passed over as if it had been named and its copy is retired."""
    rows = [Row(f"row-{n}", START_MS, body=f"Row {n}.") for n in (3, 1, 5, 2, 4)]
    table = Table(rows)
    pages = await _pages(table.reader(profile(password, page_rows=2)))
    assert [[item.id for item in page.items] for page in pages] == [
        ["row-1", "row-2"],
        ["row-3", "row-4"],
        ["row-5"],
    ]
    stamp = f"{START_MS // 1000}.000"
    assert [(values["at"], values["id"]) for values in table.of("listing")] == [
        ("0.000", ""),
        (stamp, "row-2"),
        (stamp, "row-4"),
    ]
    assert [(page.more, page.complete) for page in pages] == [
        (True, False),
        (True, False),
        (False, True),
    ]

    # A table that answers the same rows again, as one whose time column is finer than
    # a millisecond may, ends the turn; a row named twice in one page is listed once.
    again = [{"id": "row-1", "at": str(START_MS)}, {"id": "row-1", "at": str(START_MS)}]
    table = Table(rows)
    for number in (2, 3):
        table.instead[("listing", number)] = httpx.Response(200, json={"data": again, "rows": 2})
    reader = table.reader(profile(password, page_rows=2))
    assert await _refused(_pages(reader)) == "protocol"
    table = Table(rows)
    table.instead[("listing", 1)] = httpx.Response(200, json={"data": again, "rows": 2})
    pages = await _pages(table.reader(profile(password, page_rows=2)))
    assert _ids(pages) == ["row-1", "row-2", "row-3", "row-4", "row-5"]
    # A page of the cursor's own row does not move the cursor.
    stalled = [{"id": "row-2", "at": str(START_MS)}] * 2
    table = Table(rows)
    table.instead[("listing", 2)] = httpx.Response(200, json={"data": stalled, "rows": 2})
    assert await _refused(_pages(table.reader(profile(password, page_rows=2)))) == "protocol"

    # A table whose order is not the cursor's, as one whose time column is finer than a
    # millisecond: `a` was written after `b` within one millisecond. No listing names
    # `a`, so the turn ends at it and no copy is retired.
    unordered = [{"id": "b", "at": str(START_MS)}, {"id": "a", "at": str(START_MS)}]
    table, loom = Table([Row("a", START_MS), Row("b", START_MS)]), _Held()
    loom.copies = {"a": "r", "b": "r"}
    table.instead[("listing", 1)] = httpx.Response(200, json={"data": unordered, "rows": 2})
    report = await _turn(loom, table, profile(password))
    assert (report.error, report.listing) == ("protocol", "partial")
    assert (report.retired, loom.retired, sorted(loom.copies)) == (0, [], ["a", "b"])


async def test_an_oversized_or_reserved_tag_is_left_out(
    password: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when an upload carries a tag the put refuses (over 64 characters, empty,
    or with a prefix the put sets itself in any case), more than 32 tags or a tag
    twice, when a tag inside the bounds is dropped, or when the log does not count
    what was left out."""
    tags = ["bug", "x" * 64, "x" * 65, "Source:other", "source-id:9", "source-kind:doc", "", "bug"]
    table, loom = Table([Row("a", START_MS, tags=[*tags, 7])]), _Held()
    with caplog.at_level(logging.INFO, logger="loom_source_worker.readers.table"):
        report = await _turn(loom, table, profile(password, "tags"))
    assert report.counts["uploaded"] == 1
    assert loom.sent("put")[0]["tags"] == ["bug", "x" * 64]
    assert "left out tags: source='team/wiki' tags=6" in caplog.text

    many = [f"label-{n}" for n in range(40)]
    assert kept_tags(many) == (tuple(many[:32]), 8)
    assert kept_tags(["state:open", "area/search"]) == (("state:open", "area/search"), 0)
    assert kept_tags(None) == ((), 0)
    # A profile that maps no tags column sends none, and says what the text is.
    table, loom = Table([Row("a", START_MS, tags=["bug"], link="https://example.com/a")]), _Held()
    await _turn(loom, table, profile(password, body_format="markdown"))
    (put,) = loom.sent("put")
    assert (put["tags"], put["mime_type"], put["title"]) == ([], "text/markdown", "a")
    assert (put["source_link"], put["modified_at"]) == (
        "https://example.com/a",
        "2026-01-05T00:00:00+00:00",
    )


@pytest.mark.parametrize(
    "key", ['"' * 2048, "\\" * 2048, "\x01" * 2048, "é" * 1024, "\U0001f600" * 512, "a" * 2048]
)
async def test_a_checkpoint_fits_a_commit_for_every_id_a_copy_may_have(
    password: Path, key: str
) -> None:
    """Fails when the cursor after a row whose id is at the bound of a copy's id is
    longer than the 4096 bytes a commit takes, so the turn that lists the row never
    commits and the listing never passes it, or when the listing does not go on from
    that cursor at the row after it."""
    table = Table([Row(key, START_MS), Row("after", START_MS + 1)])
    held = profile(password, page_rows=1)
    first, *rest = await _pages(table.reader(held))
    assert len(first.checkpoint.encode()) <= 4096 and first.more
    assert _ids([first, *rest]) == [key, "after"]
    assert _ids(await _pages(table.reader(held), first.checkpoint)) == ["after"]
    assert table.of("listing")[-2]["id"] == key


async def test_a_row_with_an_unusable_value_costs_that_row_and_not_the_turn(
    password: Path,
) -> None:
    """Fails when a row whose body is NULL ends the turn, so the rows listed after it
    are never uploaded, when that row is uploaded, or when a NULL title, link, date or
    revision, or a date before 1970, costs a row its upload."""
    rows = _rows(4)
    rows[1].body = None
    rows[2].title = rows[2].link = rows[2].revision = rows[2].date = None
    rows[3].date = -86_400_000
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "date", "revision"))
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["listed"], report.counts["uploaded"], report.counts["failed"]) == (
        4,
        3,
        1,
    )
    puts = {put["document_id"]: put for put in loom.sent("put")}
    assert sorted(puts) == ["row-1", "row-3", "row-4"]
    bare = puts["row-3"]
    assert (bare["title"], bare["source_link"], bare["modified_at"]) == ("row-3", "", "")
    # Without a revision of its own, the row's time names its content.
    assert bare["revision"] == str(START_MS + 3000)
    assert puts["row-4"]["modified_at"] == ""


async def test_a_row_over_the_upload_bound_is_counted_and_the_turn_goes_on(
    password: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a body over the bound of a copy is read into the worker, ends the
    turn or is counted as a failure, or when a link a copy may not store (plain
    text, a space, a backslash, a control character or a user name, even an empty
    one) fails the row's upload."""
    monkeypatch.setattr(table_reader, "MAX_TEXT_BYTES", 30)
    refused = [
        "https://example.com/a b",
        "https://@example.com/a",
        "https://example.com/a\\b",
        "https://example.com/a\x7fb",
        "https://user@example.com/a",
        "https://[example.com/a",
    ]
    rows = _rows(3 + len(refused))
    rows[1].body = "A body that is longer than the bound of thirty bytes."
    rows[2].link, rows[2].date = "http://plain.example.com/3", START_MS + 86_400_000
    for row, link in zip(rows[3:], refused, strict=True):
        row.link = link
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "date"))
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["too_large"], report.counts["uploaded"], report.counts["failed"]) == (
        1,
        2 + len(refused),
        0,
    )
    assert {values["text_bytes"] for values in table.of("body")} == {"30"}
    puts = {put["document_id"]: put for put in loom.sent("put")}
    assert [puts[row.id]["source_link"] for row in rows[2:]] == [""] * (1 + len(refused))
    # The document's date is the mapped `date` column, not the row's write time.
    assert puts["row-3"]["modified_at"] == "2026-01-06T00:00:00+00:00"
    # A link the put stores is uploaded as the row has it.
    assert table_reader._link("https://example.com/a?b=c#d") == "https://example.com/a?b=c#d"


_CONTACT = {"email": "Pat@Example.com", "phone": "+1 555 0100"}


async def test_a_row_profile_reads_and_sends_only_the_columns_it_keeps(password: Path) -> None:
    """Fails when a column the field profile does not keep is read from the table or
    reaches a put, when a kept value leaves unredacted, or when a row without a kept
    body is not sent as the rendering of its record."""
    rows = _rows(2, title="Row title", extra={"contact": _CONTACT, "notes": "call back"})
    fields = {"keep": ["item_id", "title", "contact.email"], "redact": {"contact.email": "domain"}}
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, "tags", fields=fields))
    assert (report.error, report.counts["uploaded"]) == ("", 2)
    # The phone of each row; a column the profile does not keep is never read.
    assert (report.counts["fields_dropped"], report.counts["redactions_domain"]) == (2, 2)
    statement = next(text for kind, text, _ in table.sent if kind == "body")
    for column in ("`body`", "`link`", "`tags`", "`notes`"):
        assert column not in statement, column
    puts = {put["document_id"]: put for put in loom.sent("put")}
    # The record's columns in the sorted order of the columns the keep paths name, which
    # the statement selects them in, not the order the paths are written in.
    assert puts["row-1"]["payload"] == (
        "contact.email: example.com\nitem_id: row-1\ntitle: Row title"
    )
    assert (puts["row-1"]["title"], puts["row-1"]["mime_type"]) == ("Row title", "text/plain")
    assert puts["row-1"]["tags"] == []
    sent = json.dumps(loom.sent("put"))
    for left_out in ("Pat@", "555", "call back", "whole text"):
        assert left_out not in sent, left_out


async def test_a_kept_body_is_the_text_and_a_row_the_profile_refuses_is_not_sent(
    password: Path,
) -> None:
    """Fails when a kept body column is not the copy's text, a redacted title leaves as
    it was, or a row the profile cannot be applied to is sent or ends the turn."""
    rows = _rows(2, title="Row title", extra={"contact": {"email": "Pat@Example.com"}})
    rows[1].extra = {"contact": "Pat@Example.com"}
    fields = {
        "keep": ["item_id", "title", "body", "contact"],
        "redact": {"title": "mask", "contact.email": "mask"},
    }
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, body_format="markdown", fields=fields))
    assert (report.error, report.counts["uploaded"], report.counts["failed"]) == ("", 1, 0)
    assert report.counts["profile_refused"] == 1
    (put,) = loom.sent("put")
    assert (put["document_id"], put["payload"]) == ("row-1", "The whole text of row 1.")
    assert (put["title"], put["mime_type"]) == ("masked", "text/markdown")
    assert "Pat@" not in json.dumps(put)


@pytest.mark.parametrize("left", ["notes", "body"])
async def test_a_row_whose_kept_columns_pass_the_text_bound_is_too_large_alone(
    password: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """Fails when a row whose kept columns take more than the text bound together as JSON
    is read whole, which an answer past MAX_RESULT_BYTES turns into `upstream_unavailable`
    at that row on every turn, instead of counting that one row `too_large` with the turn
    going on: a kept column other than the body past the bound alone, or the body and
    another kept column each under it alone. The bound is the JSON the answer writes,
    not the bytes the columns hold: an array of an enum with a long name holds a byte an
    element and writes that name."""
    monkeypatch.setattr(table_reader, "MAX_TEXT_BYTES", 100)
    rows = _rows(2, extra={"notes": "A note."})
    rows[0].extra = {"notes": "n" * (101 if left == "notes" else 50)}
    if left == "body":
        rows[0].body = "b" * 50
    table, loom = Table(rows), _Held()
    held = profile(password, fields={"keep": ["item_id", "body", "notes"]})
    report = await _turn(loom, table, held)
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["too_large"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]
    statement = next(text for kind, text, _ in table.sent if kind == "body")
    assert statement.count("defaultValueOfArgumentType(") == 3
    kept = ", ".join(f"`feed`.`documents`.`{name}`" for name in ("body", "item_id", "notes"))
    bound = f"length(toJSONString(tuple({kept}))) > {{text_bytes:UInt64}}"
    assert statement.count(bound) == 4 and "byteSize(" not in statement
    assert {values["text_bytes"] for values in table.of("body")} == {"100"}


@pytest.mark.parametrize(
    "fields",
    [None, {"keep": ["item_id", "body"]}, {"keep": ["item_id", "notes"]}],
    ids=["body", "kept-body", "rendered"],
)
async def test_a_row_whose_text_is_not_utf8_fails_alone(
    password: Path, fields: dict[str, Any] | None
) -> None:
    """Fails when half of a surrogate pair in a row's text, which ClickHouse's answer
    carries as the bytes the table holds, ends the turn instead of failing that one row:
    in the body, in a kept body column, or in a kept column the text is rendered from."""
    rows = _rows(2, extra={"notes": "A note."})
    rows[0].body = "half \ud800 of a pair"
    rows[0].extra = {"notes": "half \ud800 of a pair"}
    table, loom = Table(rows), _Held()
    held = profile(password) if fields is None else profile(password, fields=fields)
    report = await _turn(loom, table, held)
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]


@pytest.mark.parametrize(
    "fields",
    [None, {"keep": ["item_id", "title", "body", "link", "tags"]}],
    ids=["unprofiled", "profiled"],
)
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("title", "half \ud800 of a pair"),
        ("link", "https://docs.example.com/\ud800"),
        ("tags", ["area/\ud800"]),
        ("revision", "sha-\ud800"),
    ],
    ids=["title", "link", "tag", "revision"],
)
@pytest.mark.parametrize("stored", [None, "sha-0"], ids=["new", "held"])
async def test_a_row_whose_title_link_tag_or_revision_is_not_utf8_fails_alone(
    password: Path, fields: dict[str, Any] | None, column: str, value: Any, stored: str | None
) -> None:
    """Fails when half of a surrogate pair in a row's title, link, tag or revision, which
    ClickHouse's answer carries as the bytes the table holds, ends the turn instead of
    failing that one row: the put's JSON cannot write it, and the engine folds a field
    profile into a listed revision before any fetch. A listed revision that is no UTF-8
    is none, and a copy the source holds of the row stays as it is: the removal check
    finds the row present."""
    rows = _rows(2, revision="sha-1", tags=["area/search"])
    setattr(rows[0], column, value)
    table, loom = Table(rows), _Held()
    if stored is not None:
        # Older than any revision the row lists, so the row is fetched.
        loom.copies["row-1"] = stored
    held = profile(password, "revision", "tags", **({} if fields is None else {"fields": fields}))
    report = await _turn(loom, table, held, http=True)
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]
    assert (loom.retired, loom.copies.get("row-1")) == ([], stored)
    (page,) = await _pages(table.reader(held))
    listed = "" if column == "revision" else "sha-1"
    assert [item.revision for item in page.items] == [listed, "sha-1"]


@pytest.mark.parametrize("number", [float("nan"), float("inf")])
async def test_a_row_whose_rendering_would_write_a_non_finite_number_fails_alone(
    password: Path, number: float
) -> None:
    """Fails when NaN or an infinity in a kept column the text is rendered from, which
    an answer's JSON may carry as a token, ends the turn instead of failing that one
    row."""
    rows = _rows(2, extra={"notes": "A note."})
    rows[0].extra = {"notes": number}
    table, loom = Table(rows), _Held()
    report = await _turn(loom, table, profile(password, fields={"keep": ["item_id", "notes"]}))
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["uploaded"]) == (1, 1)
    assert [put["document_id"] for put in loom.sent("put")] == ["row-2"]


@pytest.mark.parametrize("keep", [["item_id", "contact-info"], ["item_id", "1st.email"]])
def test_a_row_profile_keeps_columns_by_their_names(password: Path, keep: list[str]) -> None:
    held = profile(password, fields={"keep": keep})
    with pytest.raises(ValueError):
        TableSource(held)
    TableSource(profile(password, fields={"keep": ["item_id", "contact.email"]}))


async def test_a_private_address_is_refused_unless_the_profile_allows_it(password: Path) -> None:
    """Fails when a statement goes to an address inside a private network or on this
    machine under a profile that does not allow one, goes anywhere but the one
    address the origin's name resolved to, or goes over plain text to an address
    that is not this machine's."""
    private = ipaddress.ip_address("10.0.0.5")
    loopback = ipaddress.ip_address("127.0.0.1")

    def resolver(address: Any) -> Any:
        async def resolve(host: str) -> Any:
            return address

        return resolve

    for address in (private, loopback, None):
        table = Table(_rows(1))
        reader = table.reader(profile(password), resolve=resolver(address))
        assert await _refused(_pages(reader)) == "upstream_unavailable"
        assert table.requests == []

    table = Table(_rows(1))
    allowed = profile(password, allow_private_address=True)
    assert _ids(await _pages(table.reader(allowed, resolve=resolver(private)))) == ["row-1"]
    for request in table.requests:
        assert (request.url.scheme, request.url.host, request.url.port) == (
            "https",
            "10.0.0.5",
            8443,
        )
        assert request.headers["host"] == "clickhouse.example.com:8443"
        assert request.extensions["sni_hostname"] == "clickhouse.example.com"

    # The public address the name resolved to is the one every statement goes to.
    table = Table(_rows(1))
    reader = table.reader(profile(password))
    await _pages(reader)
    await reader.fetch("row-1", deadline=_soon())
    assert table.resolved == ["clickhouse.example.com"]
    assert {request.url.host for request in table.requests} == {str(PIN)}

    # Plain text is for this machine alone: the parser admits an http origin only at a
    # loopback address, and the reader asks it only when the profile allows the address.
    local = document(password, origin="http://127.0.0.1:8123")
    table = Table(_rows(1))
    assert (
        await _refused(
            _pages(
                table.reader(parse_profile(json.dumps(local).encode()), resolve=resolver(loopback))
            )
        )
        == "upstream_unavailable"
    )
    local["allow_private_address"] = True
    held = parse_profile(json.dumps(local).encode())
    assert _ids(await _pages(table.reader(held, resolve=resolver(loopback)))) == ["row-1"]
    assert {str(request.url.copy_with(query=None)) for request in table.requests} == {
        "http://127.0.0.1:8123"
    }
    # An http origin whose address turns out not to be this machine's is not asked.
    table = Table(_rows(1))
    assert (
        await _refused(_pages(table.reader(held, resolve=resolver(private))))
        == "upstream_unavailable"
    )
    assert table.requests == []
    for origin in ("http://clickhouse.example.com:8123", "http://10.0.0.5:8123"):
        with pytest.raises(ValueError):
            parse_profile(json.dumps(document(password, origin=origin)).encode())
    with pytest.raises(ValueError):
        parse_profile(
            json.dumps(
                {
                    "reader": "pages",
                    "origin": "http://127.0.0.1:8123",
                    "credential_file": "/run/key",
                }
            ).encode()
        )
    # The resolver follows the profile: public addresses only, unless it allows others.
    assert TableSource(profile(password))._resolve is resolve_public_address
    assert TableSource(allowed)._resolve is table_reader._any_address
    assert await table_reader._any_address("10.0.0.5") == private
    # A profile names an origin, and no bearer credential beside its password file.
    with pytest.raises(ValueError):
        TableSource(parse_profile(json.dumps({**document(password), "origin": None}).encode()))
    with pytest.raises(ValueError):
        TableSource(profile(password, credential_file="/run/credentials/key"))


async def test_the_worker_runs_the_table_reader_and_builds_no_transport_before_a_turn(
    password: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the worker does not run the `table` reader, when holding a profile
    opens a transport before its first turn, or when the transport the reader built
    reads the process's proxy settings or stays open after the backend closed."""
    assert service_backend.READERS["table"] is TableSource
    built: list[dict[str, Any]] = []
    closed: list[int] = []

    class _Opened(httpx.AsyncBaseTransport):
        def __init__(self, **options: Any) -> None:
            built.append(options)

        async def aclose(self) -> None:
            closed.append(1)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _Opened)
    held = profile(password)
    backend = ServiceBackend([held])
    assert (backend.readers, backend.digests, built) == (["table"], [held.digest], [])
    binding = dataclasses.replace(BINDING, profile_digest=held.digest)
    await backend.bind(binding)
    await backend.bind(binding)
    assert built == [{"retries": 0, "trust_env": False}]
    await backend.aclose()
    assert closed == [1]
    # A profile's every key is inside the digest an administrator approves.
    assert profile(password, allow_private=True).digest != held.digest
    assert profile(password, namespaces=["team", "other"]).digest != held.digest


async def test_an_outage_mid_listing_resumes_from_the_checkpoint(password: Path) -> None:
    """Fails when a turn whose third listing page of five answers 503 does not end
    `upstream_unavailable`, when the turn after it lists again from the first page,
    when a copy is retired before a listing was read whole, or when the import of
    every row does not complete."""
    table, loom, held = Table(_rows(9)), _Held(), profile(password, page_rows=2)
    # A copy of a row the table does not hold: only a whole listing may retire it.
    loom.copies["row-0"] = "r"
    table.instead[("listing", 3)] = httpx.Response(503)

    first = await _turn(loom, table, held)
    assert (first.error, first.listing) == ("upstream_unavailable", "partial")
    assert (first.counts["uploaded"], first.retired, loom.retired) == (4, 0, [])
    # The checkpoint holds the id in base64.
    resumed = {"at": START_MS + 4000, "id": "cm93LTQ=", "more": True, "whole": True}
    assert json.loads(loom.checkpoint) == resumed

    del table.sent[:]
    second = await _turn(loom, table, held)
    cursors = [(values["at"], values["id"]) for values in table.of("listing")]
    assert cursors == [
        (f"{START_MS // 1000 + 4}.000", "row-4"),
        (f"{START_MS // 1000 + 6}.000", "row-6"),
        (f"{START_MS // 1000 + 8}.000", "row-8"),
    ]
    assert (second.error, second.counts["uploaded"], second.counts["listed"]) == ("", 5, 5)
    assert sorted(loom.copies) == ["row-0", *(f"row-{n}" for n in range(1, 10))]
    # The listing that went on from a checkpoint named only its rest: no copy goes.
    assert (second.retired, loom.retired) == (0, [])

    # The next full listing reads the table whole, uploads nothing, and only then is
    # the copy of the absent row retired.
    del table.sent[:]
    third = await _turn(loom, table, held)
    assert (third.listing, third.counts["unchanged"], third.counts["uploaded"]) == (
        "complete",
        9,
        0,
    )
    assert table.of("listing")[0]["at"] == "0.000" and table.of("body") == []
    assert loom.retired == ["row-0"]
