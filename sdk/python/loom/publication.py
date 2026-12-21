"""`Publication` — a set of writes a reader sees whole or not at all.

The parts go first, each through an idempotent op under a key built from the
publication id, the namespace and the part's name, so a part sent again after a
lost answer, a crash or a re-run is stored once and answers what it answered the
first time. Once every part has landed, one marker document tagged
`publication:<id>` lists each part's name, op and digest and, for a document,
its address, id and revision. A reader that finds parts without the marker, or
a document part at another revision than the marker names, treats the set as
absent::

    async with agent.publication("handbook-v3") as pub:
        await pub.add("handbook/intro", intro_text)
        await pub.add("handbook/setup", setup_text)
    published = await agent.publication("handbook-v3").read()   # None until complete
    hits = await agent.published_only(page.hits)

Re-run a publication from the session that started it: its keys replay only a
body sent again unchanged, and the Agent's identity is part of each body. Inside
a run (`agent.run.scope(...)` or `auto_run`) the Agent writes the run's id into a
memory-plane write such as `memory.set`, which a re-run under another run would
send otherwise, so `write()` refuses that part unless its body names `run_id`. A
changed set takes a new id. The blocking twin is `SyncAgent.publication(...)`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypeVar

from loom._address import op_path
from loom._logging import logger
from loom.errors import LoomError
from loom.run import stamps_run

if TYPE_CHECKING:
    from loom.agent import Agent
    from loom.retry import RetryPolicy
    from loom.transport import CallResult

#: A publication id: a lower-case letter or digit, then up to 99 lower-case letters,
#: digits, `.`, `_` or `-`, so it is safe in a header and in a tag.
PUBLICATION_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
#: The longest part name, in characters.
PART_NAME_MAX = 512
#: The most parts one publication holds, so its manifest stays one small document.
PARTS_MAX = 256
#: The reads `read()` and `published_only()` keep in flight at once.
READ_CONCURRENCY = 8
#: The version of the manifest a marker's metadata holds under `publication`.
MANIFEST_VERSION = 1
#: Every part and the marker of publication `<id>` carry the tag `publication:<id>`.
TAG_PREFIX = "publication:"
#: The ops whose part is a document: its manifest entry names its address, id and revision.
DOCUMENT_OPS = ("knowledge.add", "knowledge.upsert")
# The answers of a document write that stored the part or found it already live.
_STORED = ("published", "unchanged")
# The identity fields a body's digest leaves out: the Agent fills them in.
_IDENTITY = frozenset({"org", "namespace", "agent", "user_id", "session_id", "run_id"})

_H = TypeVar("_H")
_T = TypeVar("_T")
_R = TypeVar("_R")


def idempotency_key(
    kind: Literal["part", "marker"], publication_id: str, namespace: str, part: str
) -> str:
    """The `Idempotency-Key` of one write of a publication: `pub:<id>:` and 32 hex
    characters of SHA-256 over the JSON array `["v1", kind, namespace, part]` (no spaces,
    UTF-8). The namespace is hashed in because the server scopes a key by caller and op
    only; the hash keeps a part name of any text header-safe. The marker's part is ''."""
    encoded = json.dumps(["v1", kind, namespace, part], separators=(",", ":"), ensure_ascii=False)
    return f"pub:{publication_id}:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:32]}"


def content_sha256(content: str) -> str:
    """A document part's digest: SHA-256 of its content as UTF-8."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def body_sha256(body: Mapping[str, Any]) -> str:
    """Any other part's digest: SHA-256 of the body's JSON with sorted keys and no spaces,
    as UTF-8, without the identity fields. A non-integer number may be spelled otherwise
    by another SDK's JSON, so compare digests made by one SDK."""
    kept = {k: v for k, v in body.items() if k not in _IDENTITY}
    encoded = json.dumps(kept, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def default_marker_uri(publication_id: str) -> str:
    """The address of a publication's marker unless its writer names another."""
    return f"publication/{publication_id}"


@dataclass(frozen=True)
class PartResult:
    """One part as it landed: the caller's part name, the op that wrote it and its
    digest; for a document, its address, id and revision. `replayed`: the server
    answered from its replay of an earlier send (always False when read back)."""

    part: str
    op: str
    sha256: str
    source_uri: str = ""
    doc_id: str = ""
    revision: int = 0
    replayed: bool = False


@dataclass(frozen=True)
class PublicationSet:
    """A complete publication: its marker's address and revision and its parts, sorted
    by part name. `replayed`: `complete()`'s marker write was answered from a replay."""

    publication_id: str
    namespace: str
    marker_uri: str
    revision: int
    parts: tuple[PartResult, ...]
    replayed: bool = False


class _Marker(NamedTuple):
    """A marker as a reader found it: its revision and the parts its manifest lists."""

    revision: int
    parts: tuple[PartResult, ...]


class PublicationError(LoomError):
    """The publication cannot be completed: a part was not stored live (its `outcome` is
    `draft`, `conflict` or `unknown`), or its last write raised (`failed`). `.part` names
    it, '' for the marker. Write a `failed` part again, then call `complete()` again. Any
    other outcome is an answer the server keeps under the part's key and replays for 24
    hours, so that set takes a new publication id."""

    code = "PUBLICATION_INCOMPLETE"
    _sdk_class = ("input", False)

    def __init__(self, part: str, outcome: str) -> None:
        what = "the marker" if not part else "a part"
        super().__init__(f"{what} of the publication was not stored ({outcome})")
        self.part = part
        self.outcome = outcome


class Publication:
    """One publication of an Agent: see the module doc."""

    def __init__(
        self,
        agent: Agent,
        publication_id: str,
        *,
        namespace: str | None = None,
        marker_uri: str | None = None,
        retry: RetryPolicy | dict[str, Any] | None = None,
    ) -> None:
        if not isinstance(publication_id, str) or not PUBLICATION_ID.fullmatch(publication_id):
            raise ValueError(
                "publication_id must be 1 to 100 lower-case letters, digits, '.', '_' or '-', "
                "starting with a letter or digit"
            )
        self.agent = agent
        self.publication_id = publication_id
        self.namespace: str = agent.namespace if namespace is None else namespace
        self.marker_uri: str = marker_uri or default_marker_uri(publication_id)
        self._retry = retry
        self._tag = TAG_PREFIX + publication_id
        # Every part name a write started, the part that writes each document address,
        # the parts that landed, and the outcome of each part whose last write failed.
        self._names: set[str] = set()
        self._addresses: dict[str, str] = {}
        self._parts: dict[str, PartResult] = {}
        self._failed: dict[str, str] = {}
        self._in_flight = 0
        # True while complete() sends the marker; the set once it landed.
        self._sealing = False
        self._set: PublicationSet | None = None

    async def add(
        self,
        source_uri: str,
        content: str,
        *,
        part: str | None = None,
        title: str = "",
        tags: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        **fields: Any,
    ) -> PartResult:
        """Write one document part with `knowledge.add`, tagged `publication:<id>`. The
        part is named `part`, by default its `source_uri`; `fields` are sent as more
        `knowledge.add` fields. Calling it again with the same arguments resends the
        part, which the server stores once."""
        body: dict[str, Any] = {
            "source_uri": source_uri,
            "content": content,
            "tags": tags,
            **fields,
        }
        if title:
            body["title"] = title
        if metadata is not None:
            body["metadata"] = dict(metadata)
        return await self.write("knowledge.add", body, part=source_uri if part is None else part)

    async def write(self, op: str, body: Mapping[str, Any], *, part: str) -> PartResult:
        """Write one part through `op`, an idempotent op that is not read-only and whose
        keyed answer the server replays, in the publication's namespace. A document op's
        body gets the tag `publication:<id>`.

        Raises `ValueError` before anything is sent for another op, a body the Agent
        would write an open run's id into (name its `run_id`), a part name that is empty
        or longer than 512 characters, a part past the 256th, a document part at the
        marker's address or at one another part writes, or a write after `complete()`;
        `PublicationError` when a document write answered `draft` or `conflict`;
        `IdempotentConflict` when the part was sent before with another body; any error
        of the call itself."""
        from loom.ops import spec  # generated; imported lazily to keep import time low

        s = spec(op)
        # A resend of a part must be answered with its first answer, which an op of kind
        # `idempotent, no replay` does not keep.
        if s is None or not s.idempotent or s.read_only or not s.replays:
            raise ValueError(
                f"{op}: a publication part goes through an idempotent write op the server replays"
            )
        if stamps_run(op_path(op), body, ambient=self.agent.ambient_run is not None):
            raise ValueError(
                f"{op}: the Agent writes the open run's id into this body, and a re-run gets "
                "another run, so its resend would conflict: name run_id in the body"
            )
        sent = dict(body)
        document = op in DOCUMENT_OPS
        if document:
            self._tag_document(sent)
        sha256 = content_sha256(sent["content"]) if document else body_sha256(sent)
        self._reserve(part, sent["source_uri"] if document else None)
        key = idempotency_key("part", self.publication_id, self.namespace, part)
        self._in_flight += 1
        try:
            res = await self.agent.call_with_meta(
                op, sent, namespace=self.namespace, idempotency_key=key, retry=self._retry
            )
            result = _landed(op, part, sha256, sent, res)
        except PublicationError as e:
            self._failed[part] = e.outcome
            raise
        except BaseException:
            self._failed[part] = "failed"
            raise
        finally:
            self._in_flight -= 1
        self._parts[part] = result
        self._failed.pop(part, None)
        logger.info(
            "publication %s: part %s %s",
            self.publication_id,
            op,
            "replayed" if result.replayed else "stored",
        )
        return result

    async def complete(self) -> PublicationSet:
        """Write the marker once every part has landed, and return the set; a second call
        returns it again. Raises `ValueError` before anything is sent when no part was
        written or a part write is in flight, and `PublicationError` naming the part, and
        its outcome, whose last write raised or was not stored, or the marker's outcome."""
        if self._set is not None:
            return self._set
        if not self._names:
            raise ValueError("a publication is completed after its parts are written")
        if self._in_flight:
            raise ValueError("a part write is in flight: await it before complete()")
        if self._failed:
            raise PublicationError(*next(iter(self._failed.items())))
        parts = tuple(sorted(self._parts.values(), key=lambda p: p.part))
        key = idempotency_key("marker", self.publication_id, self.namespace, "")
        self._sealing = True
        try:
            res = await self.agent.call_with_meta(
                "knowledge.add",
                self._marker_body(parts),
                namespace=self.namespace,
                idempotency_key=key,
                retry=self._retry,
            )
        finally:
            self._sealing = False
        revision = _stored_revision("", res)
        self._set = PublicationSet(
            self.publication_id, self.namespace, self.marker_uri, revision, parts, res.replayed
        )
        logger.info("publication %s: complete, %d parts", self.publication_id, len(parts))
        return self._set

    async def read(self) -> PublicationSet | None:
        """The set as readers see it: None unless the marker exists, its manifest is one
        for this publication and namespace, and every document part is live at the
        revision the manifest names. Each document part is read with a whole
        `knowledge.get`, so the check downloads every part's full text. An error of a
        read raises: a caller that cannot read the marker is never answered None."""
        marker = await _read_marker(
            self.agent, self.namespace, self.publication_id, self.marker_uri
        )
        if marker is None:
            return None
        documents = [p for p in marker.parts if p.op in DOCUMENT_OPS]
        live = await _bounded(lambda p: _live_revision(self.agent, self.namespace, p), documents)
        if any(r != p.revision for r, p in zip(live, documents, strict=True)):
            return None
        return PublicationSet(
            self.publication_id, self.namespace, self.marker_uri, marker.revision, marker.parts
        )

    async def __aenter__(self) -> Publication:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """A clean exit completes the publication; an exception leaves it without a
        marker, which readers treat as absent, and propagates."""
        if exc_type is None:
            await self.complete()

    def _reserve(self, part: str, uri: str | None) -> None:
        """Claim `part`, and for a document part its address `uri`: a second part, or the
        marker, at one address would leave a manifest no reader can match."""
        if self._set is not None or self._sealing:
            raise ValueError("the publication is complete: a changed set takes a new id")
        if not isinstance(part, str) or not 1 <= len(part) <= PART_NAME_MAX:
            raise ValueError(f"a part name is 1 to {PART_NAME_MAX} characters")
        if part not in self._names and len(self._names) >= PARTS_MAX:
            raise ValueError(f"a publication holds at most {PARTS_MAX} parts")
        if uri is not None:
            if uri == self.marker_uri:
                raise ValueError("a document part cannot be at the publication's marker address")
            if self._addresses.setdefault(uri, part) != part:
                raise ValueError("another part of the publication writes that address")
        self._names.add(part)

    def _tag_document(self, body: dict[str, Any]) -> None:
        """Check a document body and tag it with the publication, each tag once."""
        uri, content, tags = body.get("source_uri"), body.get("content"), body.get("tags", [])
        if not isinstance(uri, str) or not isinstance(content, str):
            raise ValueError("a document part needs a source_uri and a content, each a string")
        if isinstance(tags, str) or not isinstance(tags, Sequence):
            raise ValueError("a document part's tags are a list of strings")
        body["tags"] = list(dict.fromkeys([*tags, self._tag]))

    def _marker_body(self, parts: Sequence[PartResult]) -> dict[str, Any]:
        manifest = {
            "publication": MANIFEST_VERSION,
            "id": self.publication_id,
            "namespace": self.namespace,
            "parts": [_entry(p) for p in parts],
        }
        counted = f"{len(parts)} part" + ("" if len(parts) == 1 else "s")
        return {
            "source_uri": self.marker_uri,
            "title": f"Publication {self.publication_id}",
            "content": f"Publication {self.publication_id} is complete: {counted}.",
            "tags": [self._tag],
            "metadata": {"publication": manifest},
        }


async def published_only(
    agent: Agent, hits: Sequence[_H], *, namespace: str | None = None
) -> list[_H]:
    """`hits`, in their order and as the same objects, less each one tagged
    `publication:<id>` that its publication does not hold: one with no marker at
    `publication/<id>`, or a document hit the manifest does not list at the hit's
    revision (a hit with no revision is matched by address). A hit is a mapping or an
    object with `tags`, `source_uri`, `namespace` and `revision`; one without a namespace
    is read in `namespace`, by default the Agent's. One marker read per (namespace, id),
    `READ_CONCURRENCY` at once; a publication written with its own `marker_uri` is read
    with `Publication.read()` instead."""
    home = agent.namespace if namespace is None else namespace
    groups = [_groups(hit, home) for hit in hits]
    keys = sorted({g for gs in groups for g in gs})
    found = await _bounded(
        lambda k: _read_marker(agent, k[0], k[1], default_marker_uri(k[1])), keys
    )
    markers = dict(zip(keys, found, strict=True))
    return [
        hit
        for hit, gs in zip(hits, groups, strict=True)
        if all(_holds(markers[g], g[1], hit) for g in gs)
    ]


def _landed(
    op: str, part: str, sha256: str, body: Mapping[str, Any], res: CallResult
) -> PartResult:
    if op not in DOCUMENT_OPS:
        return PartResult(part, op, sha256, replayed=res.replayed)
    revision = _stored_revision(part, res)
    uri, doc_id = str(body["source_uri"]), str(res.data.get("doc_id") or "")
    return PartResult(part, op, sha256, uri, doc_id, revision, res.replayed)


def _entry(p: PartResult) -> dict[str, Any]:
    entry: dict[str, Any] = {"part": p.part, "op": p.op, "sha256": p.sha256}
    if p.op in DOCUMENT_OPS:
        entry |= {"source_uri": p.source_uri, "doc_id": p.doc_id, "revision": p.revision}
    return entry


def _stored_revision(part: str, res: CallResult) -> int:
    """The revision a document write stored or found live; `PublicationError` naming its
    outcome when it did neither (a draft, a conflict, or a server that does not say)."""
    outcome, revision = res.data.get("outcome"), res.data.get("revision")
    if outcome not in _STORED or type(revision) is not int or revision < 1:
        raise PublicationError(part, str(outcome or "unknown"))
    return revision


async def _bounded(read: Callable[[_T], Awaitable[_R]], items: Sequence[_T]) -> list[_R]:
    """`read` of each item, in order, by `READ_CONCURRENCY` workers that share the items.
    The first read that raises cancels the rest, and its error is raised as it is."""
    out: list[Any] = [None] * len(items)
    pending = iter(enumerate(items))

    async def worker() -> None:
        for i, item in pending:
            out[i] = await read(item)

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(READ_CONCURRENCY, len(items))):
                group.create_task(worker())
    except BaseExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return out


async def _read_marker(
    agent: Agent, namespace: str, publication_id: str, uri: str
) -> _Marker | None:
    """The marker at `uri` with the parts its manifest lists, or None when there is none
    or its manifest is not one of `publication_id` in `namespace`."""
    got = await agent.call("knowledge.get", {"source_uri": uri, "namespace": namespace})
    if not got.get("found"):
        return None
    parts = _manifest_parts(
        (got.get("metadata") or {}).get("publication"), publication_id, namespace
    )
    return None if parts is None else _Marker(int(got.get("revision") or 0), parts)


def _manifest_parts(
    manifest: Any, publication_id: str, namespace: str
) -> tuple[PartResult, ...] | None:
    if not isinstance(manifest, dict):
        return None
    version, entries = manifest.get("publication"), manifest.get("parts")
    if (
        type(version) is not int
        or version != MANIFEST_VERSION
        or manifest.get("id") != publication_id
        or manifest.get("namespace") != namespace
        or not isinstance(entries, list)
        or len(entries) > PARTS_MAX
    ):
        return None
    parts: list[PartResult] = []
    for entry in entries:
        p = _manifest_part(entry)
        if p is None:
            return None
        parts.append(p)
    return tuple(parts)


def _manifest_part(entry: Any) -> PartResult | None:
    if not isinstance(entry, dict):
        return None
    part, op, sha256 = entry.get("part"), entry.get("op"), entry.get("sha256")
    if not (isinstance(part, str) and isinstance(op, str) and isinstance(sha256, str)):
        return None
    if op not in DOCUMENT_OPS:
        return PartResult(part, op, sha256)
    uri, doc_id, revision = entry.get("source_uri"), entry.get("doc_id", ""), entry.get("revision")
    if not (isinstance(uri, str) and isinstance(doc_id, str)) or type(revision) is not int:
        return None
    return PartResult(part, op, sha256, uri, doc_id, revision) if revision >= 1 else None


async def _live_revision(agent: Agent, namespace: str, part: PartResult) -> int | None:
    """The revision live at a document part's address, None when none is. The read sends
    only fields every served build knows, so it answers during a rolling upgrade, and
    so it answers the part's whole text."""
    got = await agent.call("knowledge.get", {"source_uri": part.source_uri, "namespace": namespace})
    revision = got.get("revision")
    return revision if got.get("found") and type(revision) is int else None


def _field(hit: object, name: str) -> Any:
    return hit.get(name) if isinstance(hit, Mapping) else getattr(hit, name, None)


def _groups(hit: object, home: str) -> list[tuple[str, str]]:
    """The (namespace, publication id) of each well-formed `publication:<id>` tag of
    `hit`; none for a hit without one."""
    ids = (
        t[len(TAG_PREFIX) :]
        for t in _field(hit, "tags") or ()
        if isinstance(t, str) and t.startswith(TAG_PREFIX)
    )
    namespace = _field(hit, "namespace") or home
    return [(namespace, i) for i in dict.fromkeys(ids) if PUBLICATION_ID.fullmatch(i)]


def _holds(marker: _Marker | None, publication_id: str, hit: object) -> bool:
    """Whether the publication's marker holds `hit`: the marker itself, or a document part
    at the hit's address and, when the hit names one, at its revision."""
    if marker is None:
        return False
    uri, revision = _field(hit, "source_uri"), _field(hit, "revision")
    if uri == default_marker_uri(publication_id):
        return True
    return any(
        p.op in DOCUMENT_OPS and p.source_uri == uri and (not revision or revision == p.revision)
        for p in marker.parts
    )
