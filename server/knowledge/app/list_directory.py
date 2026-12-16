"""knowledge.list with `delimiter`: one folder of the readable namespaces' own documents, in
path order.

A folder holds the documents whose address starts with the one `uri_prefix`: those with
no '/' after it are its rows, and the others are counted under the next segment of their
address, its prefixes. The checked mirror leg is not run: a mirrored source's copies are
listed only in a list by time, which pages them with each reader's proofs, so a folder
never reads them and never marks the request as private work."""

from __future__ import annotations

import json
from collections.abc import Sequence

from server.core.ch import own_write_reads
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.errors import CursorOrderChangedError, ValidationError
from server.core.tag_sql import list_tag_filter
from server.knowledge.api.models_knowledge import (
    DirectoryPrefix,
    KnowledgeListInput,
    KnowledgeListOutput,
)
from server.knowledge.app import copy_freshness, document_reads, list_living
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.domain import list_filters, list_order
from server.knowledge.domain.date_range import date_range
from server.knowledge.domain.list_order import PathBound
from server.knowledge.store import documents
from server.knowledge.store.documents import DirectoryEntry
from server.observability.budget_shape import note_budget_shape

# The budget shape of a folder listing (`OP_SHAPE_BUDGETS_P99_MS["knowledge.list"]`).
DIRECTORY_SHAPE = "directory"


async def list_directory(input: KnowledgeListInput) -> KnowledgeListOutput:
    """The folder `input.uri_prefix` names ('' = the top) with the request's tag, date,
    namespace, include_superseded and exclude_replaced filters, `limit` entries a page."""
    # served: hidden_text.served
    note_budget_shape(DIRECTORY_SHAPE)
    prefix = _folder(input.uri_prefix)
    dated = date_range(input.since, input.until)  # refuses `until` earlier than `since`
    names = await readable_namespaces(input.org, input.namespace, input.namespaces)
    after = _position(input.cursor, input.org, prefix, names) if input.cursor else None
    withheld = await copy_freshness.withheld(input.org, names)
    with own_write_reads():  # a document added a call ago
        entries = await documents.directory_entries(
            input.org,
            names,
            prefix=prefix,
            after=after,
            include_superseded=input.include_superseded,
            tag_filter=list_tag_filter(input.tags, every=input.tags_every),
            tags_none=input.tags_none,
            dated=dated,
            exclude_replaced=input.exclude_replaced,
            exclude=withheld.sql,
            limit=input.limit + 1,
        )
        page = entries[: input.limit]
        addresses = [(e.namespace, e.entry) for e in page if not e.is_prefix]
        rows = await documents.list_rows_at(
            input.org, addresses, include_superseded=input.include_superseded
        )
        by_address = {(r["namespace"], r["source_uri"]): r for r in rows}
        # In path order; a document deleted between the two reads is dropped.
        listed = [by_address[a] for a in addresses if a in by_address]
        facts = await document_reads.list_facts(input.org, listed, names)
    living = await list_living.read_living(input.org, listed, list_living.Selection())
    return KnowledgeListOutput(
        rows=document_reads.list_entries(listed, input, facts, living),
        checked=living.checked(addresses),
        prefixes=[
            DirectoryPrefix(namespace=e.namespace, prefix=e.entry, documents=e.documents)
            for e in page
            if e.is_prefix
        ],
        next_cursor=(
            _cursor(page[-1], input.org, prefix, names) if len(entries) > input.limit else None
        ),
    )


def _folder(uri_prefix: Sequence[str]) -> str:
    """The one folder `uri_prefix` names, '' for the top; two or more answer 422
    `filter_combination`."""
    named = [p for p in uri_prefix if p]
    if len(named) > 1:
        raise ValidationError(
            list_filters.ONE_FOLDER,
            reason="filter_combination",
            fields=["delimiter", "uri_prefix"],
        )
    return named[0] if named else ""


def _scope(org: str, prefix: str, namespaces: Sequence[str]) -> list[str]:
    """What a folder cursor holds for: the folder and the namespaces listed."""
    return ["knowledge.list:directory", org, prefix, *sorted(namespaces)]


def _cursor(last: DirectoryEntry, org: str, prefix: str, namespaces: Sequence[str]) -> str:
    """The cursor of the page after `last`, for this folder and these namespaces."""
    bound = list_order.after_path_entry(last.namespace, last.entry, last.is_prefix)
    return encode_bound_key(
        _scope(org, prefix, namespaces), json.dumps(bound, separators=(",", ":"))
    )


def _position(cursor: str, org: str, prefix: str, namespaces: list[str]) -> PathBound:
    """The bound a folder cursor carries, read back only for this folder and these
    namespaces. A cursor of a list of these namespaces in another order answers
    CURSOR_ORDER_CHANGED; any other one not issued here, 422."""
    try:
        key = decode_bound_key(cursor, _scope(org, prefix, namespaces))
    except ValidationError:
        if document_reads.list_cursor_reads(cursor, org, namespaces):
            raise CursorOrderChangedError(
                "Start again without a cursor to list a folder."
            ) from None
        raise
    # The MAC holds, so `_cursor` wrote the key.
    namespace, address, inclusive = json.loads(key)
    return namespace, address, inclusive
