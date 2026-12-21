"""A consolidation bundle: one deployment's rows for a set of orgs, read back on another.

A bundle is a directory: one gzip JSONL file per section (`memories`, `grants`, ...), the
document originals as raw files named by their SHA-256 under `originals/`, and
`manifest.json`, written last. Each section file is written under a `.part` name and
renamed when it is closed, and the manifest records every section's row count, byte size
and SHA-256, so a reader refuses a bundle whose export was cut off or whose files changed.
The bundle holds password hashes: its directories are 0700 and its files 0600.
A checksum proves the files are the ones the export wrote, not that their content may be
trusted: the importer authorizes and admits every row as it would any other write.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import re
import shutil
import tarfile
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

from server.cli._paths import write_private
from server.core.hashing import valid_unicode
from server.core.shielded import in_thread
from server.identity.domain.instance_map import org_refusal, quoted

FORMAT = "loom-instance-bundle"
VERSION = 3
MANIFEST = "manifest.json"
ORIGINALS = "originals"
_CHUNK = 1 << 20


class TransferRefused(ValueError):
    """An export or import refused before it is done; the message says what settles it.
    The CLI exits with it, the transfer worker records it on the transfer."""


class BundleError(TransferRefused):
    """The bundle cannot be read as a complete export: missing, altered or of another
    format. The message names the file."""


def _default(v: Any) -> Any:
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, UUID | Decimal):
        return str(v)
    raise TypeError(f"cannot write {type(v).__name__} to a bundle")


def _private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def encode(record: Mapping[str, Any]) -> bytes:
    """One JSONL line: compact, UTF-8 kept as is."""
    return (
        json.dumps(record, default=_default, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode()


def _sha256_file(path: Path) -> tuple[str, int]:
    h, size = hashlib.sha256(), 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


@dataclass
class _Section:
    file: str
    rows: int = 0


@dataclass
class BundleWriter:
    """Writes one bundle into `out`, an absent or empty directory. As an async context
    manager it removes what it wrote when the export fails: a part bundle holds password
    hashes and `high` memories, and no manifest a reader would accept."""

    out: Path
    _sections: dict[str, _Section] = field(default_factory=dict)
    _originals: int = 0

    def __post_init__(self) -> None:
        if self.out.exists() and (not self.out.is_dir() or any(self.out.iterdir())):
            raise BundleError(
                f"{self.out} is not an empty directory: write each bundle into a new one"
            )
        self.out.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.out.chmod(0o700)
        (self.out / ORIGINALS).mkdir(mode=0o700)

    async def __aenter__(self) -> BundleWriter:
        return self

    async def __aexit__(self, failed: type[BaseException] | None, *_: Any) -> None:
        if failed is not None:  # a file per document original: off the event loop
            await in_thread(self._discard)

    def _discard(self) -> None:
        for p in self.out.iterdir():  # `out` was empty: everything in it is the writer's
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()

    @contextmanager
    def section(self, name: str) -> Iterator[_SectionSink]:
        """A sink for `name`'s records; the file is renamed into place when the block
        ends without an error, so a section cut off never reads as written."""
        if name in self._sections:
            raise BundleError(f"section {name!r} written twice")
        final = self.out / f"{name}.jsonl.gz"
        part = final.with_name(final.name + ".part")
        with open(part, "wb", opener=_private) as raw, gzip.open(raw, "wb", compresslevel=6) as fh:
            sink = _SectionSink(name, fh)
            yield sink
        part.rename(final)
        self._sections[name] = _Section(final.name, sink.rows)

    def original(self, data: bytes) -> str:
        """Store a document original under its SHA-256 (once), and return the digest."""
        digest = hashlib.sha256(data).hexdigest()
        path = self.out / ORIGINALS / digest
        if not path.exists():
            part = path.with_name(digest + ".part")
            with open(part, "wb", opener=_private) as fh:
                fh.write(data)
            part.rename(path)
            self._originals += 1
        return digest

    def finish(self, meta: Mapping[str, Any]) -> dict[str, Any]:
        """Write the manifest, which marks the bundle complete, and return it."""
        if missing := sorted(SECTIONS - set(self._sections)):
            raise BundleError(f"the bundle lacks sections an export writes: {', '.join(missing)}")
        sections = {}
        for name, s in sorted(self._sections.items()):
            sha, size = _sha256_file(self.out / s.file)
            sections[name] = {"file": s.file, "rows": s.rows, "bytes": size, "sha256": sha}
        manifest = {
            "format": FORMAT,
            "version": VERSION,
            **meta,
            "sections": sections,
            "originals": self._originals,
        }
        write_private(self.out / MANIFEST, json.dumps(manifest, indent=2, default=_default) + "\n")
        return manifest


class _SectionSink:
    def __init__(self, name: str, fh: gzip.GzipFile) -> None:
        self._name = name
        self._fh = fh
        self.rows = 0

    def write(self, record: Mapping[str, Any]) -> None:
        line = encode(record)
        if len(line) > _RECORD_MAX:  # no import reads it
            named = (record.get(k) for k in ("org", "namespace", "memory_key", "source_uri"))
            which = "/".join(str(v) for v in named if v) or f"record {self.rows + 1}"
            raise TransferRefused(
                f"section {self._name!r}: {which} holds {len(line)} bytes, past the "
                f"{_RECORD_MAX} an import reads; shorten or delete it on the source and "
                "export again"
            )
        self._fh.write(line)
        self.rows += 1


# Every section an export writes, each even with no rows. A bundle that lacks one is
# no export's, and reading the gap as empty would drop what it stands for: an empty
# `revoked` lands every account the source revoked.
SECTIONS = frozenset(
    {
        "namespaces",
        "grants",
        "namespace_types",
        "namespace_policies",
        "namespace_guides",
        "entity_decisions",
        "sso_links",
        "service_accounts",
        "bots",
        "connected_accounts",
        "blacklist",
        "memories",
        "documents",
        "memory_refusals",
        "revoked",
    }
)


def pack(src: Path, out: BinaryIO) -> None:
    """Write the bundle at `src` to `out` as one tar stream, uncompressed (its sections are
    gzip already), so a bundle travels as one file; `unpack` reads it back."""
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(p for p in src.rglob("*") if p.is_file()):
            tar.add(path, arcname=path.relative_to(src).as_posix())


_ORIGINAL = re.compile(ORIGINALS + r"/[0-9a-f]{64}")


_SLICE_S = 0.05  # not a setting: the longest a scan keeps the event loop
# Past any record an export writes under the default limits: a document's text is at most
# `knowledge_ingest_max_chunks` windows of the `knowledge_window_tokens_*` settings, a few
# characters a token, or one request of `max_request_bytes`. An export refuses a record
# past it.
_RECORD_MAX = 256 << 20  # not a setting: what one record may hold in memory


def unpack(stream: BinaryIO, dest: Path) -> None:
    """Unpack a bundle's tar (`pack`'s, or `tar -C <bundle> -cf <file> .`) into `dest`, an
    absent or empty directory, writing only a bundle's own files, each once and 0600: a
    member of another name or kind refuses the tar. `Bundle.open` then checks them."""
    files = {MANIFEST} | {f"{s}.jsonl.gz" for s in SECTIONS}
    BundleWriter(dest)  # `dest` absent or empty, 0700, with its originals directory
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for m in tar:
                name = m.name.removeprefix("./")
                if m.isdir() and name in ("", ".", ORIGINALS):
                    continue
                # macOS tar stores a file's extended attributes as an AppleDouble member
                # `._<name>` beside it; no file of a bundle is named so, and none is written.
                if m.isfile() and name.rpartition("/")[2].startswith("._"):
                    continue
                if not m.isfile() or not (name in files or _ORIGINAL.fullmatch(name)):
                    raise BundleError(f"{m.name!r} is not a file of a bundle")
                if m.issparse():  # its holes would be written out at the size it declares
                    raise BundleError(f"{m.name!r} is a sparse file: no export writes one")
                src = tar.extractfile(m)
                assert src is not None  # a regular file's member has a body
                with src, open(dest / name, "xb", opener=_private) as fh:
                    shutil.copyfileobj(src, fh, _CHUNK)
    except FileExistsError as e:
        name = os.path.relpath(e.filename, dest)
        raise BundleError(f"{name} appears twice in the tar") from None
    except tarfile.TarError as e:
        raise BundleError(f"the bundle is not a readable tar: {e}") from None


def _text(value: Any) -> bool:
    """Whether every string a JSON value holds is UTF-8 text: a `\\u` escape may give a
    lone surrogate, which no row, plan line or response holds."""
    return valid_unicode(json.dumps(value, ensure_ascii=False))


def _names(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(n, str) and n for n in v)


def _by_org(v: Any) -> bool:
    return isinstance(v, dict) and all(isinstance(k, str) and _names(n) for k, n in v.items())


def _left(v: Any) -> bool:
    """What an export left behind, as the plan counts it: lists of repositories and of
    sources to register again, and rows counted by kind."""
    return (
        isinstance(v, dict)
        and all(isinstance(v.get(k), list) for k in ("code_repos", "knowledge_sources", "rows"))
        and all(
            isinstance(r, dict) and isinstance(r.get("kind"), str) and isinstance(r.get("n"), int)
            for r in v["rows"]
        )
    )


def _shaped(m: dict[str, Any]) -> bool:
    """Whether a manifest holds, in the types an export writes, every field a reader of the
    bundle reads: one a reader would fail on part way is refused when it opens instead. Its
    namespaces are of its orgs, as every export writes them."""
    return (
        _names(m.get("orgs"))
        and _by_org(m.get("namespaces"))
        and set(m["namespaces"]) == set(m["orgs"])
        and _by_org(m.get("content"))
        and isinstance(m.get("source"), dict)
        and isinstance(m["source"].get("deployment_id"), str)
        and isinstance(m.get("exported_at"), str)
        and _left(m.get("left_behind"))
        and isinstance(m.get("originals"), int)
        and isinstance(m.get("sections"), dict)
        and all(
            isinstance(x, dict)
            and isinstance(x.get("file"), str)
            and isinstance(x.get("sha256"), str)
            and all(isinstance(x.get(k), int) for k in ("rows", "bytes"))
            for x in m["sections"].values()
        )
    )


@dataclass(frozen=True)
class Bundle:
    """A complete bundle, its files checked against the manifest when each run opens it:
    the checks find an unfinished or damaged copy. The bundle is its operator's own
    directory (0700), so a file changed while a run reads it is their change."""

    path: Path
    manifest: dict[str, Any]
    digest: str  # the manifest's SHA-256, of the bytes read: names it in a plan and a receipt

    @classmethod
    def open(cls, path: Path) -> Bundle:
        try:
            raw = (path / MANIFEST).read_bytes()
            manifest = json.loads(raw.decode())  # UTF-8: `json.loads` of bytes takes UTF-16 too
        except FileNotFoundError:
            raise BundleError(
                f"the bundle has no {MANIFEST}: the export did not finish, or this is not a bundle"
            ) from None
        except (ValueError, RecursionError) as e:  # not UTF-8, or past the parser's limits
            raise BundleError(f"the bundle's {MANIFEST} is not JSON: {e}") from None
        if not _text(manifest):  # first: a refusal below quotes its version
            raise BundleError(f"the bundle's {MANIFEST} holds a lone surrogate")
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise BundleError(f"the bundle is not a {FORMAT}")
        if manifest.get("version") != VERSION:
            raise BundleError(
                f"the bundle is version {manifest.get('version')}; this build reads {VERSION}"
            )
        # Its version's shape: a reader would otherwise fail on a field part way.
        if not _shaped(manifest):
            raise BundleError(
                f"the bundle's {MANIFEST} is not shaped as an export writes it: export it again"
            )
        for org in manifest["orgs"]:  # which an erasure read takes as a parameter
            if reason := org_refusal(org):
                raise BundleError(f"the bundle's {MANIFEST} names {quoted(org)}: {reason}")
        if missing := sorted(SECTIONS - set(manifest["sections"])):
            raise BundleError(f"the bundle lacks sections an export writes: {', '.join(missing)}")
        if other := sorted(set(manifest["sections"]) - SECTIONS):
            raise BundleError(f"the bundle holds sections no export writes: {', '.join(other)}")
        for name, s in manifest["sections"].items():
            file = f"{name}.jsonl.gz"
            if s["file"] != file:
                raise BundleError(f"section {name!r} names a file an export does not write")
            try:
                sha, size = _sha256_file(path / file)
            except FileNotFoundError:
                raise BundleError(f"the bundle's {file} is missing") from None
            if (sha, size) != (s["sha256"], s["bytes"]):
                raise BundleError(f"the bundle's {file} differs from the manifest")
        return cls(path, manifest, hashlib.sha256(raw).hexdigest())

    def rows(self, name: str) -> int:
        return int(self.manifest["sections"][name]["rows"])

    def records(self, name: str) -> Iterator[dict[str, Any]]:
        """The section's records in written order; one past `_RECORD_MAX`, which reading
        would hold whole in memory, one that is not UTF-8 or not a JSON object, or one
        holding a lone surrogate refuses the bundle."""
        with gzip.open(self.path / self.manifest["sections"][name]["file"], "rb") as fh:
            while line := fh.readline(_RECORD_MAX + 1):
                if len(line) > _RECORD_MAX:
                    raise BundleError(f"section {name!r} holds a record past {_RECORD_MAX} bytes")
                try:
                    record = json.loads(line.decode())
                except UnicodeDecodeError:  # `json.loads` of bytes would pass a lone surrogate
                    raise BundleError(
                        f"section {name!r} holds a record that is not UTF-8"
                    ) from None
                except (ValueError, RecursionError):
                    record = None
                if not isinstance(record, dict):
                    raise BundleError(f"section {name!r} holds a record that is not a JSON object")
                # Decoded as UTF-8, only a `\u` escape gives a lone surrogate: an export writes
                # none, so only a line holding one is read again.
                if (b"\\ud" in line or b"\\uD" in line) and not _text(record):
                    raise BundleError(f"section {name!r} holds a record with a lone surrogate")
                yield record

    async def arecords(self, name: str) -> AsyncIterator[dict[str, Any]]:
        """`records` for a coroutine: the event loop runs at least every `_SLICE_S` of the
        scan and of its caller's work on each record, so a section of millions of rows
        holds up no lease renewal and no other task."""
        until = time.monotonic() + _SLICE_S
        for record in self.records(name):
            yield record
            if time.monotonic() >= until:
                await asyncio.sleep(0)
                until = time.monotonic() + _SLICE_S

    def original(self, digest: str) -> bytes:
        """A document original's bytes, refused when they do not hash to `digest`."""
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise BundleError(f"{digest!r} is not a SHA-256")
        try:
            data = (self.path / ORIGINALS / digest).read_bytes()
        except FileNotFoundError:
            raise BundleError(f"original {digest} is missing from the bundle") from None
        if hashlib.sha256(data).hexdigest() != digest:
            raise BundleError(f"original {digest} differs from its name")
        return data
