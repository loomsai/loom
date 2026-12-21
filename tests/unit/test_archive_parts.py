"""The ZIP reader over an export's upload parts (`server/knowledge/app/archive_parts.py`):
members and bytes equal to `zipfile`'s over the whole file at every split, ZIP64, two
parts held at most, every refusal with a code and no member name, the bounds checked
before the work they bound, the store reached only from the event loop and the rest only
from the reader's one thread, and parts read only from the caller's namespace."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import io
import json
import struct
import threading
import tracemalloc
import warnings
import zipfile
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.core.admission import json_values
from server.knowledge.app import archive_parts
from server.knowledge.app.archive_parts import (
    ArchiveReader,
    ArchiveUnreadable,
    MemberTooLarge,
    locate_parts,
    open_archive,
)
from server.knowledge.domain import slack_archive
from server.knowledge.domain.slack import ts_of
from server.knowledge.domain.slack_archive import parse_day
from server.knowledge.store import blobs, ingestions, pg_uploads
from tests.unit.slack_archive_fake import FakeUploads, build_export, split
from tests.unit.slack_fake import FakeSlack

ORG, NS = "acme", "chat"
CHANNELS = (("C0123ABCD", "design"), ("C0123ABCF", "random"), ("C0123ABCG", "planning"))
SENTINEL = "sentinel-room"


@pytest.fixture
def uploads(monkeypatch: pytest.MonkeyPatch) -> FakeUploads:
    return FakeUploads().install(monkeypatch)


def _fake() -> FakeSlack:
    """Three channels, five days each, twenty messages a day of text that hardly
    compresses, so an export spans several 64 KiB parts."""
    fake = FakeSlack()
    for cid, name in CHANNELS:
        fake.channel(cid, name)
        fake.messages[cid] = [
            {
                "type": "message",
                "user": "U0000ANA1",
                "ts": ts_of(datetime(2026, 3, 1 + day, 9, i, tzinfo=UTC)),
                "text": "".join(
                    hashlib.sha256(f"{cid}{day}{i}{k}".encode()).hexdigest() for k in range(16)
                ),
            }
            for day in range(5)
            for i in range(20)
        ]
    return fake


def _zip(
    members: Mapping[str, bytes], method: int = zipfile.ZIP_DEFLATED, *, comment: bytes = b""
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.comment = comment
        for name, data in members.items():
            zf.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), data, method)
    return buf.getvalue()


async def _open(uploads: FakeUploads, data: bytes, part_bytes: int = 64 * 1024) -> ArchiveReader:
    shas = uploads.put_parts(ORG, NS, split(data, part_bytes))
    return await open_archive(ORG, NS, await locate_parts(ORG, NS, shas))


async def _refused(
    uploads: FakeUploads, data: bytes, part_bytes: int = 64 * 1024
) -> ArchiveUnreadable:
    with pytest.raises(ArchiveUnreadable) as e:
        reader = await _open(uploads, data, part_bytes)
        for m in reader.members:
            await reader.read(m)
    return e.value


def _entry_at(data: bytes, name: str) -> int:
    """The offset of `name`'s central directory entry."""
    offset = struct.unpack_from("<L", data, len(data) - 6)[0]
    while data[offset : offset + 4] == b"PK\x01\x02":
        n, extra, comment = struct.unpack_from("<3H", data, offset + 28)
        if data[offset + 46 : offset + 46 + n].decode() == name:
            return offset
        offset += 46 + n + extra + comment
    raise AssertionError(name)


def _patched(data: bytes, at: int, fmt: str, value: int) -> bytes:
    out = bytearray(data)
    struct.pack_into(fmt, out, at, value)
    return bytes(out)


def _names(data: bytes) -> list[str]:
    return [n for n in zipfile.ZipFile(io.BytesIO(data)).namelist() if not n.endswith("/")]


@pytest.mark.parametrize("part_bytes", [2**20, 64 * 1024, 4096])
async def test_members_and_bytes_equal_zipfiles_at_every_split(
    uploads: FakeUploads, part_bytes: int
) -> None:
    data = build_export(_fake())
    whole = zipfile.ZipFile(io.BytesIO(data))
    assert len(split(data, 64 * 1024)) >= 3

    reader = await _open(uploads, data, part_bytes)

    assert [m.name for m in reader.members] == _names(data)
    for m in reader.members:
        assert await reader.read(m) == whole.read(m.name)
        assert (m.size, m.compressed) == (
            whole.getinfo(m.name).file_size,
            whole.getinfo(m.name).compress_size,
        )
        assert reader.member(m.name) is m
    assert reader.member("design/") is None


async def test_a_zip64_export_reads_the_same(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(zipfile, "ZIP64_LIMIT", 1000)
        m.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 5)
        data = build_export(_fake())
    assert b"PK\x06\x07" in data[-200:]  # the writer used the ZIP64 records
    whole = zipfile.ZipFile(io.BytesIO(data))

    reader = await _open(uploads, data)

    assert [m.name for m in reader.members] == _names(data)
    for member in reader.members:
        assert await reader.read(member) == whole.read(member.name)


async def test_a_stored_export_reads(uploads: FakeUploads) -> None:
    data = build_export(_fake(), method=zipfile.ZIP_STORED)
    whole = zipfile.ZipFile(io.BytesIO(data))

    reader = await _open(uploads, data)

    assert all(m.size == m.compressed for m in reader.members)
    for m in reader.members:
        assert await reader.read(m) == whole.read(m.name)


async def test_a_member_across_many_parts_reads_holding_two_parts_at_most(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"".join(hashlib.sha256(bytes([i % 256, i // 256])).digest() for i in range(8000))
    data = _zip({"design/2026-03-01.json": body}, zipfile.ZIP_STORED)
    caches: list[OrderedDict[int, bytes]] = []

    class Cache(OrderedDict[int, bytes]):
        def __init__(self) -> None:
            super().__init__()
            caches.append(self)

    held: list[int] = []
    read_part = blobs.read

    async def counted(*args: Any, **kwargs: Any) -> bytes | None:
        held.append(len(caches[-1]) + 1)  # the parts cached, and the one this read loads
        part: bytes | None = await read_part(*args, **kwargs)
        return part

    monkeypatch.setattr(archive_parts, "OrderedDict", Cache)
    monkeypatch.setattr(blobs, "read", counted)
    shas = uploads.put_parts(ORG, NS, split(data, 64 * 1024))
    assert len(shas) == 4

    reader = await open_archive(ORG, NS, await locate_parts(ORG, NS, shas))
    before = len(uploads.reads)
    read = await reader.read(reader.members[0])

    assert read == body
    assert max(held) == archive_parts.PARTS_CACHED == 2
    assert uploads.reads[before:][:4] == shas[:4]


async def test_the_parts_are_located_in_one_lookup_in_their_order(uploads: FakeUploads) -> None:
    shas = uploads.put_parts(ORG, NS, split(build_export(_fake()), 4096))
    assert len(shas) > 20
    order = [*shas[1:], shas[0], shas[1]]  # a part may repeat: two equal cuts share a hash

    parts = await locate_parts(ORG, NS, order)

    assert uploads.locates == [order]
    assert [p.sha256 for p in parts] == order
    assert [p.size for p in parts] == [len(uploads.originals[(ORG, NS, s)]) for s in order]


async def test_a_missing_part_is_parts_missing(uploads: FakeUploads) -> None:
    shas = uploads.put_parts(ORG, NS, split(build_export(_fake()), 64 * 1024))
    del uploads.originals[(ORG, NS, shas[1])]

    with pytest.raises(ArchiveUnreadable) as e:
        await locate_parts(ORG, NS, shas)

    assert (e.value.code, e.value.reason) == ("archive_parts_missing", "part_not_found")


async def test_a_part_the_store_cannot_read_is_parts_missing(uploads: FakeUploads) -> None:
    shas = uploads.put_parts(ORG, NS, split(build_export(_fake()), 64 * 1024))
    uploads.unreadable.add(shas[-1])
    parts = await locate_parts(ORG, NS, shas)

    with pytest.raises(ArchiveUnreadable) as e:
        await open_archive(ORG, NS, parts)

    assert (e.value.code, e.value.reason) == ("archive_parts_missing", "part_unreadable")


async def test_a_part_past_its_bound_is_refused_before_any_read(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = uploads.put_parts(ORG, NS, split(build_export(_fake()), 8192))
    monkeypatch.setattr(archive_parts, "PART_MAX_BYTES", 8192)
    assert len(await locate_parts(ORG, NS, shas)) == len(shas)
    monkeypatch.setattr(archive_parts, "PART_MAX_BYTES", 8191)

    with pytest.raises(ArchiveUnreadable) as e:
        await locate_parts(ORG, NS, shas)

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "part_too_large")
    assert uploads.reads == []


def _failing_after(n: int, read: Any) -> Any:
    """`read`, raising a store outage from its call after the `n`th on."""
    calls = 0

    async def flaky(*args: Any, **kwargs: Any) -> bytes | None:
        nonlocal calls
        calls += 1
        if calls > n:
            raise ConnectionResetError("the store went away")
        result: bytes | None = await read(*args, **kwargs)
        return result

    return flaky


async def test_a_store_outage_at_any_read_stays_the_stores_error(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A comment across many small parts, so zipfile reads the parts holding its end
    # record again past the two held, where it takes an OSError for a file that is no ZIP.
    days = {f"design/2026-03-{d:02d}.json": bytes(range(256)) * 40 for d in range(1, 9)}
    data = _zip(days, zipfile.ZIP_STORED, comment=b"c" * 30_000)
    parts = await locate_parts(ORG, NS, uploads.put_parts(ORG, NS, split(data, 4096)))
    held = blobs.read

    async def read_all() -> None:
        reader = await open_archive(ORG, NS, parts)
        for m in reader.members:
            await reader.read(m)

    await read_all()
    reads = len(uploads.reads)
    assert reads > len(parts)
    for fail_at in range(reads):
        monkeypatch.setattr(blobs, "read", _failing_after(fail_at, held))
        with pytest.raises(ConnectionResetError):
            await read_all()


async def test_an_os_error_inside_zipfile_is_unreadable(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A store's error reaches zipfile wrapped, and stays the store's (above): an OSError
    # that reaches the reader bare comes from the file's offsets.
    reader = await _open(uploads, _zip({"channels.json": b"[]"}))

    def failing(self: archive_parts._PartsView, b: Any) -> int:
        raise OSError("negative seek position")

    monkeypatch.setattr(archive_parts._PartsView, "readinto", failing)

    with pytest.raises(ArchiveUnreadable) as e:
        await reader.read(reader.members[0])

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "bad_zip")


async def test_an_export_missing_its_last_part_has_no_end_record(uploads: FakeUploads) -> None:
    shas = uploads.put_parts(ORG, NS, split(build_export(_fake()), 64 * 1024))

    with pytest.raises(ArchiveUnreadable) as e:
        await open_archive(ORG, NS, await locate_parts(ORG, NS, shas[:-1]))

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "no_end_record")


async def test_an_end_record_whose_comment_misses_the_end_is_refused(uploads: FakeUploads) -> None:
    data = _zip({"channels.json": b"[]"}) + b"trailing"

    e = await _refused(uploads, data)

    assert e.reason == "no_end_record"


async def test_a_flipped_byte_fails_the_crc_check(uploads: FakeUploads) -> None:
    body = b"the channel's words " * 50
    data = bytearray(_zip({f"{SENTINEL}/2026-03-01.json": body}, zipfile.ZIP_STORED))
    data[data.index(body) + 7] ^= 0x01

    e = await _refused(uploads, bytes(data))

    assert (e.code, e.reason) == ("archive_unreadable", "bad_zip")
    assert SENTINEL not in str(e)


async def test_a_local_header_naming_another_member_is_bad_zip(uploads: FakeUploads) -> None:
    name = f"{SENTINEL}/2026-03-01.json"
    data = bytearray(_zip({name: b"[]"}))
    at = data.index(name.encode())  # the local header's name comes first
    data[at] = ord("t")

    e = await _refused(uploads, bytes(data))

    assert (e.code, e.reason) == ("archive_unreadable", "bad_zip")
    assert SENTINEL not in str(e) and SENTINEL not in e.reason


@pytest.mark.parametrize(
    ("offset", "value", "reason"),
    [(8, 0x1, "encrypted"), (10, 12, "method_unsupported")],
    ids=["encrypted", "method"],
)
async def test_an_entry_this_cannot_read_is_refused_at_open(
    uploads: FakeUploads, offset: int, value: int, reason: str
) -> None:
    name = f"{SENTINEL}/2026-03-01.json"
    data = _zip({"channels.json": b"[]", name: b"[]"})
    data = _patched(data, _entry_at(data, name) + offset, "<H", value)

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, data)

    assert (e.value.code, e.value.reason) == ("archive_unreadable", reason)
    assert SENTINEL not in str(e.value)


async def test_a_repeated_member_name_is_refused(uploads: FakeUploads) -> None:
    buf = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(buf, "w") as zf:
        warnings.simplefilter("ignore", UserWarning)  # zipfile warns of the repeat it writes
        zf.writestr("design/2026-03-01.json", b"[]")
        zf.writestr("design/2026-03-01.json", b"[1]")

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, buf.getvalue())

    assert e.value.reason == "duplicate_member"


async def test_entries_sharing_one_members_bytes_are_refused_at_open(
    uploads: FakeUploads,
) -> None:
    body = b"".join(hashlib.sha256(bytes([i])).digest() for i in range(64))
    names = [f"{SENTINEL}/2026-03-0{d}.json" for d in range(1, 4)]
    data = _zip({names[0]: body, names[1]: b"[]", names[2]: b"[]"}, zipfile.ZIP_STORED)
    first = _entry_at(data, names[0])
    size = struct.unpack_from("<L", data, first + 20)[0]  # its compressed size
    offset = struct.unpack_from("<L", data, first + 42)[0]  # its local header's
    for name in names[1:]:  # each entry names the first member's bytes, as a ZIP bomb's do
        at = _entry_at(data, name)
        data = _patched(_patched(data, at + 20, "<L", size), at + 42, "<L", offset)

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, data)

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "members_overlap")
    assert SENTINEL not in str(e.value)


async def test_a_member_declaring_past_the_inflation_ratio_is_refused_at_open(
    uploads: FakeUploads,
) -> None:
    name = f"{SENTINEL}/2026-03-01.json"
    data = _zip({"channels.json": b"[]", name: b'[{"text": "hello"}]'})
    at = _entry_at(data, name)  # its inflated size is at +24, its compressed size at +20
    most = archive_parts.INFLATE_RATIO_MAX * struct.unpack_from("<L", data, at + 20)[0]
    assert (await _open(uploads, _patched(data, at + 24, "<L", most))).member(name)

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, _patched(data, at + 24, "<L", most + 1))

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "ratio_too_high")
    assert SENTINEL not in str(e.value)


async def test_a_zero_filled_member_is_past_the_inflation_ratio(uploads: FakeUploads) -> None:
    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, _zip({"design/2026-03-01.json": b"\x00" * 2**20}))

    assert e.value.reason == "ratio_too_high"


def _eocd(data: bytes) -> int:
    return len(data) - 22


@pytest.mark.parametrize(
    ("field", "fmt", "value", "reason"),
    [
        (10, "<H", 0xFFFF, "zip64_locator_missing"),
        (12, "<L", 0xFFFFFFFF, "zip64_locator_missing"),
        (4, "<H", 1, "multi_disk"),
        (6, "<H", 1, "multi_disk"),
        (8, "<H", 1, "multi_disk"),
    ],
    ids=["entries_sentinel", "size_sentinel", "disk", "directory_disk", "entries_on_disk"],
)
async def test_an_end_record_this_cannot_trust_is_refused(
    uploads: FakeUploads, field: int, fmt: str, value: int, reason: str
) -> None:
    data = _zip({"channels.json": b"[]", "users.json": b"[]"})

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, _patched(data, _eocd(data) + field, fmt, value))

    assert (e.value.code, e.value.reason) == ("archive_unreadable", reason)


async def test_a_zip64_locator_naming_another_disk_is_multi_disk(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 1)
        data = _zip({"channels.json": b"[]", "users.json": b"[]"})
    locator = data.rindex(b"PK\x06\x07")

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, _patched(data, locator + 16, "<L", 2))

    assert e.value.reason == "multi_disk"


async def test_a_zip64_locator_pointing_away_from_its_record_is_refused(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 1)
        data = _zip({"channels.json": b"[]", "users.json": b"[]"})
    locator = data.rindex(b"PK\x06\x07")
    record_at = struct.unpack_from("<Q", data, locator + 8)[0]

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, _patched(data, locator + 8, "<Q", record_at - 1))

    assert e.value.reason == "no_end_record"


async def test_the_zip64_record_wins_over_the_plain_values(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 1)
        data = _zip({f"design/2026-03-0{i}.json": b"[]" for i in range(1, 8)})
    # Plain values that would refuse, behind a ZIP64 record that holds the true ones.
    data = _patched(_patched(data, _eocd(data) + 4, "<H", 1), _eocd(data) + 10, "<H", 0xFFFF)

    reader = await _open(uploads, data)

    assert len(reader.members) == 7


class _Spied:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("zipfile read a directory past its bounds")


@pytest.mark.parametrize("where", ["end_record_offset", "zip64_record_offset", "prepended_bytes"])
async def test_a_directory_away_from_the_end_records_is_refused_before_zipfile_reads_it(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    members = {"channels.json": b"[]", "users.json": b"[]"}
    if where == "end_record_offset":
        data = _zip(members)
        offset = struct.unpack_from("<L", data, _eocd(data) + 16)[0]
        data = _patched(data, _eocd(data) + 16, "<L", offset + 1)
    elif where == "zip64_record_offset":
        with monkeypatch.context() as m:
            m.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 1)
            data = _zip(members)
        record = data.rindex(b"PK\x06\x06")
        offset = struct.unpack_from("<Q", data, record + 48)[0]
        data = _patched(data, record + 48, "<Q", offset + 1)
    else:
        data = b"MZ" + b"\x00" * 62 + _zip(members)  # a self-extractor's stub
    monkeypatch.setattr(archive_parts.zipfile, "ZipFile", _Spied)

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, data)

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "directory_misplaced")


async def test_too_many_members_is_refused_before_zipfile_reads_the_directory(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = build_export(_fake())
    monkeypatch.setattr(archive_parts, "MEMBERS_MAX", 5)
    monkeypatch.setattr(archive_parts.zipfile, "ZipFile", _Spied)

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, data)

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "too_many_members")


async def test_a_directory_past_its_byte_bound_is_refused_before_zipfile_reads_it(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = build_export(_fake())
    monkeypatch.setattr(archive_parts, "CD_MAX_BYTES", 512)
    monkeypatch.setattr(archive_parts.zipfile, "ZipFile", _Spied)

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, data)

    assert e.value.reason == "too_many_members"


async def test_an_end_record_undercounting_its_entries_is_still_bounded(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _zip({f"design/2026-03-0{i}.json": b"[]" for i in range(1, 8)})
    data = _patched(_patched(data, _eocd(data) + 8, "<H", 2), _eocd(data) + 10, "<H", 2)
    monkeypatch.setattr(archive_parts, "MEMBERS_MAX", 5)
    monkeypatch.setattr(archive_parts.zipfile, "ZipFile", _Spied)

    with pytest.raises(ArchiveUnreadable) as e:
        await _open(uploads, data)

    assert e.value.reason == "too_many_members"


async def test_a_member_past_its_bound_is_refused_before_any_read(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = f"{SENTINEL}/2026-03-01.json"
    data = _zip({"channels.json": b"[]", name: b"[" + b"1," * 2000 + b"1]"}, zipfile.ZIP_STORED)
    reader = await _open(uploads, data, part_bytes=1024)
    monkeypatch.setattr(slack_archive, "MEMBER_MAX_BYTES", 1024)
    member = reader.member(name)
    assert member is not None
    before = list(uploads.reads)

    with pytest.raises(MemberTooLarge) as e:
        await reader.read(member)
    with pytest.raises(MemberTooLarge):
        await reader.read_json(member, parse_day)

    assert uploads.reads == before
    assert (e.value.name, e.value.size, e.value.bound) == (name, member.size, "bytes")
    assert "bytes bound" in str(e.value) and SENTINEL not in str(e.value)
    assert await reader.read(reader.members[0]) == b"[]"


async def test_a_member_past_its_value_bound_is_refused_before_it_is_parsed(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = f"{SENTINEL}/2026-03-01.json"
    body = b"[" + b",".join([b'{"a":[]}'] * 100) + b"]"
    reader = await _open(uploads, _zip({"channels.json": b"[]", name: body}))
    member = reader.member(name)
    assert member is not None
    parsed: list[bytes] = []

    def parse(raw: bytes) -> list[Any]:
        parsed.append(raw)
        return list(json.loads(raw))

    monkeypatch.setattr(slack_archive, "MEMBER_VALUES_MAX", json_values(body))
    assert len(await reader.read_json(member, parse)) == 100
    monkeypatch.setattr(slack_archive, "MEMBER_VALUES_MAX", json_values(body) - 1)

    with pytest.raises(MemberTooLarge) as e:
        await reader.read_json(member, parse)

    assert len(parsed) == 1
    assert (e.value.name, e.value.size, e.value.bound) == (name, member.size, "values")
    assert "values bound" in str(e.value) and SENTINEL not in str(e.value)
    assert await reader.read(member) == body  # the bound is the parse's


@pytest.mark.parametrize(
    "raw",
    [
        b"[" + b"{}," * 20_000 + b"{}]",
        b"[" + b",".join(b'{"k%d":1000}' % i for i in range(20_000)) + b"]",
        b"[" + b",".join(b'{"k%d":"\xf0\x9f\x98\x80"}' % i for i in range(20_000)) + b"]",
        b"[" + b",".join([b"[" * 50 + b"0" + b"]" * 50] * 400) + b"]",
        b'["' + b"a" * 2**20 + b'\xf0\x9f\x98\x80"]',
    ],
    ids=["empty_objects", "distinct_keys", "wide_strings", "nested_lists", "one_wide_string"],
)
def test_a_parse_takes_at_most_the_stated_bound(raw: bytes) -> None:
    """Pins the bound stated beside `MEMBER_MAX_BYTES`: up to 8 times a member's bytes
    for its text, decoded and in its strings, and about 110 bytes a JSON value."""
    tracemalloc.start()
    try:
        parsed = json.loads(raw)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert parsed
    assert peak <= 8 * len(raw) + 110 * json_values(raw) + 4096  # and the parser's own few KiB


class _Inflating:
    """A decompressor that records how many bytes each call gave."""

    def __init__(self, inner: Any, outputs: list[int]) -> None:
        self._inner = inner
        self._outputs = outputs

    def decompress(self, data: bytes, max_length: int = 0) -> bytes:
        out: bytes = self._inner.decompress(data, max_length)
        self._outputs.append(len(out))
        return out

    def flush(self, *args: Any) -> bytes:
        out: bytes = self._inner.flush(*args)
        self._outputs.append(len(out))
        return out

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def test_a_member_inflating_past_its_declared_size_stops_at_it(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "design/2026-03-01.json"
    data = _zip({name: b"\x00" * 8 * 2**20})
    data = _patched(data, _entry_at(data, name) + 24, "<L", 10)  # the directory's inflated size
    inflated: list[int] = []
    pulled: list[int] = []
    decompressor, read = zipfile._get_decompressor, zipfile.ZipExtFile.read  # type: ignore[attr-defined]

    def counted(self: zipfile.ZipExtFile, n: int | None = -1) -> bytes:
        out = read(self, n)
        pulled.append(len(out))
        return out

    monkeypatch.setattr(
        zipfile, "_get_decompressor", lambda t: _Inflating(decompressor(t), inflated)
    )
    monkeypatch.setattr(zipfile.ZipExtFile, "read", counted)
    reader = await _open(uploads, data)

    with pytest.raises(ArchiveUnreadable) as e:
        await reader.read(reader.members[0])

    assert (e.value.code, e.value.reason) == ("archive_unreadable", "bad_zip")
    assert sum(pulled) <= 10
    assert inflated and max(inflated) <= archive_parts.FEED_BYTES


async def test_the_store_is_read_on_the_loop_and_the_zip_on_worker_threads(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    view_threads: list[int] = []
    real = archive_parts._PartsView.readinto

    def recorded(self: archive_parts._PartsView, b: Any) -> int:
        view_threads.append(threading.get_ident())
        return real(self, b)

    monkeypatch.setattr(archive_parts._PartsView, "readinto", recorded)
    loop_thread = threading.get_ident()

    reader = await _open(uploads, build_export(_fake()))
    for m in reader.members:
        await reader.read(m)

    assert view_threads and loop_thread not in view_threads
    assert uploads.read_threads and set(uploads.read_threads) == {loop_thread}


async def test_read_json_parses_on_the_worker_thread_that_read(uploads: FakeUploads) -> None:
    reader = await _open(uploads, build_export(_fake()))
    member = reader.member(f"design/{date(2026, 3, 1)}.json")
    assert member is not None
    parsed_on: list[int] = []

    def parse(raw: bytes) -> list[dict[str, Any]]:
        parsed_on.append(threading.get_ident())
        return parse_day(raw)

    parsed = await reader.read_json(member, parse)

    assert parsed == parse_day(await reader.read(member))
    assert len(parsed) == 20
    assert parsed_on and threading.get_ident() not in parsed_on


_CALLER: contextvars.ContextVar[str] = contextvars.ContextVar("caller", default="")


async def test_every_step_of_every_archive_runs_on_the_readers_one_thread(
    uploads: FakeUploads, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: set[str] = set()
    callers: set[str] = set()
    real_readinto, real_read = archive_parts._PartsView.readinto, blobs.read

    def recorded(self: archive_parts._PartsView, b: Any) -> int:
        threads.add(threading.current_thread().name)
        return real_readinto(self, b)

    async def store_read(*args: Any, **kwargs: Any) -> bytes | None:
        callers.add(_CALLER.get())
        part: bytes | None = await real_read(*args, **kwargs)
        return part

    def parse(raw: bytes) -> list[dict[str, Any]]:
        threads.add(threading.current_thread().name)
        return parse_day(raw)

    monkeypatch.setattr(archive_parts._PartsView, "readinto", recorded)
    monkeypatch.setattr(blobs, "read", store_read)

    async def read_all(caller: str, data: bytes) -> None:
        _CALLER.set(caller)
        reader = await _open(uploads, data, part_bytes=4096)
        for m in reader.members:
            await reader.read_json(m, parse)

    exports = (build_export(_fake()), build_export(_fake(), method=zipfile.ZIP_STORED))
    await asyncio.gather(read_all("first", exports[0]), read_all("second", exports[1]))

    assert len(threads) == 1 and threads.pop().startswith("loom-archive")
    assert callers == {"first", "second"}  # each part read runs in its caller's context


async def test_the_view_refuses_to_wait_on_its_own_event_loop(uploads: FakeUploads) -> None:
    shas = uploads.put_parts(ORG, NS, [_zip({"channels.json": b"[]"})])
    parts = await locate_parts(ORG, NS, shas)
    view = archive_parts._PartsView(asyncio.get_running_loop(), ORG, NS, parts)

    with pytest.raises(RuntimeError):
        view.read(4)


async def test_parts_of_another_namespace_read_as_missing(uploads: FakeUploads) -> None:
    shas = uploads.put_parts(ORG, "other", split(build_export(_fake()), 64 * 1024))

    with pytest.raises(ArchiveUnreadable) as e:
        await locate_parts(ORG, NS, shas)

    assert (e.value.code, e.value.reason) == ("archive_parts_missing", "part_not_found")


async def test_the_fake_uploads_answer_the_upload_lookups(uploads: FakeUploads) -> None:
    upload_id, sha = uploads.put(ORG, NS, b"bytes", actor="human:ana")

    row = await ingestions.get_upload(ORG, NS, upload_id)

    assert row is not None and (row["sha256"], row["actor"], row["size"]) == (sha, "human:ana", 5)
    assert await pg_uploads.get(ORG, NS, upload_id) == row
    assert await ingestions.get_upload(ORG, "other", upload_id) is None
