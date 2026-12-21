"""A reader that lists, fetches and checks removals through a protocol server's tools,
and the mapping's live operations, run through the same tools.

The mapping names the tools, pins their definitions and says how a result is read. The
reader holds no credential and no organization: the caller it is given is its whole
reach. A tool definition that changed, a result cut short and a result the mapping
cannot read all refuse; none becomes a partial document.

A mapping with a field profile (`fields`) has each fetched record read through it before
any path of the fetch is, and a record it cannot be applied to refuses with
`profile_refused`. The document is then built from the profiled record alone: without a
text path its text is the record's rendering, and the listing gives it only its walk's
id, revision and modified time, never a title, link, author or creation time that did
not pass the profile.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import abc
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal
from urllib.parse import quote

from .._syntax import MAX_METADATA_BYTES, canonical, link_origin
from ..conformance.fake_upstream import Recorded
from ..field_profile import FieldCounts, NonFinite, TooLarge, Unappliable, render
from ..mapping import (
    PARAM,
    Fetch,
    Listing,
    LiveOp,
    Mapping,
    Matcher,
    TextFrame,
    ToolCall,
    definition_digest,
    fill,
)
from ..mapping_read import (
    at,
    date_at,
    effective_revision,
    every,
    next_cursor,
    optional,
    size,
    strings,
    unsupported,
    utc,
    written,
)
from ..sync_types import (
    Listed,
    Page,
    ReaderError,
    SyncAccess,
    SyncDocument,
    ToolCaller,
    ToolDefinition,
    ToolResult,
)

MAX_CHECKPOINT_BYTES = 4096
_TITLE_BYTES = 4096


def _access(value: Any, fetch: Fetch, checked_at: datetime) -> SyncAccess | None:
    """The access list at the fetch's access paths, read at `checked_at`; None when the
    mapping names no access path. A value missing at a named path refuses the
    document: it is never read without its list."""
    paths = fetch.access_paths()
    if all(path is None for path in paths):
        return None
    emails, groups, domains, anyone = paths
    everyone = False if anyone is None else at(value, anyone)
    if not isinstance(everyone, bool):
        raise ReaderError("protocol")
    return SyncAccess(
        emails=strings(value, emails),
        groups=strings(value, groups),
        domains=strings(value, domains),
        anyone=everyone,
        checked_at=checked_at.astimezone(UTC).isoformat(),
    )


def _lenient[**P](read: Callable[P, str], *args: P.args, **kwargs: P.kwargs) -> str:
    """What `read` reads, or '' where it refuses."""
    try:
        return read(*args, **kwargs)
    except ReaderError:
        return ""


def _identity(value: Any) -> str:
    if not isinstance(value, str) or not 0 < size(value) <= MAX_METADATA_BYTES:
        raise ReaderError("protocol")
    return value


def _tool(call: Fetch | Listing) -> str:
    """The tool a fetch or a listing calls."""
    assert call.tool is not None  # the constructor refuses an HTTP call (`unsupported`)
    return call.tool


async def _advertised(caller: ToolCaller) -> dict[str, ToolDefinition]:
    """The tools the caller advertises, by name; a name advertised twice refuses."""
    advertised: dict[str, ToolDefinition] = {}
    for tool in await caller.list_tools():
        if tool.name in advertised:
            raise ReaderError("mapping_changed")
        advertised[tool.name] = tool
    return advertised


def _pin(advertised: dict[str, ToolDefinition], tool: str, definition_sha256: str | None) -> None:
    """Refuse unless `tool` is advertised read-only with the definition the mapping pins."""
    pinned = advertised.get(tool)
    if (
        pinned is None
        or pinned.read_only is not True
        or definition_digest(pinned) != definition_sha256
    ):
        raise ReaderError("mapping_changed")


def _sized(result: ToolResult, most: int) -> ToolResult:
    """`result`, refused `too_large` when its texts and structured content pass `most`
    bytes."""
    try:
        total = sum(map(size, result.texts))
        if result.structured is not None:
            total += len(canonical(result.structured))
    except (TypeError, ValueError):
        raise ReaderError("protocol") from None
    if total > most:
        raise ReaderError("too_large")
    return result


def _refuse_error(denied: Matcher | None, result: ToolResult) -> None:
    """Raise for an answer that carries no value: the mapped denial, or any other
    error, which costs only the one call."""
    if _matches(denied, result):
        raise ReaderError("denied")
    if result.is_error:
        raise ReaderError("protocol")


def _value(result: ToolResult, mode: str) -> Any:
    """The value a result holds, read as `mode` says: its structured content, its one
    text block, or that block parsed as JSON."""
    if mode == "structured":
        if result.structured is None:
            raise ReaderError("protocol")
        return result.structured
    if len(result.texts) != 1:
        raise ReaderError("protocol")
    if mode == "text":
        return result.texts[0]
    try:
        return json.loads(result.texts[0])
    except (ValueError, RecursionError):
        raise ReaderError("protocol") from None


def _stamp(when: datetime) -> str:
    """A UTC time as a checkpoint and a `since` argument spell it: to the second."""
    return when.isoformat(timespec="seconds").replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(UTC)


def _matches(matcher: Matcher | None, result: ToolResult) -> bool:
    return (
        matcher is not None
        and result.is_error == matcher.is_error
        and len(result.texts) == 1
        and result.texts[0].startswith(matcher.text_prefix)
    )


def _framed(raw: str, frame: TextFrame | None) -> str:
    if frame is None:
        return raw
    start, end = raw.find(frame.start), raw.rfind(frame.end)
    if start < 0 or end < start + len(frame.start):
        raise ReaderError("protocol")
    return raw[start + len(frame.start) : end]


def _decode(checkpoint: str | None) -> tuple[str | None, str | None, str | None, str | None]:
    """A checkpoint's `since`, `cursor`, `newest` and `started`."""
    if not checkpoint:
        return None, None, None, None
    try:
        if len(checkpoint.encode()) > MAX_CHECKPOINT_BYTES:
            raise ValueError
        data = json.loads(checkpoint)
        if not isinstance(data, dict) or set(data) != {"since", "cursor", "newest", "started"}:
            raise ValueError
        since, cursor = data["since"], data["cursor"]
        newest, started = data["newest"], data["started"]
        if any(
            part is not None and (not isinstance(part, str) or not part) for part in data.values()
        ):
            raise ValueError
        # A pending cursor, and only one, comes with the time its listing began.
        if (cursor is None) != (started is None):
            raise ValueError
    except (ValueError, RecursionError):
        raise ReaderError("protocol") from None
    for time in (since, newest, started):
        if time is not None:
            utc(time)
    return since, cursor, newest, started


def _encode(since: str | None, cursor: str | None, newest: str | None, started: str | None) -> str:
    """The checkpoint after a page: times and the upstream's cursor, never document text.
    While a cursor is pending, `since` is the filter that cursor was issued under,
    `newest` the newest modified time seen so far and `started` when the listing began."""
    checkpoint = json.dumps(
        {"since": since, "cursor": cursor, "newest": newest, "started": started},
        separators=(",", ":"),
    )
    # A cursor that does not fit is refused: a shortened one would resume elsewhere.
    if size(checkpoint) > MAX_CHECKPOINT_BYTES:
        raise ReaderError("protocol")
    return checkpoint


class MappedReader:
    """One source read through one mapping. `items` are the registration's selected
    ids, listed when the mapping has no listing; `scope` is the container a listing
    names; `now` is the wall clock. A reader lives for one turn: what it listed and
    read is its evidence. A mapping that holds a feature this reader does not run
    (`mapping_read.unsupported`) is refused: a half-run feature would read a partial
    document."""

    budgeted: ClassVar[bool] = True

    def __init__(
        self,
        mapping: Mapping,
        caller: ToolCaller,
        *,
        items: list[str],
        scope: str,
        now: Callable[[], datetime] = _now,
    ) -> None:
        if missing := unsupported(mapping):
            raise ValueError(f"the mapped reader does not run {', '.join(missing)}")
        self._mapping = mapping
        # A version 2 mapping reads its dates in their declared format, and when its
        # listing maps a link a moved link is a new revision of the document.
        self._v2 = mapping.version == 2
        listing = mapping.listing
        self._moves = self._v2 and listing is not None and listing.link_path is not None
        self._caller = caller
        self._items = list(items)
        self._scope = scope
        self._now = now
        self._verified = False
        # What this reader's listing said of each id; a fetch falls back on it.
        self._listed: dict[str, Listed] = {}
        # The last document this reader read. A not-found answer is a removal only
        # while the scope still answers: the listing names an item again, or this
        # document reads again. Otherwise it may be a lost connection.
        self._read: str | None = None
        self._profile = mapping.fields.profile if mapping.fields is not None else None
        # The profile each document is read through, '' for none, and what it did over
        # the turn's fetches (`sync_types.Profiled`).
        self.fields_digest = self._profile.digest if self._profile is not None else ""
        self.field_counts = FieldCounts()

    async def _verify(self) -> None:
        """Refuse before any call unless every mapped tool is advertised as pinned."""
        if self._verified:
            return
        advertised = await _advertised(self._caller)
        for mapped in (self._mapping.fetch, self._mapping.listing):
            if mapped is not None:
                _pin(advertised, _tool(mapped), mapped.definition_sha256)
        self._verified = True

    async def _call(self, name: str, arguments: dict[str, Any], deadline: float) -> ToolResult:
        try:
            async with asyncio.timeout_at(deadline):
                await self._verify()
                result = await self._caller.call_tool(name, arguments, deadline=deadline)
        except TimeoutError:
            raise ReaderError("timeout") from None
        return _sized(result, self._mapping.limits.max_result_bytes)

    def _link(self, link: str) -> str:
        """The link when it is https on an approved origin, else no link."""
        return link if link and link_origin(link) in self._mapping.link_origins else ""

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        listing, limits = self._mapping.listing, self._mapping.limits
        if listing is None:
            # A selected source: the registration's items, which prove no absence.
            yield Page([Listed(item, "", "", "", "") for item in self._items], [], "", False)
            return
        since, cursor, newest, started = _decode(checkpoint)
        if full or not listing.changed_since:
            if since is not None:
                # A pending cursor was issued under that filter: the full listing restarts.
                cursor = None
            since = None
        if cursor is None:
            newest = None
        # A call that goes on from a cursor names only the rest of its listing.
        resumed = cursor is not None
        # A listing that resumes keeps the time it began at.
        if cursor is not None and started is not None:
            began = utc(started)
        else:
            began = self._now().astimezone(UTC)
        # The filter is sent as the listing writes its dates; the checkpoint keeps it in
        # ISO 8601.
        sent_since = None if since is None else written(since, listing.date_format)
        for _ in range(limits.max_pages_per_turn):
            values = {"scope": self._scope, "since": sent_since, "cursor": cursor}
            arguments = fill(listing.arguments, values)
            result = await self._call(_tool(listing), arguments, deadline)
            _refuse_error(self._mapping.denied, result)
            value = _value(result, listing.result)
            listed = at(value, listing.items_path)
            if not isinstance(listed, list):
                raise ReaderError("protocol")
            items = [self._item(item, listing) for item in listed]
            for item in items:
                if item.modified_at:
                    when = utc(item.modified_at)
                    if newest is None or when > utc(newest):
                        newest = item.modified_at
            following = next_cursor(value, listing.next_cursor_path) or None
            if following is not None and following == cursor:
                raise ReaderError("protocol")
            self._listed.update((item.id, item) for item in items)
            cursor = following
            if cursor is not None:
                checkpoint = _encode(since, cursor, newest, _stamp(began))
                yield Page(items, [], checkpoint, False, more=True)
                continue
            # A listing filtered by time names only what changed, and one that resumed
            # only its last pages: neither is complete.
            complete = listing.complete and since is None and not resumed
            if listing.changed_since and newest is not None:
                try:
                    margin = timedelta(seconds=listing.lag_s)
                    since = _stamp(min(utc(newest), began) - margin)
                except OverflowError:
                    # A newest time with no margin before it is no modified time.
                    raise ReaderError("protocol") from None
            yield Page(items, [], _encode(since, None, None, None), complete)
            return

    def _item(self, item: Any, listing: Listing) -> Listed:
        """One listed item. Under version 2 its times are read in the listing's
        `date_format`, and its revision carries its link when the listing maps one. A
        creation time or an author that does not read is empty: neither drives the
        walk, so one item's value never fails the listing."""
        if self._v2:
            modified = date_at(item, listing.modified_path, listing.date_format)
        else:
            modified = optional(item, listing.modified_path)
        revision = optional(item, listing.revision_path)
        link = self._link(optional(item, listing.link_path))
        return Listed(
            id=_identity(at(item, listing.id_path)),
            revision=effective_revision(revision, link) if self._moves else revision,
            modified_at=modified,
            title=optional(item, listing.title_path),
            link=link,
            created_at=_lenient(date_at, item, listing.created_path, listing.date_format),
            author=_lenient(optional, item, listing.author_path),
        )

    def _revision(self, revision: str, listed: Listed | None, text: str) -> str:
        """The fetched document's revision: its own, the listed one, or its text's
        SHA-256, in that order. When the listing's link moves revisions, the listed
        link is folded in, so the listing and the fetch name one revision a state."""
        link = listed.link if self._moves and listed is not None else ""
        if revision:
            return effective_revision(revision, link)
        if listed is not None and listed.revision:
            return listed.revision
        return effective_revision(hashlib.sha256(text.encode()).hexdigest(), link)

    def _document(self, document_id: str, result: ToolResult, counts: FieldCounts) -> SyncDocument:
        """The document a fetch's `result` holds; what a field profile did adds to
        `counts`."""
        fetch, listed = self._mapping.fetch, self._listed.get(document_id)
        _refuse_error(self._mapping.denied, result)
        if _matches(self._mapping.removed.not_found, result):
            # No document; `removed` is the call that reports the id gone.
            raise ReaderError("protocol")
        marker = fetch.truncated_marker
        if marker is not None:
            read = result.texts
            if fetch.result == "structured":
                read = [canonical(result.structured).decode()]
            if any(marker in text for text in read):
                raise ReaderError("too_large")
        value = _value(result, fetch.result)
        title = link = revision = modified = created = author = ""
        tags: tuple[str, ...] = ()
        access: SyncAccess | None = None
        mime_type = fetch.media_type
        profile = self._profile
        if profile is not None:
            try:
                value = profile.apply(value, counts)
            except Unappliable:
                raise ReaderError("profile_refused") from None
        # The listing's entry fills what the fetch left empty. Under a field profile only
        # its revision and modified time do, which the walk compares and no field of the
        # record holds: its title, link, creation time and author did not pass.
        fills = profile is None
        if fetch.result == "text":
            text = _framed(value, fetch.text_frame)
            if fetch.title_regex is not None:
                head = value.encode()[:_TITLE_BYTES].decode(errors="ignore")
                match = re.search(fetch.title_regex, head)
                title = match.group(1) if match else ""
        else:
            assert fetch.id_path is not None  # checked by load
            if _identity(at(value, fetch.id_path)) != document_id:
                raise ReaderError("protocol")
            if fetch.text_path is None:  # a profiled record; load refuses it otherwise
                try:
                    text = render(value, self._mapping.limits.max_text_bytes)
                except TooLarge:
                    raise ReaderError("too_large") from None
                except NonFinite:
                    raise ReaderError("protocol") from None
                mime_type = "text/plain"
            else:
                text = at(value, fetch.text_path)
            if not isinstance(text, str):
                raise ReaderError("protocol")
            title = optional(value, fetch.title_path)
            link = self._link(optional(value, fetch.link_path))
            revision = optional(value, fetch.revision_path)
            tags = every(value, fetch.tags_path)
            access = _access(value, fetch, self._now())
            modified = date_at(value, fetch.modified_path, fetch.date_format)
            created = date_at(value, fetch.created_path, fetch.date_format)
            author = optional(value, fetch.author_path)
        if size(text) > self._mapping.limits.max_text_bytes:
            raise ReaderError("too_large")
        if not link and listed and fills:
            link = listed.link
        if not link and fetch.link_template is not None:
            link = self._link(fetch.link_template.replace("{id}", quote(document_id, safe="")))
        return SyncDocument(
            id=document_id,
            title=title or (listed.title if listed and fills else "") or document_id,
            text=text,
            link=link,
            revision=self._revision(revision, listed, text),
            modified_at=modified or (listed.modified_at if listed else ""),
            tags=tags,
            mime_type=mime_type,
            access=access,
            created_at=created or (listed.created_at if listed and fills else ""),
            author=author or (listed.author if listed and fills else ""),
            fields_digest=self.fields_digest,
        )

    async def _fetch(self, document_id: str, deadline: float) -> ToolResult:
        fetch = self._mapping.fetch
        values = {"document_id": _identity(document_id), "scope": self._scope}
        return await self._call(_tool(fetch), fill(fetch.arguments, values), deadline)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        result = await self._fetch(document_id, deadline)
        document = self._document(document_id, result, self.field_counts)
        self._read = document_id
        return document

    async def _still_reads(self, document_id: str, deadline: float) -> bool:
        """Whether the scope answers now as it answered this reader before: its listing
        names an item again, or the document this reader read last reads again. That
        document is no evidence when it is the one asked about, and no earlier one is
        tried. An empty page is no evidence: a lost connection may list nothing."""
        listing = self._mapping.listing
        if listing is not None and self._listed:
            try:
                arguments = fill(listing.arguments, {"scope": self._scope})
                result = await self._call(_tool(listing), arguments, deadline)
                _refuse_error(self._mapping.denied, result)
                listed = at(_value(result, listing.result), listing.items_path)
                if isinstance(listed, list) and listed:
                    _identity(at(listed[0], listing.id_path))
                    return True
            except ReaderError:
                pass
        if self._read is None or self._read == document_id:
            return False
        # A check reads no document for the turn: what its profile did is not counted.
        self._document(self._read, await self._fetch(self._read, deadline), FieldCounts())
        return True

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """Whether the upstream still has the document. `gone` needs the mapped
        not-found answer and a scope that answered this reader before it and answers
        again after it; a denial, a timeout and every other failure are `unknown`,
        and no failure is raised."""
        if self._mapping.removed.mode != "fetch_not_found":
            return "unknown"
        try:
            result = await self._fetch(document_id, deadline)
            if _matches(self._mapping.removed.not_found, result):
                return "gone" if await self._still_reads(document_id, deadline) else "unknown"
            self._document(document_id, result, FieldCounts())
        except ReaderError:
            return "unknown"
        self._read = document_id
        return "present"


class MappedOperation:
    """A live operation of a mapping, as the conformance harness runs it
    (`conformance.harness.LiveOperation`). `caller_of` answers the caller of a recorded
    epoch, or of the upstream itself for None. A live HTTP call is refused, as the
    reader refuses every feature `unsupported` names."""

    def __init__(
        self,
        op: LiveOp,
        mapping: Mapping,
        caller_of: Callable[[Recorded | None], ToolCaller],
    ) -> None:
        if not isinstance(op.call, ToolCall):
            raise ValueError("the mapped reader does not run http")
        self._op, self._call, self._mapping, self._caller_of = op, op.call, mapping, caller_of

    @property
    def name(self) -> str:
        return self._op.name

    @property
    def deadline_s(self) -> float:
        return self._op.deadline_s

    @property
    def golden(self) -> abc.Mapping[str, Any]:
        return self._op.golden

    @property
    def result_schema(self) -> abc.Mapping[str, Any] | None:
        return self._op.result_schema

    def binding_read_only(self) -> bool:
        """True: the binding is one tool, which `run` calls only while the upstream
        advertises it read-only under the definition the mapping pins."""
        return True

    async def run(
        self, params: abc.Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any:
        """The operation's answer to `params`: its tool's result, read as `result` says
        and at `result_path` when the operation names one, under the mapping's result
        bound and its denial. A tool that is not advertised as pinned refuses with
        `mapping_changed` before any call; the deadline raises TimeoutError."""
        op, call = self._op, self._call
        caller = self._caller_of(upstream)
        async with asyncio.timeout_at(deadline):
            _pin(await _advertised(caller), call.tool, call.definition_sha256)
            arguments = fill(call.arguments, params, PARAM)
            result = await caller.call_tool(call.tool, arguments, deadline=deadline)
        _sized(result, self._mapping.limits.max_result_bytes)
        _refuse_error(self._mapping.denied, result)
        value = _value(result, op.result)
        return value if op.result_path is None else at(value, op.result_path)
