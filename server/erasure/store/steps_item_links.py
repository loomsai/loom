"""Erasure statements of the tables derived from one item by the link and facet
derivation (docs/architecture/links.md#erasure): its links to other items and entities
(`loom.item_links`, with both ends of each in `loom.item_link_ends`), the aliases it
asserts (`loom.address_aliases`, keyed by owner in `loom.address_alias_owners`), its facet
values (`loom.document_facets`, keyed by item in `loom.document_facet_items`), the record
of what was derived from it (`loom.item_derivations`) and its extractor audit samples
(`loom.link_audit_labels`).

A namespace's rows go with it. A user's rows go by whole key: every version of a row
shares its key, so deleting only the versions the user wrote would let FINAL serve an
older one again. A user's rows are those the user wrote, those naming the user's person
entity (a link end, an alias, a person facet value, an audit sample's end) and the
`person:` assertions the user made, whoever owns them. A materialized view carries no
delete, so each step deletes both tables of a pair, the owner-keyed one last
(`loom.item_links`, `loom.address_alias_owners`, `loom.document_facet_items`), from one
key list read from both: a run that stopped between the two leaves rows in the table
the reads by owner find (the held addresses, the purge below a floor), and its retry
finds them too. A held owner keeps its rows (the `owner_doc` and `doc` hold filters);
another item's rows that name an erased address stay, since that item's own text states
them.

The user predicates are the census's too (`server/erasure/store/census.py`), so the two
never drift.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from server.core.ch import sequential_reads
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_counted, delete_scoped, doc_filter_sql
from server.erasure.store.predicates import NS_EQ, person_ends
from server.knowledge.domain.item_links import (
    ALIAS_KEY,
    ALIAS_OWNERS_TABLE,
    ALIAS_TABLE,
    AUDIT_KEY,
    AUDIT_TABLE,
    DERIVATION_KEY,
    DERIVATION_TABLE,
    END_AS_LINK,
    END_KEY_IN,
    ENDS_TABLE,
    FACET_ITEMS_TABLE,
    FACET_KEY,
    FACET_TABLE,
    LINK_KEY,
    LINK_TABLE,
    TableKey,
    link_ends,
)

# `spellings`: the user's spellings, lower-cased (`folded_spellings`); `user_id` keeps the
# case the token gave it. The `IN` form is the one the `user_bloom` indexes serve.
SPELLED: Final = "lowerUTF8(user_id) IN {spellings:Array(String)}"
# A `person:` assertion the user made, under any of their principals (`person_ends`).
ASSERTED: Final = "asserter IN {person_asserters:Array(String)}"
_PERSON_KEYS: Final = "{person_keys:Array(UInt64)}"
_PERSON_ADDRESSES: Final = "{person_addresses:Array(String)}"
LINK_USER: Final = (
    f"({SPELLED} OR from_key IN {_PERSON_KEYS} OR to_key IN {_PERSON_KEYS} OR {ASSERTED})"
)
# LINK_USER read off an end row, whose two keys are the link's two ends.
END_USER: Final = (
    f"({SPELLED} OR end_key IN {_PERSON_KEYS} OR other_key IN {_PERSON_KEYS} OR {ASSERTED})"
)
ALIAS_USER: Final = (
    f"({SPELLED} OR alias_key IN {_PERSON_KEYS} OR canonical_address IN {_PERSON_ADDRESSES})"
)
FACET_USER: Final = f"({SPELLED} OR (value_type = 'person' AND value IN {_PERSON_ADDRESSES}))"
LABEL_USER: Final = (
    f"({SPELLED} OR from_address IN {_PERSON_ADDRESSES} OR to_address IN {_PERSON_ADDRESSES})"
)
# An audit sample's namespace is its source's; the item it samples is `owner_namespace`'s.
LABEL_NS: Final = "(namespace = {ns:String} OR owner_namespace = {ns:String})"

_LINK_KEY_IN: Final = f"{LINK_KEY.sql} IN {{keys:{LINK_KEY.array_type}}}"
# The same key read off an end row, whose two key columns prune the read.
_ENDS_OF_KEYS: Final = f"{END_KEY_IN} AND {END_AS_LINK} IN {{keys:{LINK_KEY.array_type}}}"


async def delete_links_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Every link, end row and alias of the namespace (or namespaces), each owner-keyed
    table after the table holding its rows in another order."""
    n = 0
    for table in (ENDS_TABLE, LINK_TABLE, ALIAS_TABLE, ALIAS_OWNERS_TABLE):
        n += await delete_scoped(table, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)
    return n


async def delete_facets_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Every facet value and derivation record of the namespace (or namespaces), the
    values keyed by item after those keyed by field."""
    n = 0
    for table in (FACET_TABLE, FACET_ITEMS_TABLE, DERIVATION_TABLE):
        n += await delete_scoped(table, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)
    return n


async def delete_audits_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Every audit sample of the namespace's sources, and of its items."""
    return await delete_scoped(
        AUDIT_TABLE, org=org, scope_where=LABEL_NS, params={"ns": namespace}, ch=ch
    )


def _user_params(org: str, spellings: Sequence[str]) -> dict[str, Any]:
    return {"org": org, "spellings": list(spellings), **person_ends(org, spellings)}


async def delete_links_by_user(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The links, end rows and aliases the user wrote, those with an end at the user's
    person entity and the `person:` assertions the user made, whoever owns them, by whole
    key under every spelling of the user (`spellings`, lower-cased). A held owner keeps
    its rows."""
    ch = ch or _default_client()
    params = _user_params(org, spellings)
    kept, kept_params = doc_filter_sql(LINK_TABLE)
    params |= kept_params
    with sequential_reads():
        found = await ch.query_all(
            f"SELECT DISTINCT {LINK_KEY.sql} AS k FROM {LINK_TABLE} "
            f"WHERE org = {{org:String}} AND {LINK_USER}{kept}",
            params,
        )
        # The user's end rows whose link row is already gone. A stopped run leaves link
        # rows, since each chunk deletes the ends first, and the read above finds them.
        found += await ch.query_all(
            f"SELECT DISTINCT {END_AS_LINK} AS k FROM {ENDS_TABLE} "
            f"WHERE org = {{org:String}} AND {END_USER}{kept}",
            params,
        )
    keys = sorted({LINK_KEY.typed(r["k"]) for r in found})
    n = 0
    for part in chunks(keys):
        keyed = params | {"keys": part, "ends": link_ends(part)}
        n += await delete_counted(
            ch, ENDS_TABLE, f"org = {{org:String}} AND {_ENDS_OF_KEYS}{kept}", keyed
        )
        n += await delete_counted(
            ch, LINK_TABLE, f"org = {{org:String}} AND {_LINK_KEY_IN}{kept}", keyed
        )
    # address_alias_owners holds the same rows keyed by owner: one key list deletes both.
    return n + await delete_whole_keys(
        ch,
        (ALIAS_TABLE, ALIAS_OWNERS_TABLE),
        ALIAS_KEY,
        ALIAS_USER,
        params,
        kept=doc_filter_sql(ALIAS_TABLE),
    )


async def delete_facets_by_user(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The facet values the user wrote and the person values naming the user, and the
    derivation records the user wrote, by whole key. A held item keeps its rows."""
    ch = ch or _default_client()
    params = _user_params(org, spellings)
    n = await delete_whole_keys(
        ch,
        (FACET_TABLE, FACET_ITEMS_TABLE),
        FACET_KEY,
        FACET_USER,
        params,
        kept=doc_filter_sql(FACET_TABLE),
    )
    return n + await delete_whole_keys(
        ch,
        (DERIVATION_TABLE,),
        DERIVATION_KEY,
        SPELLED,
        params,
        kept=doc_filter_sql(DERIVATION_TABLE),
    )


async def delete_audits_by_user(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The audit samples the user labelled and those with an end at the user's person
    entity, by whole key. A sample is no document a hold keeps: the filter binds nothing
    but under a release's `include`, which leaves the table alone."""
    ch = ch or _default_client()
    return await delete_whole_keys(
        ch,
        (AUDIT_TABLE,),
        AUDIT_KEY,
        LABEL_USER,
        _user_params(org, spellings),
        kept=doc_filter_sql(AUDIT_TABLE),
    )


async def delete_whole_keys(
    ch: _CHClient,
    tables: Sequence[str],
    key: TableKey,
    user_where: str,
    params: dict[str, Any],
    *,
    kept: tuple[str, dict[str, Any]],
) -> int:
    """Delete every row of each key a row of `tables` matching `user_where` holds: the
    keys read from every table (a run that stopped between two deletes left rows in a
    later one), then deleted from each table in the order given, the owner-keyed table
    last. `kept` is the hold filter's `(fragment, parameters)` (`doc_filter_sql`),
    ANDed into every read and delete; `("", {})` binds none. The tables of one call share
    one hold kind and its column. The rows deleted."""
    frag, kept_params = kept
    params = params | kept_params
    found: list[dict[str, Any]] = []
    with sequential_reads():
        for table in tables:
            found += await ch.query_all(
                f"SELECT DISTINCT {key.sql} AS k FROM {table} "
                f"WHERE org = {{org:String}} AND {user_where}{frag}",
                params,
            )
    keys = sorted({key.typed(r["k"]) for r in found})
    where = f"org = {{org:String}} AND {key.sql} IN {{keys:{key.array_type}}}{frag}"
    n = 0
    for part in chunks(keys):
        for table in tables:
            n += await delete_counted(ch, table, where, params | {"keys": part})
    return n
