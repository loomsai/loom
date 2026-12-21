"""The document originals a Postgres restore could lose to the bucket walk
(`loom reconcile --restored postgres`).

Under the Postgres authority a move of `loom knowledge migrate-originals` switches its
original to the bucket in Postgres alone, and the sweep then frees the original's bytes
row in ClickHouse (`blobs.unnamed_bytes`). A Postgres restored to before that switch
holds the catalog row with its bytes in ClickHouse, which are gone, while the object no
catalog row names is the bucket walk's. So the reconcile relinks such a row to the
object under its original's prefix before any process starts (`relink`). A Postgres
restored to before the first boot's catalog copy holds no catalog row at all: the next
boot copies from ClickHouse, which holds no row of the moved original once its bytes are
freed, so the reconcile refuses while the bucket holds an original of a key no ClickHouse
row holds (`unnamed_in_bucket`).
"""

from __future__ import annotations

from typing import Any

from server.core import mode_steps
from server.core import object_store as objects
from server.knowledge.store import blobs, pg_blobs
from server.settings import settings

CATALOG_STEP = "heads_copied:document_catalog"
_PAGE = 1000  # not a setting: an operator command's page, the S3 listing's limit


async def unnamed_in_bucket(ch: Any) -> int:
    """While the catalog's first-boot copy has not passed, the objects in the bucket of
    originals no ClickHouse loom.document_blobs row holds; 0 once it has. An object a
    re-upload replaced is left out: a row still holds its original."""
    bucket = settings.document_s3_bucket
    if not await mode_steps.open_steps([CATALOG_STEP]):
        return 0
    found, after = 0, ""
    while True:
        page = await objects.list_page(
            bucket, objects.root_prefix(), start_after=after, max_keys=_PAGE
        )
        scoped = [(o.key, objects.scope_of(o.key)) for o in page.objects]
        keys = sorted({sk for _, sk in scoped if sk is not None})
        _, held = await blobs.named_in_clickhouse(keys, ch)
        found += sum(1 for _, sk in scoped if sk is not None and sk not in held)
        if not page.more or not page.objects:
            return found
        after = page.objects[-1].key


async def relink(*, apply: bool, ch: Any) -> int:
    """Each catalog row holding its bytes in ClickHouse whose key loom.document_blobs holds
    no bytes row of, while its original's prefix lists an object: switched to that object
    with `switch_to`'s compare-and-set when `apply`. The rows switched, or with no `apply`
    the rows to switch."""
    bucket = settings.document_s3_bucket
    relinked = 0
    after: pg_blobs.Key = ("", "", "")
    while True:
        page = await pg_blobs.held_page(after, _PAGE)
        if not page:
            return relinked
        keys = [(org, namespace, entry.sha) for org, namespace, entry in page]
        held = await blobs.bytes_held(keys, ch=ch)
        for (_, _, entry), key in zip(page, keys, strict=True):
            if key in held:
                continue
            listed = await objects.keys_under(bucket, objects.original_prefix(*key))
            if not listed:
                continue  # a missing original, as on a ClickHouse-only deployment
            # Every object under the prefix holds the same bytes: one is enough. A row a
            # write restamped since the read is not switched, nor counted.
            loc = objects.Location(bucket, max(listed)).uri()
            if not apply or await pg_blobs.switch_to(key, entry.version_ms, loc):
                relinked += 1
        if len(page) < _PAGE:
            return relinked
        after = keys[-1]
