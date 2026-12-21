"""Document-original sweep: `loom.document_blobs` rows no live document names,
and bucket objects no row names.

The one place outside erasure that deletes an original. A document delete, a
re-upload with other bytes and a retention TTL on `loom.documents` all leave the old
original behind; this pass deletes every original that no live document
(`LIVE_ORIGINAL_SQL`) names, nor, under the Postgres authority, a live document of
an unpublished commit (`blobs.owed_originals`, read before each page) or an unexpired
upload (`blobs.uploads_holding`, read after it), and nothing has written for at least
`document_blob_min_age_seconds`. A write stores its original before the document row
that names it, so a younger original may belong to a write still in flight; the delete
repeats the age check, so an original stored again between the read and the delete
keeps its new row.

It walks one namespace at a time, each read bounded by the namespace and a
batch, so no statement scans every tenant's documents at once. A namespace with an
active legal hold is skipped whole, as is every namespace of an org whose holds
cannot be read: once an older row is merged away nothing tells whose an older
original was, so a held document's could not be spared alone. A namespace whose
sweep fails is recorded as the pass's failure, and the walk goes on to the next.

With a bucket configured (`document_s3_bucket`) the objects of the rows it
deletes go with them; a row naming an object it cannot reach (another bucket,
or no bucket configured) is kept and recorded as the pass's failure. Before
the namespaces, the pass walks the bucket's originals a page at a time from
where the last pass stopped (the pass cursor), since that walk is bounded and
the namespace walk is not, and deletes each object no catalog row names that
is older than the same age (the catalog read with sequential consistency): the
object of a row a re-upload replaced, of a write whose row never landed, or
one whose delete failed. Each page is one listing, a catalog read by the
table's sort key (as many keys to a statement as one parameter carries), one
delete, and, for each original no row holds, one listing of its prefix (four
at a time) and a delete of its upload records, all bounded by the page.

Under the Postgres authority the catalog is Postgres's (`server/knowledge/store/
pg_blobs.py`) and ClickHouse keeps only the bytes of the originals held there, so a
move to the bucket or a write whose catalog row never landed leaves a bytes row no
catalog row holds the bytes by. After the bucket walk and before the namespaces, for the
same reason, the pass walks those rows a page at a time from its own cursor
(`_sweep_bytes`, a loom.cursors row) and deletes the ones older than the same age, one
delete a page, sparing a namespace with an active legal hold. A namespace's candidates
are then catalog rows, of which those ClickHouse names are left out, so a page may delete
none: its walk reads at most _MAX_BATCHES pages a pass, and the next pass goes on from the
sha it stopped after (`SWEEP_POSITIONS`, written after each page). A pass may then end at
its deadline before the last namespace, so the walk across namespaces goes on from the
namespace it swept last (`NAMESPACES_CURSOR`, written after each), and starts over once it
reached the end.

Erasure does not wait for this: its own step deletes every original of the
scope, but for another user's write that a user erasure keeps.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from server.core import object_store as objects
from server.core import pg, pg_cursors
from server.core.background import gather_or_cancel
from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.sweep_cursors import (
    BYTES_CURSOR,
    NAMESPACES_CURSOR,
    SWEEP_POSITIONS,
)
from server.knowledge.store import blobs
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# Originals read per statement, as many as one bound parameter carries (the
# delete binds them all, `ch_params.FIELD_BYTES`); at most _MAX_BATCHES of them per
# namespace per pass, and the next pass continues.
_BATCH = 800  # not a setting: what one parameter carries
_MAX_BATCHES = 25
# Namespaces listed per read of the walk.
_NAMESPACES = 500

# Bucket keys listed per page; `document_blob_gc_object_pages` of them a pass, and
# the next pass continues from the cursor.
_OBJECT_PAGE = 1000  # not a setting: the S3 listing's limit

# Bytes rows read per page of the bytes walk, and pages a pass; the next pass continues
# from the walk's loom.cursors row.
_BYTES_PAGE = 1000  # not a setting: a page's keys fit one bound parameter
_BYTES_PAGES = 25  # not a setting: as many pages as a namespace's batches a pass


@dataclass(frozen=True)
class BlobGcResult:
    deleted: int  # originals deleted this pass
    namespaces: int  # (org, namespace) pairs they came from
    objects: int = 0  # bucket objects no row named, deleted this pass
    bytes_rows: int = 0  # ClickHouse bytes rows no catalog row held, deleted this pass


async def sweep_namespace(org: str, namespace: str, min_age_s: int, *, after: str = "") -> int:
    """Delete the namespace's unreferenced originals, up to _MAX_BATCHES pages from after
    the sha `after`; returns how many went. The sha cursor moves past every page, so a row
    the delete spared is not read again this pass. Under the Postgres authority the sha
    each page stopped after ('' once the walk reached the namespace's end) is written as
    the namespace's position when it moved, so a pass cut at its deadline keeps this
    page's progress."""
    deleted = 0
    for _ in range(_MAX_BATCHES):
        # Before the candidates: a commit that publishes in between is read there.
        owed = await blobs.owed_originals(org, namespace)
        page = await blobs.unreferenced(org, namespace, min_age_s, _BATCH, after=after)
        # Under the Postgres authority the uploads are in Postgres: the page's shas are
        # bound into Postgres; the cursor and the walk's end still follow the whole page.
        held = await blobs.uploads_holding(org, namespace, page.shas) if page.shas else set()
        doomed = [s for s in page.shas if s not in owed and s not in held]
        if doomed:
            result = await blobs.delete(org, namespace, doomed, min_age_s=min_age_s)
            deleted += result.gone
            if result.kept:
                pass_context.note_failure(
                    RuntimeError(
                        f"{result.kept} object(s) are outside LOOM_DOCUMENT_S3_BUCKET, or it"
                        " is unset; the rows naming them are kept"
                    ),
                    "document_blob_gc: unreachable objects",
                )
            if result.error is not None:
                # The rows are gone and their upload records kept; the walk retries the
                # objects.
                pass_context.note_failure(result.error, "document_blob_gc: object delete")
        if pg.enabled() and page.after != after:
            row = pg_cursors.Row(value=page.after)
            await pg_cursors.put(org, SWEEP_POSITIONS, namespace, "", row)
        after = page.after
        if not after:
            break
    return deleted


async def _sweep_bucket(min_age_s: int) -> int:
    """Up to `document_blob_gc_object_pages` pages of the bucket from the pass
    cursor; the cursor left is where the next pass starts. At the end of the
    bucket it is the root prefix itself, which sorts before every key under it,
    so the next walk starts over: the supervisor keeps only a cursor that is not
    empty.

    A page whose delete the store refuses is recorded as the pass's failure and
    passed over, so one object the store keeps does not stop the walk; the next
    walk tries it again. Keys Loom writes fit the cursor (`object_store.MAX_KEY`);
    a longer key some other writer left is kept cut short, which sorts before it,
    so the next pass reads again only the keys sharing that prefix."""
    swept, after = 0, pass_context.resume_cursor()
    bucket = settings.document_s3_bucket
    for _ in range(int(settings.document_blob_gc_object_pages)):
        try:
            page = await blobs.unnamed_objects(after, _OBJECT_PAGE, min_age_s)
        except Exception as e:  # noqa: BLE001 — the namespace walk must still run this pass
            # The bucket cannot be listed or the catalog read: the walk stops here,
            # and the next pass resumes from this cursor.
            pass_context.note_failure(e, "document_blob_gc: bucket walk")
            break
        after = page.after
        try:
            await objects.delete(bucket, page.keys)
            swept += len(page.keys)
        except objects.ObjectStoreError as e:
            # The upload records stay; the next walk tries the objects again.
            pass_context.note_failure(e, "document_blob_gc: bucket delete")
        else:
            try:
                await _forget(page, bucket, min_age_s)
            except Exception as e:  # noqa: BLE001 — the namespace walk must still run this pass
                pass_context.note_failure(e, "document_blob_gc: forget uploads")
        # Set after every page, so a pass cut at its deadline keeps this page's progress.
        pass_context.set_cursor(after or objects.root_prefix())
        if not after:
            break
    return swept


async def _forget(page: blobs.Unnamed, bucket: str, min_age_s: int) -> None:
    """The upload records of the originals no row holds whose prefix lists empty
    once the page's delete went: another write of one (younger, or on another
    page) keeps its records. The listings share the store's listing threads. A
    listing the store fails keeps its original's records, and with its objects
    already gone no later walk offers it again: the records (who uploaded which
    bytes, no content) stay until an erasure of that user or namespace."""

    async def empty(key: tuple[str, str, str]) -> bool:
        org, ns, sha = key
        prefix = objects.original_prefix(org, ns, sha)
        try:
            return not await objects.count_under(bucket, prefix)
        except objects.ObjectStoreError as e:
            pass_context.note_failure(e, "document_blob_gc: bucket recount")
            return False

    emptied = await gather_or_cancel(*(empty(k) for k in page.orphans))
    await blobs.forget_uploads(
        [k for k, is_empty in zip(page.orphans, emptied, strict=True) if is_empty], min_age_s
    )


async def _walk_cursor(consumer: str) -> list[str]:
    """The key a walk under the Postgres authority stopped after; [] at its start."""
    heads = await pg_cursors.get_many(consumer, [("", "", "", "")])
    return json.loads(heads[0].value) if heads and heads[0].value else []


async def _put_walk_cursor(consumer: str, key: Sequence[str]) -> None:
    """As a JSON key: it may hold text Postgres stores only escaped."""
    await pg_cursors.put("", consumer, "", "", pg_cursors.Row(value=json.dumps(list(key))))


async def _sweep_bytes(min_age_s: int) -> int:
    """Under the Postgres authority, up to _BYTES_PAGES pages of the ClickHouse bytes rows
    no catalog row holds (`blobs.unnamed_bytes`) from the walk's cursor, each page's
    deleted in one statement but those of a namespace a legal hold keeps, which the next
    full walk reads again. The cursor is written after each page's delete and goes back
    to the start at the end of the table. A failure, a page whose legal holds cannot be
    read included, is the pass's and stops the walk where it is, so the next pass reads
    that page again; the namespace walk still runs."""
    org, ns, sha = await _walk_cursor(BYTES_CURSOR) or ("", "", "")
    swept, after = 0, (org, ns, sha)
    for _ in range(_BYTES_PAGES):
        try:
            page = await blobs.unnamed_bytes(after, _BYTES_PAGE, min_age_s)
            pairs = sorted({(org, ns) for org, ns, _ in page.unnamed})
            held = await _held(pairs, unreadable_held=False)
            doomed = [k for k in page.unnamed if (k[0], k[1]) not in held]
            await blobs.free_bytes(doomed, min_age_s)
            swept += len(doomed)
            after = page.after or ("", "", "")
            await _put_walk_cursor(BYTES_CURSOR, after)
        except Exception as e:  # noqa: BLE001 — the namespace walk must still run this pass
            pass_context.note_failure(e, "document_blob_gc: bytes walk")
            break
        if page.after is None:
            break
    return swept


async def _held(
    page: list[tuple[str, str]], *, unreadable_held: bool = True
) -> set[tuple[str, str]]:
    """The namespaces of a page with an active legal hold, which keep every original: an
    older row's original cannot be told from an unnamed one once the row is merged away.
    One keyed read an org; every namespace of an org whose holds cannot be read, or with
    `unreadable_held` false, HoldsUnreadable."""
    by_org: dict[str, list[str]] = {}
    for org, ns in page:
        by_org.setdefault(org, []).append(ns)
    out: set[tuple[str, str]] = set()
    for org, names in by_org.items():
        try:
            out |= {(org, ns) for ns in await legal_holds.namespaces_with_active_holds(org, names)}
        except HoldsUnreadable as e:
            if not unreadable_held:
                raise
            pass_context.note_failure(e, "legal holds")
            out |= {(org, ns) for ns in names}
    return out


async def _positions(page: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Under the Postgres authority, the sha each namespace of the page stopped after in an
    earlier pass, in one read; a namespace with none starts at its first original."""
    keys = [(org, ns, "", "") for org, ns in page]
    return {(h.org, h.namespace): h.value for h in await pg_cursors.get_many(SWEEP_POSITIONS, keys)}


async def _sweep_namespaces(min_age_s: int) -> tuple[int, int]:
    """Every namespace but those under a legal hold, a page of namespaces at a time: the
    originals deleted, and the namespaces they came from. A namespace whose sweep fails is
    the pass's failure and the walk goes on to the next. Under the Postgres authority the
    walk starts after the namespace it swept last, writes each it sweeps, and goes back
    to the start once it reached the end, as a large namespace may cost pages that delete
    nothing and a pass ends at its deadline."""
    deleted = touched = 0
    after = ("", "")
    if pg.enabled():
        org, ns = await _walk_cursor(NAMESPACES_CURSOR) or after
        after = (org, ns)
    while True:
        page = await blobs.namespaces(after, _NAMESPACES)
        held = await _held(page)
        starts = await _positions(page) if pg.enabled() else {}
        for org, ns in page:
            if (org, ns) in held:
                continue
            try:
                n = await sweep_namespace(org, ns, min_age_s, after=starts.get((org, ns), ""))
            except Exception as e:  # noqa: BLE001 — one namespace must not stop the walk
                pass_context.note_failure(e, f"document_blob_gc: {org}/{ns}")
                n = 0
            deleted += n
            touched += 1 if n else 0
            if pg.enabled():
                await _put_walk_cursor(NAMESPACES_CURSOR, (org, ns))
        if len(page) < _NAMESPACES:
            break
        after = page[-1]
    if pg.enabled():
        await _put_walk_cursor(NAMESPACES_CURSOR, ("", ""))
    return deleted, touched


async def run_pass() -> BlobGcResult:
    min_age = int(settings.document_blob_min_age_seconds)
    with record_pass("document_blob_gc") as rec:
        # The bucket walk first: it is bounded (its pages), the namespace walk is
        # not, and a pass cut at its deadline must not starve the walk for good.
        swept = await _sweep_bucket(min_age) if settings.document_s3_bucket else 0
        # Bounded too, and before the namespace walk for the same reason.
        freed = await _sweep_bytes(min_age) if pg.enabled() else 0
        deleted, touched = await _sweep_namespaces(min_age)
        rec.outcome = {"deleted": deleted, "namespaces": touched, "objects_deleted": swept}
        if pg.enabled():
            rec.outcome["bytes_rows_deleted"] = freed
    if swept:
        log.info("document_blob_gc: deleted %d unnamed object(s)", swept)
    if freed:
        log.info("document_blob_gc: deleted %d unnamed bytes row(s)", freed)
    if deleted:
        log.info(
            "document_blob_gc: deleted %d unreferenced original(s) in %d namespace(s)",
            deleted,
            touched,
        )
    elif not swept and not freed:
        pass_context.mark_idle()
    return BlobGcResult(deleted=deleted, namespaces=touched, objects=swept, bytes_rows=freed)
