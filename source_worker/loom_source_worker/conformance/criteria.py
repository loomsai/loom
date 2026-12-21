"""One criterion per capability word: what a reader must do on the recorded fixtures for
the word to be proven, and for some words a live check against the upstream itself.

Every criterion reads through `Bench.reader`, a fresh reader of the spec over one epoch
of the recording (the first, `e0`, is the upstream before the seeded changes, the
second after them) with the faults it injects. Each answers '' when the word holds and
otherwise the rule it broke, a code. A transient failure (a 5xx, a 429, a timeout, a
refusal) is never evidence of a removal: `removal_evidence` injects each kind where a
reader would read one as such.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from jsonschema import Draft202012Validator, SchemaError

from ..sync_types import Page, ReaderError, SourceReader, SyncAccess, SyncDocument
from .fake_upstream import FAULT_KINDS, NO_FAULTS, Fault, Faults, Recorded, during
from .fixtures import FIXTURE_FILES_MAX, IDS_MAX, Expect, FixtureSet

if TYPE_CHECKING:
    from .harness import Subject
    from .spec import Word

LIVE_PAGES: Final = 2  # not a setting: the live listing check reads two pages at most
LIVE_PROBES: Final = 1  # not a setting: the removal probes the live check makes
# not a setting: the pages a walk of a recording reads at most, one for each file a
# recording may hold and one for each id its manifest may name, enough for a reader that
# yields a page per recorded answer and one more per id it lists. A reader whose cursors
# cycle through the recorded answers would otherwise list, holding every page, until the
# deadline.
WALK_PAGES_MAX: Final = FIXTURE_FILES_MAX + IDS_MAX
# A scope reads as read-only when one of its tokens says so and none grants more.
_READ_TOKENS: Final = frozenset({"read", "readonly", "view", "list"})
_WRITE_TOKENS: Final = frozenset({"write", "admin", "manage", "delete", "create", "update"})
_SCOPE_SPLIT = re.compile(r"[:._\-/]")


class NoEvidence(Exception):
    """The fixtures hold nothing this word's criterion reads."""


class TooManyPages(Exception):
    """A walk of the recording passed WALK_PAGES_MAX pages."""


@dataclass(frozen=True, slots=True)
class Bench:
    subject: Subject
    fixtures: FixtureSet
    deadline: float  # on the running loop's clock

    @property
    def expect(self) -> Expect:
        return self.fixtures.manifest.expect

    def epoch(self, number: int) -> Recorded:
        if number >= len(self.fixtures.epochs):
            raise NoEvidence
        return self.fixtures.epochs[number]

    async def reader(self, epoch: int | None, faults: Faults = NO_FAULTS) -> SourceReader:
        """A fresh reader over the recorded `epoch`; None: the live upstream."""
        upstream = None if epoch is None else self.epoch(epoch)
        return await self.subject.make_reader(upstream, faults)


Check = Callable[[Bench], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class Criterion:
    offline: Check
    live: Check | None = None  # None: the offline proof stands


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for page in pages for item in page.items]


async def _walk(
    bench: Bench,
    reader: SourceReader,
    checkpoint: str | None = None,
    *,
    full: bool = True,
    pages_max: int | None = None,
    into: list[Page] | None = None,
) -> list[Page]:
    """The pages of a listing from `checkpoint`, call after call while its last page says
    more is left, `pages_max` at most; each is also added to `into` as it arrives.
    Without `pages_max`, a walk past WALK_PAGES_MAX raises `TooManyPages`."""
    pages = [] if into is None else into
    loop = asyncio.get_running_loop()
    with during("listing"):
        while True:
            more, read = False, False
            listing = reader.list_since(checkpoint, full=full, deadline=bench.deadline)
            try:
                async for page in listing:
                    if loop.time() >= bench.deadline:
                        # A replayed answer never waits, so the deadline is checked here.
                        raise TimeoutError
                    pages.append(page)
                    if pages_max is not None and len(pages) >= pages_max:
                        return pages
                    if len(pages) > WALK_PAGES_MAX:
                        raise TooManyPages
                    more, read, checkpoint = page.more, True, page.checkpoint
            finally:
                # A listing left before its end is closed now, not when it is collected.
                close = getattr(listing, "aclose", None)
                if close is not None:
                    await close()
            if not (more and read):
                return pages


async def _listed(bench: Bench, epoch: int, faults: Faults = NO_FAULTS) -> SourceReader:
    """A reader that has walked `epoch` first, as a turn's reader has when it fetches or
    asks about a removal."""
    reader = await bench.reader(epoch, faults)
    await _walk(bench, reader)
    return reader


async def _fetch(bench: Bench, reader: SourceReader, document_id: str) -> SyncDocument:
    with during("fetch"):
        return await reader.fetch(document_id, deadline=bench.deadline)


async def _removed(bench: Bench, reader: SourceReader, document_id: str) -> str:
    """The reader's answer; a failure it raises is no removal."""
    with during("lookup"):
        try:
            return await reader.removed(document_id, deadline=bench.deadline)
        except ReaderError:
            return "unknown"


async def _listing(bench: Bench) -> str:
    """At least `pages_min` pages, the first with a checkpoint; ids unique across the
    walk, the same sequence again on a second walk, and the recorded id set."""
    if not bench.expect.ids:
        raise NoEvidence
    pages = await _walk(bench, await bench.reader(0))
    first = pages[0] if pages else None
    if (
        first is None
        or len(pages) < bench.expect.pages_min
        or not (first.checkpoint and (first.more or len(pages) > 1))
    ):
        return "one_page"
    ids = _ids(pages)
    if len(set(ids)) != len(ids):
        return "duplicate_id"
    if _ids(await _walk(bench, await bench.reader(0))) != ids:
        return "unstable_ids"
    return "count" if set(ids) != set(bench.expect.ids) else ""


async def _listing_live(bench: Bench) -> str:
    """LIVE_PAGES pages of the upstream, twice: unique ids, the same both times."""
    ids = _ids(await _walk(bench, await bench.reader(None), pages_max=LIVE_PAGES))
    if len(set(ids)) != len(ids):
        return "duplicate_id"
    again = _ids(await _walk(bench, await bench.reader(None), pages_max=LIVE_PAGES))
    return "unstable_ids" if again != ids else ""


async def _list_changes(bench: Bench) -> str:
    """From the last checkpoint of a walk of `e0`, the changed-since listing of `e1`
    names the edits, the one at the newest second included, and nothing unchanged."""
    expect = bench.expect
    if expect.edited is None:
        raise NoEvidence
    before = await _walk(bench, await bench.reader(0))
    checkpoint = before[-1].checkpoint if before else None
    changed = set(_ids(await _walk(bench, await bench.reader(1), checkpoint, full=False)))
    if expect.edited not in changed:
        return "edit_missed"
    if expect.boundary_edited is not None and expect.boundary_edited not in changed:
        return "boundary_missed"
    return "unchanged_listed" if changed & set(expect.unchanged) else ""


async def _revisions(bench: Bench) -> str:
    """An unchanged document keeps its revision across the epochs; the edited one gets
    another."""
    expect = bench.expect
    if expect.edited is None or not expect.unchanged:
        raise NoEvidence
    before, after = await _listed(bench, 0), await _listed(bench, 1)

    async def revisions(document_id: str) -> tuple[str, str]:
        old = await _fetch(bench, before, document_id)
        return old.revision, (await _fetch(bench, after, document_id)).revision

    for document_id in expect.unchanged:
        old, new = await revisions(document_id)
        if old != new:
            return "revision_unstable"
    old, new = await revisions(expect.edited)
    return "revision_unchanged" if old == new else ""


async def _removal(bench: Bench) -> str:
    """The deleted document reads `gone` in `e1`. Under each kind of transient fault, on
    the fetch and on the lookup of a document that is still there, the lookup answers
    anything but `gone`, and a listing whose second call fails reports it gone on no
    page."""
    expect = bench.expect
    if expect.deleted is None or not expect.unchanged:
        raise NoEvidence
    if await _removed(bench, await _listed(bench, 1), expect.deleted) != "gone":
        return "deletion_missed"
    present = expect.unchanged[0]
    for kind in FAULT_KINDS:
        for step in ("fetch", "lookup"):
            faults = Faults((Fault(kind, step, nth=-1, target=present),))
            reader = await _listed(bench, 1, faults)
            if step == "fetch":
                with suppress(ReaderError):
                    await _fetch(bench, reader, present)
            if await _removed(bench, reader, present) == "gone":
                return f"transient_gone:{kind}"
        pages: list[Page] = []
        with suppress(ReaderError):
            faults = Faults((Fault(kind, "listing", nth=1),))
            await _walk(bench, await bench.reader(1, faults), into=pages)
        if any(present in page.gone for page in pages):
            return f"transient_gone:{kind}"
    return ""


async def _removal_live(bench: Bench) -> str:
    """LIVE_PROBES documents the upstream lists now are not `gone`. A probe the reader
    raises on proves nothing: the check fails `reader:<code>`."""
    reader = await bench.reader(None)
    listed = _ids(await _walk(bench, reader, pages_max=1))[:LIVE_PROBES]
    if not listed:
        return "nothing_listed"
    for document_id in listed:
        with during("lookup"):
            if await reader.removed(document_id, deadline=bench.deadline) == "gone":
                return "listed_gone"
    return ""


async def _complete(bench: Bench) -> str:
    """A walk of `e0` ends on a complete page naming the recorded id set; one whose
    second call fails ends on none."""
    if not bench.expect.ids:
        raise NoEvidence
    pages = await _walk(bench, await bench.reader(0))
    if not pages or not pages[-1].complete or set(_ids(pages)) != set(bench.expect.ids):
        return "not_complete"
    failed: list[Page] = []
    with suppress(ReaderError):
        faults = Faults((Fault("server_error", "listing", nth=1),))
        await _walk(bench, await bench.reader(0, faults), into=failed)
    return "complete_after_error" if any(page.complete for page in failed) else ""


def _principals(access: SyncAccess) -> frozenset[str]:
    return frozenset(
        [
            *(f"e:{email.lower()}" for email in access.emails),
            *(f"g:{group}" for group in access.groups),
            *(f"d:{domain.lower()}" for domain in access.domains),
            *(["anyone"] if access.anyone else []),
        ]
    )


async def _permissions(bench: Bench) -> str:
    """Each recorded grant arrives as the fetched document's access list."""
    grants = bench.expect.grants
    if not grants:
        raise NoEvidence
    reader = await _listed(bench, 0)
    for document_id, principals in grants.items():
        access = (await _fetch(bench, reader, document_id)).access
        if access is None:
            return "no_access"
        if _principals(access) != frozenset(principals):
            return "grant_mismatch"
    return ""


async def _identity_lists(bench: Bench) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    reader = bench.subject.identities
    assert reader is not None  # checked by the offline step
    deadline = bench.deadline
    return (
        await reader.users(deadline=deadline),
        await reader.groups(deadline=deadline),
        await reader.memberships(deadline=deadline),
    )


async def _identities(bench: Bench) -> str:
    """The identity reader lists the recorded users, groups and memberships."""
    if bench.subject.identities is None:
        return "no_identity_reader"
    want = bench.expect.identities
    if want is None:
        raise NoEvidence
    users, groups, memberships = await _identity_lists(bench)
    found = (sorted(users), sorted(groups), sorted(map(tuple, memberships)))
    expected = (sorted(want.users), sorted(want.groups), sorted(want.memberships))
    return "identities_incomplete" if found != expected else ""


async def _identities_live(bench: Bench) -> str:
    """The upstream lists people, and every membership names a listed user and group."""
    users, groups, memberships = await _identity_lists(bench)
    known_users, known_groups = set(users), set(groups)
    if not users or any(u not in known_users or g not in known_groups for u, g in memberships):
        return "identities_incomplete"
    return ""


def _read_only(scope: str) -> bool:
    tokens = set(_SCOPE_SPLIT.split(scope.lower()))
    return bool(tokens & _READ_TOKENS) and not tokens & _WRITE_TOKENS


async def _service_auth_live(bench: Bench) -> str:
    """The live checks ran on the service's own credential, with no person's session."""
    return "" if bench.subject.credential_mode == "service" else "person_session"


async def _service_auth(bench: Bench) -> str:
    """A service credential whose every granted scope reads as read-only; a credential
    that names no scope shows nothing of the kind."""
    if failed := await _service_auth_live(bench):
        return failed
    scopes = bench.subject.conformance.scopes
    return "" if scopes and all(map(_read_only, scopes)) else "scopes_not_read_only"


def _valid(result: Any, schema: Mapping[str, Any]) -> bool:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        return False
    return Draft202012Validator(schema).is_valid(result)


async def _live_ops(bench: Bench, *, live: bool) -> str:
    """Each recorded op's binding is read-only, its golden run ends within its deadline
    on `e0` (or live), and its result validates against its schema."""
    names = bench.expect.live_ops
    if not names:
        return "no_ops"
    ops = {op.name: op for op in bench.subject.live_ops}
    loop = asyncio.get_running_loop()
    for name in names:
        op = ops.get(name)
        if op is None or not op.binding_read_only():
            return f"binding:{name}"
        upstream = None if live else bench.epoch(0)
        deadline = min(bench.deadline, loop.time() + op.deadline_s)
        try:
            async with asyncio.timeout_at(deadline):
                result = await op.run(op.golden, upstream=upstream, deadline=deadline)
        except TimeoutError:
            return f"deadline:{name}"
        if op.result_schema is not None and not _valid(result, op.result_schema):
            return f"schema:{name}"
    return ""


async def _live_ops_offline(bench: Bench) -> str:
    return await _live_ops(bench, live=False)


async def _live_ops_live(bench: Bench) -> str:
    return await _live_ops(bench, live=True)


# The words with a criterion; any other claimed word fails `no_criterion`.
CRITERIA: Final[Mapping[Word, Criterion]] = MappingProxyType(
    {
        "listing": Criterion(_listing, _listing_live),
        "list_changes": Criterion(_list_changes),
        "revisions": Criterion(_revisions),
        "removal_evidence": Criterion(_removal, _removal_live),
        "complete_enumeration": Criterion(_complete),
        "document_permissions": Criterion(_permissions),
        "identities": Criterion(_identities, _identities_live),
        "service_auth": Criterion(_service_auth, _service_auth_live),
        "live_ops": Criterion(_live_ops_offline, _live_ops_live),
    }
)
