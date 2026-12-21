"""Every census table that stores a document's rows takes the legal-hold filter, or says
why not: a census `Substrate` whose table has a `source_uri` or `owner_uri` column is in
`DOC_FILTER_KINDS` or `DOC_FILTER_EXEMPT` (never both), each exemption is such a table,
each filtered table is deleted by a step of `DOCUMENT_STEPS` (the steps `beside_holds`
wraps), and `steps_held.ADDRESS_TABLES`, where a user's held addresses are read, lists
every `doc` table but `loom.chunk_vectors`, plus `loom.chunk_terms` and every `owner_doc`
table (rows held by the item that owns them), less the copies whose rows it reads
through their owner-keyed table. A later census table with either column joins a dict
in the same change."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from server.erasure.app.saga_steps import DOCUMENT_STEPS
from server.erasure.store import census
from server.erasure.store.mutations import DOC_FILTER_EXEMPT, DOC_FILTER_KINDS
from server.erasure.store.steps_held import ADDRESS_TABLES
from tests.unit.schema_ddl import column_names


@dataclass(frozen=True)
class _Sub:
    table: str
    ns_step: str
    user_step: str | None


def _substrates() -> list[_Sub]:
    return [_Sub(s.table, s.ns_step, s.user_step) for s in census._CENSUS]


# The columns naming the document a row is of, or the item that owns it.
_ADDRESS_COLUMNS = ("source_uri", "owner_uri")
# Tables whose rows ADDRESS_TABLES reads through their owner-keyed table, which holds the
# same rows and is deleted after them: their sort keys put an address key or a field
# before the owner, so no read by owner prunes them.
_READ_BY_OWNER = {
    "loom.item_link_ends",  # loom.item_links
    "loom.address_aliases",  # loom.address_alias_owners
    "loom.document_facets",  # loom.document_facet_items
}


def _with_uri(subs: list[_Sub]) -> set[str]:
    return {
        s.table
        for s in subs
        if any(c in column_names(s.table.removeprefix("loom.")) for c in _ADDRESS_COLUMNS)
    }


def _problems(
    subs: list[_Sub],
    uri_tables: set[str],
    kinds: Mapping[str, str],
    exempt: Mapping[str, str],
    steps: Collection[str],
    addresses: Collection[str],
) -> list[str]:
    out = [f"{t}: in neither dict" for t in sorted(uri_tables - set(kinds) - set(exempt))]
    out += [f"{t}: in both dicts" for t in sorted(set(kinds) & set(exempt))]
    out += [
        f"{t}: exempt but no census table with an address column"
        for t in exempt
        if t not in uri_tables
    ]
    for s in subs:
        if s.table not in kinds:
            continue
        for step in (s.ns_step, s.user_step):
            if step and step not in steps:
                out.append(f"{s.table}: step {step} is not a document step")
    want = {t for t, k in kinds.items() if k in ("doc", "owner_doc")}
    want -= {"loom.chunk_vectors", *_READ_BY_OWNER}
    want |= {"loom.chunk_terms"}
    if set(addresses) != want:
        out.append(f"ADDRESS_TABLES differs: {sorted(set(addresses) ^ want)}")
    return out


def test_every_document_table_of_the_census_takes_the_filter_or_says_why_not() -> None:
    subs = _substrates()
    assert (
        _problems(
            subs,
            _with_uri(subs),
            DOC_FILTER_KINDS,
            DOC_FILTER_EXEMPT,
            DOCUMENT_STEPS,
            ADDRESS_TABLES,
        )
        == []
    )
    assert all(reason for reason in DOC_FILTER_EXEMPT.values())


def test_a_new_document_table_in_neither_dict_fails() -> None:
    subs = [*_substrates(), _Sub("loom.meeting_notes", "documents.tombstone", None)]
    uri = _with_uri(_substrates()) | {"loom.meeting_notes"}
    problems = _problems(
        subs, uri, DOC_FILTER_KINDS, DOC_FILTER_EXEMPT, DOCUMENT_STEPS, ADDRESS_TABLES
    )
    assert problems == ["loom.meeting_notes: in neither dict"]


def test_a_document_step_dropped_from_document_steps_fails() -> None:
    subs = _substrates()
    steps = DOCUMENT_STEPS - {"discussion_turns.delete", "discussion_turns.delete_by_user"}
    problems = _problems(
        subs, _with_uri(subs), DOC_FILTER_KINDS, DOC_FILTER_EXEMPT, steps, ADDRESS_TABLES
    )
    assert problems and all("loom.discussion_turns" in p for p in problems)


def test_a_doc_table_missing_from_the_address_tables_fails() -> None:
    subs = _substrates()
    kinds = {**DOC_FILTER_KINDS, "loom.meeting_notes": "doc"}
    problems = _problems(
        subs, _with_uri(subs), kinds, DOC_FILTER_EXEMPT, DOCUMENT_STEPS, ADDRESS_TABLES
    )
    assert problems == ["ADDRESS_TABLES differs: ['loom.meeting_notes']"]


def test_an_owner_doc_table_missing_from_the_address_tables_fails() -> None:
    subs = _substrates()
    kinds = {**DOC_FILTER_KINDS, "loom.item_notes": "owner_doc"}
    problems = _problems(
        subs, _with_uri(subs), kinds, DOC_FILTER_EXEMPT, DOCUMENT_STEPS, ADDRESS_TABLES
    )
    assert problems == ["ADDRESS_TABLES differs: ['loom.item_notes']"]


def test_a_table_in_both_dicts_and_a_stale_exemption_fail() -> None:
    subs = _substrates()
    exempt = {**DOC_FILTER_EXEMPT, "loom.documents": "x", "loom.memory": "y"}
    problems = _problems(
        subs, _with_uri(subs), DOC_FILTER_KINDS, exempt, DOCUMENT_STEPS, ADDRESS_TABLES
    )
    assert "loom.documents: in both dicts" in problems
    assert "loom.memory: exempt but no census table with an address column" in problems


def test_an_owner_uri_table_in_neither_dict_fails() -> None:
    exempt = {t: why for t, why in DOC_FILTER_EXEMPT.items() if t != "loom.link_audit_labels"}
    subs = _substrates()
    problems = _problems(
        subs, _with_uri(subs), DOC_FILTER_KINDS, exempt, DOCUMENT_STEPS, ADDRESS_TABLES
    )
    assert problems == ["loom.link_audit_labels: in neither dict"]
