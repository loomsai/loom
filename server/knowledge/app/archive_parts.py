"""A workspace export read in place from its upload parts: a read-only ZIP reader over
the ordered parts that keeps its memory bounded.

The parts are the uploaded file's bytes in order, each a stored original
(`server/knowledge/store/blobs.py`) read by hash, because the upload rows may have expired
by the time the archive is read; all of them are located in one store read. Every read is
scoped by the caller's org and namespace, so a part held only in another namespace reads
as missing. A part past `PART_MAX_BYTES` is `archive_unreadable` and a part the store
cannot read whole is `archive_parts_missing`; a store that fails raises its own error,
never one that reads as a bad file.

`zipfile` reads the parts through `_PartsView`, one seekable file over them that loads
each covering part whole (an object read is whole-object only) and holds at most
`PARTS_CACHED` of them, the one loading included. The end records are checked by hand
first: one disk, and a central directory of at most `CD_MAX_BYTES` holding at most
`MEMBERS_MAX` entries, because `zipfile` reads the whole directory and builds every entry
before a caller sees how many there are. The directory must end where the end records
start, as an export has no bytes before its first entry. The record checked is the one
`zipfile` reads, and a ZIP64 record is taken over the plain one whenever its locator is
present. From the directory alone, before any member is read, the members' compressed
sizes must add up to no more than the bytes before the directory, and no member may
declare more than `INFLATE_RATIO_MAX` times its compressed size: members, even entries
that share bytes, then inflate to at most that many times the archive's size in all.

Every `zipfile` call, inflation and parse runs on the module's one worker thread, so at
most one archive step runs in a process and a part read that waits on the store holds no
thread of the default executor; the view reaches the store on the event loop. A member
past `MEMBER_MAX_BYTES` by its directory sizes is refused before any of it is read. The
rest is inflated `FEED_BYTES` at a time: `zipfile` stops at the declared size and checks
the CRC, so a member that inflates past its size ends as `bad_zip` with bounded memory.
`read_json` counts a member's JSON values before it parses them, as
`server/core/admission.py` does, and refuses a member past `MEMBER_VALUES_MAX`. Peak
memory is the central directory while it is parsed, one entry per member, two parts of
at most `PART_MAX_BYTES`, and one member with, in `read_json`, its parse tree: up to 8
times its bytes for its text and about 110 bytes for each of its values, as measured
beside `slack_archive.MEMBER_MAX_BYTES`; about 0.77 GiB for one member at both bounds.

Member names are keys only: nothing is written to disk, and no reason code, exception
text or log line holds a member name, which can carry a channel's name.
"""

from __future__ import annotations

import asyncio
import bisect
import contextvars
import functools
import io
import itertools
import logging
import struct
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from server.core.admission import json_values
from server.knowledge.domain import slack_archive
from server.knowledge.store import blobs

log = logging.getLogger(__name__)

# not a setting: the ZIP format's end record plus its longest comment
TAIL_MAX: Final = 22 + 65_535
# not a setting: bounds the memory the central directory takes while zipfile parses it
CD_MAX_BYTES: Final = 64 * 2**20
# not a setting: bounds the member list (about 1,400 channel-years of day files)
MEMBERS_MAX: Final = 500_000
PARTS_CACHED: Final = 2  # not a setting: the parts held at once
# One part's stored size, as large as the default upload bound: a part is held whole
PART_MAX_BYTES: Final = 64 * 2**20  # not a setting: the reader's stated memory bound
FEED_BYTES: Final = 2**20  # not a setting: the bytes asked of a member per read call
# A member's inflated size over its compressed size: an export's JSON deflates about 10 to
# 20 times, a day file of one repeated message about 60, and a zero-filled one about 1,000
INFLATE_RATIO_MAX: Final = 100  # not a setting: bounds what an archive can inflate to

# The end record: signature, disk, directory disk, entries on this disk, entries,
# directory size, directory offset, comment length.
_EOCD = struct.Struct("<4s4H2LH")
# The ZIP64 locator: signature, directory disk, the ZIP64 record's offset, disks.
_LOCATOR = struct.Struct("<4sLQL")
# The ZIP64 end record: signature, record size, two versions, disk, directory disk,
# entries on this disk, entries, directory size, directory offset.
_EOCD64 = struct.Struct("<4sQ2H2L4Q")
_EOCD_SIG = b"PK\x05\x06"
_LOCATOR_SIG = b"PK\x06\x07"
_EOCD64_SIG = b"PK\x06\x06"
_ENTRY_SIG = b"PK\x01\x02"  # starts every directory entry
_ENCRYPTED = 0x1
_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
# What zipfile raises for a file that is no readable ZIP: the file's fault, never a store's,
# whose errors reach zipfile as _StoreFault. An OSError is a seek or a read the file's
# offsets make fail.
_BAD_ZIP = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    UnicodeDecodeError,
    NotImplementedError,
    OSError,
)
# Runs every archive step: one at a time in a process, and a part read waiting on the
# store holds this thread, never one of the default executor's
_STEPS: Final = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-archive")

Code = Literal["archive_unreadable", "archive_parts_missing"]
Bound = Literal["bytes", "values"]  # the member bound `MemberTooLarge` names


@dataclass(frozen=True, slots=True)
class ArchivePart:
    sha256: str
    size: int
    stored: blobs.Stored


@dataclass(frozen=True, slots=True)
class ArchiveMember:
    name: str
    size: int
    compressed: int
    info: zipfile.ZipInfo = field(repr=False, compare=False)


class ArchiveUnreadable(Exception):
    """The archive cannot be read: `archive_unreadable` when the file is no export this
    reads, `archive_parts_missing` when its stored parts are gone. `reason` is a code."""

    def __init__(self, code: Code, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


class MemberTooLarge(Exception):
    """A member past `MEMBER_MAX_BYTES` by its directory sizes (`bound` "bytes"), or one
    `read_json` finds past `MEMBER_VALUES_MAX` JSON values (`bound` "values"); its text
    names no member."""

    def __init__(self, name: str, size: int, bound: Bound) -> None:
        super().__init__(f"a member of {size} bytes is past the member {bound} bound")
        self.name = name
        self.size = size
        self.bound = bound


class _StoreFault(Exception):
    """A part read the store failed, carried through zipfile, which takes an OSError for
    a bad file; the reader raises `cause` again, so a store outage stays retryable."""

    def __init__(self, cause: Exception) -> None:
        super().__init__("a part read failed in the store")
        self.cause = cause


async def locate_parts(org: str, namespace: str, shas: Sequence[str]) -> list[ArchivePart]:
    """The parts in the given order, located in one store read whatever their number;
    `archive_parts_missing` when one is not stored in the namespace, `archive_unreadable`
    when one is past `PART_MAX_BYTES`."""
    found = await blobs.locate_many(org, namespace, shas)
    if not found.keys() >= set(shas):
        log.warning("archive %s unreadable: %s", _label(shas), "part_not_found")
        raise ArchiveUnreadable("archive_parts_missing", "part_not_found")
    if any(stored.size > PART_MAX_BYTES for stored in found.values()):
        log.warning("archive %s unreadable: %s", _label(shas), "part_too_large")
        raise ArchiveUnreadable("archive_unreadable", "part_too_large")
    return [ArchivePart(sha256=sha, size=found[sha].size, stored=found[sha]) for sha in shas]


async def open_archive(org: str, namespace: str, parts: Sequence[ArchivePart]) -> ArchiveReader:
    """The archive the parts hold, its member list read: `ArchiveUnreadable` for a file
    that is no ZIP this reads, or past the directory bounds, before any member is read."""
    view = _PartsView(asyncio.get_running_loop(), org, namespace, parts)
    label = _label([p.sha256 for p in parts])
    zf, members = await _off_loop(label, _open, view)
    return ArchiveReader(zf, members, label)


class ArchiveReader:
    """An open archive: `members` is read once, at open, and each read inflates one member
    on the archive thread."""

    def __init__(self, zf: zipfile.ZipFile, members: tuple[ArchiveMember, ...], label: str) -> None:
        self.members = members
        self._by_name = {m.name: m for m in members}
        self._zf = zf
        self._label = label

    def member(self, name: str) -> ArchiveMember | None:
        return self._by_name.get(name)

    async def read(self, m: ArchiveMember) -> bytes:
        """The member's bytes; `MemberTooLarge` before any read past `MEMBER_MAX_BYTES`."""
        _check_size(m)
        return await _off_loop(self._label, self._pull, m)

    async def read_json[T](self, m: ArchiveMember, parse: Callable[[bytes], T]) -> T:
        """`parse` of the member's bytes, read and parsed on the archive thread, so only
        what `parse` keeps comes back to the event loop; `MemberTooLarge` before the parse
        when the bytes hold more than `MEMBER_VALUES_MAX` JSON values."""
        _check_size(m)
        return await _off_loop(self._label, lambda: parse(self._pull_json(m)))

    def _pull_json(self, m: ArchiveMember) -> bytes:
        raw = self._pull(m)
        if json_values(raw) > slack_archive.MEMBER_VALUES_MAX:
            raise MemberTooLarge(m.name, m.size, "values")
        return raw

    def _pull(self, m: ArchiveMember) -> bytes:
        chunks: list[bytes] = []
        with _unzipping(), self._zf.open(m.info) as f:
            while chunk := f.read(FEED_BYTES):
                chunks.append(chunk)
        return b"".join(chunks)


def _check_size(m: ArchiveMember) -> None:
    bound = slack_archive.MEMBER_MAX_BYTES
    if m.compressed > bound or m.size > bound:
        raise MemberTooLarge(m.name, max(m.compressed, m.size), "bytes")


def _label(shas: Sequence[str]) -> str:
    """The archive in a log line: its first part's hash, which its import job records."""
    return shas[0] if shas else "-"


async def _off_loop[T](label: str, fn: Callable[..., T], *args: Any) -> T:
    call = functools.partial(contextvars.copy_context().run, fn, *args)
    try:
        return await asyncio.get_running_loop().run_in_executor(_STEPS, call)
    except ArchiveUnreadable as e:
        log.warning("archive %s unreadable: %s", label, e.reason)
        raise


@contextmanager
def _unzipping() -> Iterator[None]:
    """zipfile's failures as the file's, with none of their text kept (it can quote a
    member name), and a store fault as the store's own error."""
    try:
        yield
    except _StoreFault as e:
        raise e.cause from None
    except _BAD_ZIP:
        raise ArchiveUnreadable("archive_unreadable", "bad_zip") from None


def _open(view: _PartsView) -> tuple[zipfile.ZipFile, tuple[ArchiveMember, ...]]:
    with _unzipping():
        cd_offset = _check_end(view)
        zf = zipfile.ZipFile(view)
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len({i.filename for i in infos}) != len(infos):
        raise ArchiveUnreadable("archive_unreadable", "duplicate_member")
    if any(i.flag_bits & _ENCRYPTED for i in infos):
        raise ArchiveUnreadable("archive_unreadable", "encrypted")
    if any(i.compress_type not in _METHODS for i in infos):
        raise ArchiveUnreadable("archive_unreadable", "method_unsupported")
    # Members that lie apart fit before the directory: a sum past its offset means entries
    # share bytes, refused here at open rather than when zipfile reads one.
    if sum(i.compress_size for i in infos) > cd_offset:
        raise ArchiveUnreadable("archive_unreadable", "members_overlap")
    if any(i.file_size > INFLATE_RATIO_MAX * i.compress_size for i in infos):
        raise ArchiveUnreadable("archive_unreadable", "ratio_too_high")
    return zf, tuple(ArchiveMember(i.filename, i.file_size, i.compress_size, i) for i in infos)


def _check_end(view: _PartsView) -> int:
    """Checks the end records zipfile is about to read, and bounds the directory they
    name, before zipfile reads it; the directory's offset."""
    size = view.size
    start = max(0, size - TAIL_MAX)
    tail = _read_at(view, start, size - start)
    at = _end_at(tail)
    if at < 0 or at + _EOCD.size > len(tail):
        raise ArchiveUnreadable("archive_unreadable", "no_end_record")
    _, disk, cd_disk, here, entries, cd_size, cd_offset, comment = _EOCD.unpack_from(tail, at)
    if at + _EOCD.size + comment != len(tail):
        raise ArchiveUnreadable("archive_unreadable", "no_end_record")
    cd_end = start + at
    locator = (
        _read_at(view, cd_end - _LOCATOR.size, _LOCATOR.size) if cd_end >= _LOCATOR.size else b""
    )
    if locator.startswith(_LOCATOR_SIG):
        _, locator_disk, record_at, disks = _LOCATOR.unpack(locator)
        if locator_disk != 0 or disks > 1:
            raise ArchiveUnreadable("archive_unreadable", "multi_disk")
        # Where every zipfile version reads the record: right before its locator.
        cd_end -= _LOCATOR.size + _EOCD64.size
        record = _read_at(view, cd_end, _EOCD64.size) if cd_end >= 0 else b""
        if record_at != cd_end or not record.startswith(_EOCD64_SIG):
            raise ArchiveUnreadable("archive_unreadable", "no_end_record")
        _, _, _, _, disk, cd_disk, here, entries, cd_size, cd_offset = _EOCD64.unpack(record)
    elif 0xFFFF in (disk, cd_disk, here, entries) or 0xFFFFFFFF in (cd_size, cd_offset):
        raise ArchiveUnreadable("archive_unreadable", "zip64_locator_missing")
    if disk != 0 or cd_disk != 0 or here != entries:
        raise ArchiveUnreadable("archive_unreadable", "multi_disk")
    if cd_size > CD_MAX_BYTES or entries > MEMBERS_MAX:
        raise ArchiveUnreadable("archive_unreadable", "too_many_members")
    # zipfile reads bytes before the directory's offset as a prefix and adds its length to
    # every entry's offset; an export has none.
    if cd_offset + cd_size != cd_end:
        raise ArchiveUnreadable("archive_unreadable", "directory_misplaced")
    # zipfile parses entries until the directory's size is spent, whatever the end record
    # counts, so the entries are counted too.
    if _entries_at(view, cd_offset, cd_size) > MEMBERS_MAX:
        raise ArchiveUnreadable("archive_unreadable", "too_many_members")
    return int(cd_offset)


def _end_at(tail: bytes) -> int:
    """Where zipfile finds the end record in the file's tail: the last bytes when they are
    one with no comment, else the last signature; -1 when there is none."""
    last = len(tail) - _EOCD.size
    if last >= 0 and tail.startswith(_EOCD_SIG, last) and tail.endswith(b"\x00\x00"):
        return last
    return tail.rfind(_EOCD_SIG)


def _read_at(view: _PartsView, at: int, n: int) -> bytes:
    view.seek(at)
    return view.read(n) or b""


def _entries_at(view: _PartsView, at: int, n: int) -> int:
    """The entry signatures in the `n` bytes at `at`, read `FEED_BYTES` at a time. Every
    entry starts with one, so this is never below the entries zipfile builds."""
    count, carry = 0, b""
    view.seek(at)
    while n > 0 and (chunk := view.read(min(FEED_BYTES, n))):
        n -= len(chunk)
        # A signature cut between two reads is counted in the second, from the carry.
        window = carry + chunk
        count += window.count(_ENTRY_SIG)
        carry = window[1 - len(_ENTRY_SIG) :]
    return count


class _PartsView(io.RawIOBase):
    """The ordered parts as one read-only, seekable file for zipfile. Used only on the
    archive thread: a part it does not hold is read on the event loop, and it holds at
    most `PARTS_CACHED` of them, the one loading included."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        org: str,
        namespace: str,
        parts: Sequence[ArchivePart],
    ) -> None:
        super().__init__()
        self._loop = loop
        self._org = org
        self._namespace = namespace
        self._parts = tuple(parts)
        # Each part's offset in the archive, and the archive's size last.
        self._starts = tuple(itertools.accumulate((p.size for p in self._parts), initial=0))
        self._pos = 0
        self._cache: OrderedDict[int, bytes] = OrderedDict()

    @property
    def size(self) -> int:
        return self._starts[-1]

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        bases = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self.size}
        if whence not in bases:
            raise ValueError("unsupported whence")
        if bases[whence] + offset < 0:
            raise OSError("negative seek position")
        self._pos = bases[whence] + offset
        return self._pos

    def tell(self) -> int:
        return self._pos

    def readinto(self, b: Any) -> int:
        """Fills `b` from the parts covering the position on, so a read stops short only
        at the end of the archive."""
        out = memoryview(b).cast("B")
        done = 0
        while done < len(out) and self._pos < self.size:
            i = bisect.bisect_right(self._starts, self._pos) - 1
            data = memoryview(self._part(i))
            at = self._pos - self._starts[i]
            n = min(len(out) - done, len(data) - at)
            out[done : done + n] = data[at : at + n]
            done += n
            self._pos += n
        return done

    def _part(self, i: int) -> bytes:
        data = self._cache.get(i)
        if data is not None:
            self._cache.move_to_end(i)
            return data
        if _running_loop() is self._loop:
            raise RuntimeError("the parts view waits on the event loop: read it on a worker thread")
        # Room is made before the read, so the part loading counts among those held. The
        # part a read crosses from is the most recent one, which stays.
        while len(self._cache) >= PARTS_CACHED:
            self._cache.popitem(last=False)
        part = self._parts[i]
        pending = blobs.read(self._org, self._namespace, part.sha256, stored=part.stored)
        try:
            data = asyncio.run_coroutine_threadsafe(pending, self._loop).result()
        except Exception as e:
            # Not an OSError, which zipfile would take for a bad file: _unzipping raises e.
            raise _StoreFault(e) from e
        # blobs.read answers None for bytes it cannot read whole, a size mismatch included.
        if data is None:
            raise ArchiveUnreadable("archive_parts_missing", "part_unreadable")
        self._cache[i] = data
        return data


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None
