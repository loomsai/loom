"""One turn of one document source: claim it, compare the upstream's listing with what
the source holds, upload what changed, report what the upstream no longer serves, and
commit.

The engine is the only caller of a reader and of the Loom client. It sends one op at a
time, holds one document in memory, writes no file, keeps no sync state between turns
and logs no claim, title or text. The server's state row is the truth: a turn that
stops anywhere is resumed by the next claim from the last committed checkpoint.

A claim names the documents on the source's exclusion list. The turn drops them from
each page of the listing before anything else, so one costs no fetch and no upload and
is in no count and no observation. The list is that claim's: the next turn reads its own.
"""

from __future__ import annotations

import base64
import dataclasses
import gzip
import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from .loom_client import ClaimLost, LoomError, LoomOps, OpsUnavailable, RateLimited
from .sync_binding import SyncBackend, SyncBinding
from .sync_types import Listed, Page, ReaderError, SourceReader, SyncDocument

log = logging.getLogger(__name__)

# The turn stops reading this long before its claim ends, so its last commit lands.
COMMIT_RESERVE_S = 30
# How long a caller waits before the next claim when the server gave no hint.
POLL_INTERVAL_S = 300
# Observations one commit carries at most: the commit op's bound.
OBSERVATIONS_PER_COMMIT = 40
# Document ids one `stored` call names at most, and the longest id it takes, in
# characters: the stored op's bounds.
STORED_IDS_PER_CALL = 500
_ID_CHARS = 2048
# A text over this many bytes is sent as one gzip member.
GZIP_ABOVE_BYTES = 64 * 1024
# The put op's bounds on a title and a link, in characters, and on a modified time.
_TITLE_CHARS, _LINK_CHARS, _MODIFIED_CHARS = 4096, 2048, 40
# How often a line about a claim that got no turn is logged again.
_CLAIM_LOG_EVERY_S = 86_400

_COUNTS = (
    "listed",
    "uploaded",
    "unchanged",
    "too_large",
    "failed",
    "over_cap",
    "over_budget",
    # The copies a full listing that completed no longer names, all of them: the server
    # measures that total against the share of a source one turn may retire.
    "absent",
)
# What a put may answer besides `stored`; each is a count of the same name.
_PUT_COUNTED = frozenset({"unchanged", "too_large", "over_cap", "over_budget"})
# A reader's codes that concern one document: it is counted and the turn goes on.
_ONE_DOCUMENT = frozenset({"protocol", "too_large", "denied"})
# The codes a commit's `error` may name.
_TURN_ERRORS = frozenset(
    {
        "reconnect_required",
        "access_revoked",
        "mapping_changed",
        "tool_not_allowed",
        "server_off",
        "rate_limited",
        "upstream_unavailable",
        "timeout",
        "protocol",
        "internal",
    }
)
# A put the server refused for the one document it carries: the address is taken, the
# document is invalid, or a required regression suite holds its text until results for
# it are recorded. The document is counted failed, the turn goes on, and it is sent
# again when a listing names it: the next full listing at the latest.
_ONE_PUT = frozenset({"CHECKS_REQUIRED", "SOURCE_ADDRESS_TAKEN", "VALIDATION_FAILED"})
# A put longer than the server, or a limiter in front of it, takes in one request.
_PUT_TOO_LARGE = "PAYLOAD_TOO_LARGE"

# When the line about a server without the turn ops was last logged, on `now`'s clock.
_unavailable_logged_at: float | None = None
# When the line about a claim that failed was last logged, by the failure's code.
_claim_failed_logged_at: dict[str, float] = {}


@dataclass(frozen=True)
class SyncLimits:
    """`documents_per_turn`: uploads one turn sends at most. `max_put_bytes`: the
    longest put the backend's channel carries, as the JSON of its arguments; None for a
    channel with no cap."""

    documents_per_turn: int = 40
    max_put_bytes: int | None = None


@dataclass(frozen=True)
class TurnReport:
    """What one call did. `outcome` is `none` (no source was due), `unavailable` (the
    server does not serve the turn ops), `done` (the turn's last commit landed), `lost`
    (the claim was lost, and no further op was sent) or `stopped` (the server refused an
    op, and the turn is left to end by its age)."""

    outcome: str
    # Seconds until the next claim is worth sending; 0 after a turn, unless the server
    # paced it.
    retry_after_s: int = 0
    # With `none`: the caller's sources that wait for a person, as the claim named them.
    attention: list[dict[str, str]] = field(default_factory=list)
    # With `done`: the last commit's `listing` and `error`.
    listing: str = ""
    error: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    # Copies the turn's commits retired.
    retired: int = 0


class _Spent(Exception):
    """The turn reached its document or time bound."""


class _Copy(NamedTuple):
    """One copy the source holds: the revision it was uploaded at, and whether it can
    be searched."""

    revision: str
    searchable: bool


def _read(answer: dict[str, Any], key: str, kind: type) -> Any:
    """`answer[key]`, which the op's output declares as `kind`. The generic op tool
    leaves an empty string or list out of an answer, so a missing one reads as empty."""
    value = answer.get(key)
    if value is None and kind in (str, list):
        return kind()
    if type(value) is not kind:
        raise LoomError("UNREADABLE")
    return value


async def run_turn(
    loom: LoomOps,
    backend: SyncBackend,
    *,
    readers: list[str],
    digests: list[str],
    limits: SyncLimits,
    now: Callable[[], float],
) -> TurnReport:
    """Claim one source and run its turn. `readers` and `digests` are what this worker
    runs and holds; `now` reads the clock a reader's deadline is measured on."""
    global _unavailable_logged_at
    try:
        claimed = await loom.claim(readers, digests)
    except OpsUnavailable:
        at = now()
        if _unavailable_logged_at is None or at - _unavailable_logged_at >= _CLAIM_LOG_EVERY_S:
            _unavailable_logged_at = at
            log.info("the server does not serve the source turn ops; nothing is synced")
        return TurnReport("unavailable", retry_after_s=POLL_INTERVAL_S)
    except LoomError as e:
        # A worker whose claims all fail syncs nothing, and no status in Loom says so.
        # The code is the client's or the server's fixed one: no server text.
        at, logged_at = now(), _claim_failed_logged_at.get(e.code)
        if logged_at is None or at - logged_at >= _CLAIM_LOG_EVERY_S:
            _claim_failed_logged_at[e.code] = at
            log.warning("source claim failed: code=%s", e.code)
        return TurnReport("none", retry_after_s=POLL_INTERVAL_S)
    if claimed.get("status") != "claimed":
        retry, attention = claimed.get("retry_after_s"), claimed.get("attention")
        return TurnReport(
            "none",
            retry_after_s=retry if type(retry) is int and retry > 0 else POLL_INTERVAL_S,
            attention=[
                {key: value for key, value in waiting.items() if isinstance(value, str)}
                for waiting in (attention if isinstance(attention, list) else [])
                if isinstance(waiting, dict)
            ],
        )
    try:
        turn = _Turn(loom, backend, claimed, limits, now)
    except LoomError:
        return TurnReport("stopped")
    report = await turn.run()
    log.info(
        "source turn: source=%r outcome=%s listing=%s error=%s counts=%s retired=%d",
        turn.source,
        report.outcome,
        report.listing,
        report.error,
        report.counts,
        report.retired,
    )
    return report


class _Turn:
    """One claimed turn: the claim, the source it binds and what was done so far."""

    def __init__(
        self,
        loom: LoomOps,
        backend: SyncBackend,
        claimed: dict[str, Any],
        limits: SyncLimits,
        now: Callable[[], float],
    ) -> None:
        source = _read(claimed, "source", dict)
        items = _read(source, "items", list)
        self._loom, self._backend, self._limits, self._now = loom, backend, limits, now
        self._claim: str = _read(claimed, "claim", str)
        self._binding = SyncBinding(
            org=loom.org,
            namespace=_read(source, "namespace", str),
            name=_read(source, "name", str),
            source_id=_read(source, "source_id", str),
            reader=_read(source, "reader", str),
            profile_digest=_read(source, "profile_digest", str),
            ref=_read(source, "ref", str),
            generation=_read(source, "generation", int),
            selection=_read(source, "selection", str),
            changed_since=_read(source, "changed_since", bool),
            items=tuple(_read(item, "id", str) for item in items if isinstance(item, dict)),
        )
        # The source as a log line names it: its namespace and name, never an item.
        self.source = f"{self._binding.namespace}/{self._binding.name}"
        self._full: bool = _read(source, "full", bool)
        # The cursor the server holds: the claim's, then that of each commit that landed.
        self._checkpoint: str = _read(source, "checkpoint", str)
        # The upstream ids on the source's exclusion list. A server that names none
        # excludes nothing here: its answer to an upload is what keeps a document out.
        self._excluded = frozenset(
            one for one in _read(source, "excluded", list) if isinstance(one, str)
        )
        self._deadline = now() + _read(claimed, "turn_ends_in_s", int) - COMMIT_RESERVE_S
        self._seq = 0
        self._counts = dict.fromkeys(_COUNTS, 0)
        self._puts = 0
        self._retired = 0
        # After the first `over_cap` no new address is sent; after the first
        # `over_budget`, no put.
        self._at_cap = self._over_budget = False
        # Whether the server holds the turn's `absent` observations: it retires none of
        # them, so no further one is sent.
        self._absent_held = False
        # Every copy the source holds, once the turn has read them all.
        self._whole: dict[str, _Copy] | None = None

    def _report(
        self, outcome: str, listing: str = "", error: str = "", retry_after_s: int = 0
    ) -> TurnReport:
        return TurnReport(
            outcome,
            retry_after_s=retry_after_s,
            listing=listing,
            error=error,
            counts=dict(self._counts),
            retired=self._retired,
        )

    async def run(self) -> TurnReport:
        listing, error, paced = "partial", "", 0
        try:
            reader = await self._backend.bind(self._binding)
            listing = await self._sync(reader)
        except ClaimLost:
            return self._report("lost")
        except OpsUnavailable:
            # A build without the op answered it, as one may while builds are replaced:
            # that is no failure of the source, so the last commit is not sent.
            return self._report("stopped")
        except RateLimited as e:
            # The server paces the source: the next turn goes on from the checkpoint,
            # after the wait the answer asked.
            paced = e.retry_after_s or POLL_INTERVAL_S
        except ReaderError as e:
            error = e.code if e.code in _TURN_ERRORS else "protocol"
        except LoomError:
            error = "internal"
        try:
            await self._commit(done=True, listing=listing, error=error)
        except ClaimLost:
            return self._report("lost")
        except LoomError:
            return self._report("stopped")
        return self._report("done", listing, error, paced)

    def _scope(self) -> dict[str, Any]:
        binding = self._binding
        return {"namespace": binding.namespace, "name": binding.name, "claim": self._claim}

    async def _commit(
        self,
        *,
        done: bool = False,
        listing: str = "partial",
        error: str = "",
        observations: list[tuple[str, str]] | None = None,
        checkpoint: str | None = None,
    ) -> None:
        """Send one commit. `checkpoint` is the cursor it moves to; None keeps the
        cursor. The turn takes the cursor only when the commit landed, so a later commit
        never carries one that a failed commit asked for."""
        if checkpoint is None:
            checkpoint = self._checkpoint
        self._seq += 1
        answer = await self._loom.commit(
            {
                **self._scope(),
                "seq": self._seq,
                "checkpoint": checkpoint,
                "counts": dict(self._counts),
                "done": done,
                "listing": listing,
                "error": error,
                "observations": [
                    {"document_id": document_id, "kind": kind}
                    for document_id, kind in observations or []
                ],
            }
        )
        if answer.get("status") != "ok":
            raise LoomError("UNREADABLE")
        self._checkpoint = checkpoint
        retired = answer.get("retired")
        if type(retired) is int:
            self._retired += retired
        held = answer.get("absent_held")
        self._absent_held = self._absent_held or (type(held) is int and held > 0)

    async def _page(self, observations: list[tuple[str, str]], checkpoint: str) -> None:
        """Commit `observations`, OBSERVATIONS_PER_COMMIT a commit, and `checkpoint` with
        the last of them: the cursor never passes a removal that was not reported."""
        while len(observations) > OBSERVATIONS_PER_COMMIT:
            await self._commit(observations=observations[:OBSERVATIONS_PER_COMMIT])
            observations = observations[OBSERVATIONS_PER_COMMIT:]
        await self._commit(observations=observations, checkpoint=checkpoint)

    async def _stored(self, ids: list[str] | None = None) -> dict[str, _Copy]:
        """The source's copies by document id: those of the documents `ids`, at most
        STORED_IDS_PER_CALL, or every copy for None. The answer may hold more than was
        asked for. A server that does not read `document_ids` answers a page of every
        copy: at the first copy of a document the call did not name, every copy is
        read, and kept for the rest of the turn. The read of every copy raises `_Spent`
        at the turn's deadline: its length follows what the source holds, and a claim
        that ended inside it would refuse the turn's last commit."""
        if self._whole is not None:
            return self._whole
        named = {} if ids is None else {"document_ids": ids}
        asked = set(ids or ())
        copies: dict[str, _Copy] = {}
        after = ""
        while True:
            page = await self._loom.stored({**self._scope(), "after": after, **named})
            for item in _read(page, "items", list):
                if not isinstance(item, dict):
                    raise LoomError("UNREADABLE")
                copies[_read(item, "document_id", str)] = _Copy(
                    _read(item, "revision", str), _read(item, "searchable", bool)
                )
            if ids is not None and not copies.keys() <= asked:
                return await self._stored()
            following = _read(page, "next", str)
            if not following:
                break
            if following == after:
                raise LoomError("UNREADABLE")
            if ids is None and self._now() >= self._deadline:
                raise _Spent
            after = following
        if ids is None:
            self._whole = copies
        return copies

    def _kept(self, page: Page) -> Page:
        """`page` without the documents on the source's exclusion list, listed or
        reported removed."""
        if not self._excluded:
            return page
        return dataclasses.replace(
            page,
            items=[item for item in page.items if item.id not in self._excluded],
            gone=[gone for gone in page.gone if gone not in self._excluded],
        )

    async def _held(self, page: Page) -> dict[str, _Copy]:
        """The source's copies of the documents `page` names, by document id. An id
        the ops refuse has no copy and is not asked for."""
        ids = [
            one
            for one in dict.fromkeys([*(item.id for item in page.items), *page.gone])
            if 0 < len(one) <= _ID_CHARS
        ]
        held: dict[str, _Copy] = {}
        for start in range(0, len(ids), STORED_IDS_PER_CALL):
            held.update(await self._stored(ids[start : start + STORED_IDS_PER_CALL]))
        return held

    async def _sync(self, reader: SourceReader) -> str:
        """List the source, upload what changed and report removals, a commit a page.
        Each page asks for the copies of the documents it names, so a turn's reads
        follow what it lists and not what the source holds. The answer is the last
        commit's `listing`: `complete` when the listing reached its end, `partial` when
        the turn or the reader stopped before it."""
        seen: set[str] = set()
        observed: list[tuple[str, str]] = []
        complete = more = False
        pages = reader.list_since(
            self._checkpoint or None, full=self._full, deadline=self._deadline
        )
        try:
            async for listed in pages:
                page = self._kept(listed)
                self._counts["listed"] += len(page.items)
                complete, more = page.complete, page.more
                stored = await self._held(page)
                observed = [(gone, "gone") for gone in page.gone if gone in stored]
                for item in page.items:
                    seen.add(item.id)
                    kind = await self._document(reader, item, stored.get(item.id))
                    if kind:
                        observed.append((item.id, kind))
                await self._page(observed, page.checkpoint)
                observed = []
                if self._now() >= self._deadline:
                    raise _Spent
        except _Spent:
            # The page that was cut is listed again by the next turn: its checkpoint is
            # not committed, what its documents showed is.
            if observed:
                await self._page(observed, self._checkpoint)
            return "partial"
        finally:
            close = getattr(pages, "aclose", None)
            if close is not None:
                await close()
        if more:
            # The reader stopped at its own bound: the next turn goes on from the cursor.
            return "partial"
        # Absence is evidence only after a full listing that the reader read whole, and
        # that named every document of the scope and at least one. Finding it reads
        # every copy the source holds, once; a turn whose time ends inside that read
        # reports none.
        if self._full and complete and self._binding.selection == "listed" and seen:
            try:
                copies = await self._stored()
            except _Spent:
                return "partial"
            # An excluded document was dropped from the listing, so the listing is no
            # evidence about it.
            absent = [
                (held, "absent")
                for held in sorted(copies)
                if held not in seen and held not in self._excluded
            ]
            # Declared on every commit from here on, the last one included: one commit
            # carries OBSERVATIONS_PER_COMMIT at most and cannot show the turn's size.
            self._counts["absent"] = len(absent)
            for start in range(0, len(absent), OBSERVATIONS_PER_COMMIT):
                if self._absent_held:
                    break  # the server retires none of them until a person accepts
                if self._now() >= self._deadline:
                    return "partial"
                await self._commit(
                    listing="complete", observations=absent[start : start + OBSERVATIONS_PER_COMMIT]
                )
        return "complete"

    async def _document(self, reader: SourceReader, item: Listed, held: _Copy | None) -> str:
        """Sync one listed document, whose stored copy is `held`. The answer is the
        observation the copy earned: `gone`, `denied` or '' for none."""
        counts = self._counts
        if held and held.searchable and item.revision and held.revision == item.revision:
            counts["unchanged"] += 1
            return ""
        if held is None and (self._over_budget or self._at_cap):
            # Nothing to compare or retire, and its put would not be sent.
            counts["over_budget" if self._over_budget else "over_cap"] += 1
            return ""
        if self._puts >= self._limits.documents_per_turn or self._now() >= self._deadline:
            raise _Spent
        try:
            document = await reader.fetch(item.id, deadline=self._deadline)
        except ReaderError as e:
            if e.code not in _ONE_DOCUMENT:
                raise
            if e.code == "too_large":
                counts["too_large"] += 1
                return ""
            if held and e.code == "protocol":
                # A fetch that found nothing fails as any unreadable answer does; only
                # the reader's own removal check says the document is gone.
                if await reader.removed(item.id, deadline=self._deadline) == "gone":
                    return "gone"
            counts["failed"] += 1
            return "denied" if held and e.code == "denied" else ""
        if held and held.searchable and document.revision and held.revision == document.revision:
            counts["unchanged"] += 1
            return ""
        if self._over_budget:
            counts["over_budget"] += 1
            return ""
        try:
            arguments = {**self._scope(), **_upload(document)}
        except UnicodeError:  # text that is not UTF-8 is no document
            counts["failed"] += 1
            return ""
        most = self._limits.max_put_bytes
        if most is not None and len(json.dumps(arguments)) > most:
            counts["too_large"] += 1
            return ""
        if not await self._backend.still_bound(self._binding):
            raise ReaderError("reconnect_required")
        self._puts += 1
        try:
            answer = await self._loom.put(arguments)
        except LoomError as e:
            if e.code == _PUT_TOO_LARGE:
                counts["too_large"] += 1
                return ""
            if e.code not in _ONE_PUT:
                raise
            counts["failed"] += 1
            return ""
        status = answer.get("status")
        if status == "stored":
            counts["uploaded"] += 1
        elif status in _PUT_COUNTED:
            counts[status] += 1
            self._at_cap = self._at_cap or status == "over_cap"
            self._over_budget = self._over_budget or status == "over_budget"
        else:
            raise LoomError("UNREADABLE")
        return ""


def _upload(document: SyncDocument) -> dict[str, Any]:
    """The put op's arguments for `document`, less the turn's own."""
    text = document.text.encode()
    payload, encoding = document.text, "identity"
    if len(text) > GZIP_ABOVE_BYTES:
        payload = base64.b64encode(gzip.compress(text, mtime=0)).decode("ascii")
        encoding = "gzip"
    return {
        "document_id": document.id,
        "revision": document.revision,
        "text_sha256": hashlib.sha256(text).hexdigest(),
        "title": document.title[:_TITLE_CHARS],
        # A value over the op's bound is left out: the op would refuse the document.
        "source_link": document.link if len(document.link) <= _LINK_CHARS else "",
        "mime_type": document.mime_type,
        "modified_at": document.modified_at if len(document.modified_at) <= _MODIFIED_CHARS else "",
        "tags": list(document.tags),
        "payload": payload,
        "payload_encoding": encoding,
    }
