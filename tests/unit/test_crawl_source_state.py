"""Real source row construction and complete multi-person union contracts."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.knowledge.domain.source_crawl import (
    Expansion,
    Options,
    Person,
    Union,
    UnionTooLarge,
    crawl_access,
)
from server.knowledge.domain.sources import KnowledgeSource, mirror_synced
from server.knowledge.store import sources


def _options() -> dict[str, Any]:
    return {
        "directory_subject": "directory@example.com",
        "subjects": [{"type": "group", "email": "team@example.com"}],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"directory_subject": "person@example.com\n"},
        {"subjects": []},
        {"subjects": [{"type": "customer", "email": "all@example.com"}]},
        {"subjects": [{"type": "person", "email": "person@example.com", "id": "guessed"}]},
        {"subjects": [{"type": "person", "email": "person@example.com"}] * 2},
        {"query": "all users"},
    ],
)
def test_crawl_options_refuse_untyped_or_ambiguous_admission(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Options.parse(_options() | change)


@pytest.mark.asyncio
async def test_real_source_row_roundtrip_keeps_separate_crawl_authority_and_never_serves_it() -> (
    None
):
    written: list[dict[str, Any]] = []

    class Store:
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            assert table == sources.TABLE
            written.extend(rows)

    source = KnowledgeSource(
        org="org",
        namespace="team",
        name="meeting-notes",
        kind="gdrive",
        source_id="a8895a80-d41c-4515-8c89-57fc1f7b4994",
        config={"include": ["docs"]},
        credential_mode="crawl",
        access="mirrored",
        items=[{"type": "file", "id": "file-identifier"}],
        crawl_options=_options(),
        registrant_subject="canonical-admin",
        approval_enc="sealed-approval",
        crawl_generation="registration-generation",
        crawl_customer_id="verified-workspace",
        crawl_credential_hash="a" * 64,
        secret_enc="sealed-delegated-key",
        created_by="audit-principal",
    )
    await sources.insert_source(source, ch=Store())
    (row,) = written
    assert (
        row["kind"] == row["credential_enc"] == row["owner_subject"] == row["connection_id"] == ""
    )
    assert json.loads(row["options_json"]) == _options()
    restored = sources._source(row)
    assert dataclasses.replace(restored, created_at=None, updated_at=None) == source
    assert mirror_synced(restored)  # Crawl writes remain confined to the checked mirror.
    assert restored.registrant_subject != restored.created_by


def _people() -> tuple[Person, Person]:
    return Person("customer", "one", "one@example.com", ()), Person(
        "customer", "two", "two@example.com", ()
    )


def _file(**changes: Any) -> dict[str, Any]:
    return {
        "id": "file",
        "modifiedTime": "2025-01-02T00:00:00.000Z",
        "mimeType": "text/plain",
        **changes,
    }


def test_a_file_reached_only_through_a_group_names_its_group_not_its_presenter() -> None:
    # Only the group's membership row admits its members, and only a selected group has
    # one: the presenter who listed the file is not added for it.
    one, _ = _people()
    shared = _file(
        permissions=[{"type": "group", "role": "reader", "emailAddress": "eng@example.com"}]
    )
    access = crawl_access(one, shared)
    assert access.groups == ("eng@example.com",) and access.emails == ()


def test_one_person_absence_cannot_retire_another_persons_file() -> None:
    one, two = _people()
    union = Union(Expansion("customer", (one, two), ()), 100)
    union.add(one, [_file(owners=[{"me": True, "emailAddress": one.email}])])
    with pytest.raises(ValueError, match="incomplete"):
        union.complete()
    union.add(two, [])
    (file,) = union.complete()
    assert (file.id, file.access.emails, file.presenters) == ("file", (one.email,), (one.id,))
    assert file.access.owner == ""


def test_complete_union_uses_explicit_permissions_not_link_only_listing_as_person() -> None:
    one, two = _people()
    union = Union(Expansion("customer", (one, two), ()), 100)
    union.add(
        one,
        [
            _file(
                permissions=[
                    {"type": "user", "role": "reader", "emailAddress": one.email},
                    {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
                ]
            )
        ],
    )
    union.add(two, [_file(permissions=[])])
    (file,) = union.complete()
    assert file.presenters == (one.id, two.id)
    assert file.access.emails == (one.email,)
    assert not file.access.anyone and not file.access.owner


def _shared(person: Person, **change: Any) -> dict[str, Any]:
    return _file(
        permissions=[{"type": "user", "role": "reader", "emailAddress": person.email}], **change
    )


@pytest.mark.parametrize("newer_first", [False, True])
def test_an_edit_during_the_union_keeps_only_the_newest_revision_and_its_access(
    newer_first: bool,
) -> None:
    one, two = _people()
    union = Union(Expansion("customer", (one, two), ()), 100)
    edited = "2025-01-02T00:00:05.000Z"
    older, newer = (one, _shared(one)), (two, _shared(two, modifiedTime=edited))
    for person, listed in (newer, older) if newer_first else (older, newer):
        union.add(person, [listed])
    (file,) = union.complete()
    # The older observation's ACL never rides with the newer revision's text.
    assert (file.metadata["modifiedTime"], file.presenters) == (edited, (two.id,))
    assert file.access.emails == (two.email,)


def test_union_refuses_two_differing_observations_of_one_revision() -> None:
    one, two = _people()
    union = Union(Expansion("customer", (one, two), ()), 100)
    union.add(one, [_file(permissions=[])])
    with pytest.raises(ValueError, match="changed"):
        union.add(two, [_file(permissions=[], name="renamed")])
    with pytest.raises(ValueError, match="incomplete"):
        union.complete()


def test_a_person_listed_twice_is_refused() -> None:
    one, two = _people()
    union = Union(Expansion("customer", (one, two), ()), 100)
    union.add(one, [_file()])
    with pytest.raises(ValueError, match="incomplete or changed"):
        union.add(one, [_file()])


def test_global_file_bound_applies_to_the_union_not_each_person_separately() -> None:
    one, two = _people()
    union = Union(Expansion("customer", (one, two), ()), 1)
    union.add(one, [_file(id="first")])
    with pytest.raises(UnionTooLarge, match="file bound"):
        union.add(two, [_file(id="second")])
    with pytest.raises(ValueError, match="incomplete"):
        union.complete()


def test_a_crawl_row_an_older_build_wrote_maps_with_no_options() -> None:
    # A build without crawl options writes the column's default, '{}', when it retires a
    # crawl source; the row still maps, and crawl authority refuses it.
    row = {
        "org": "team",
        "namespace": "shared-space",
        "name": "workspace",
        "credential_mode": "crawl",
        "options_json": "{}",
        "active": 0,
        "pending_delete": 1,
    }
    assert sources._source(row).crawl_options == {}


@pytest.mark.parametrize("limit", [2, None])
async def test_a_bounded_listing_left_with_pages_is_not_whole(
    monkeypatch: Any, limit: int | None
) -> None:
    from server.clients import gdrive
    from server.knowledge.app import source_gdrive_items

    pages = [
        {"files": [{"id": "a"}, {"id": "a"}, {"id": "b"}], "nextPageToken": "next"},
        {"files": [{"id": "c"}]},
    ]

    async def get(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return pages.pop(0)

    monkeypatch.setattr(gdrive, "bearer_get", get)
    folder = [{"type": "folder", "id": "1AbCdEfGhIjKlMnOp"}]
    # Three raw rows pass a bound of two though only two files are unique; a page is
    # left. Without a bound every page is read and the listing is whole.
    listing = await source_gdrive_items.list_items("token", folder, ["docs"], pace_s=0, limit=limit)
    assert listing.whole is (limit is None)
    assert {f["id"] for f in listing.files} == ({"a", "b"} if limit else {"a", "b", "c"})


async def test_a_retired_crawl_row_without_options_can_be_written_again() -> None:
    written: list[dict[str, Any]] = []

    class Store:
        async def insert(self, _table: str, rows: list[dict[str, Any]]) -> None:
            written.extend(rows)

    retired = KnowledgeSource(
        "team",
        "shared-space",
        "workspace",
        "gdrive",
        "source",
        credential_mode="crawl",
        active=False,
    )
    await sources.insert_source(retired, ch=Store())
    assert written[0]["options_json"] == "{}"


async def test_a_bounded_listing_left_with_folders_is_not_whole(monkeypatch: Any) -> None:
    from server.clients import gdrive
    from server.knowledge.app import source_gdrive_items

    queries: list[str] = []

    async def get(*_args: Any, params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        queries.append(params["q"])
        return {"files": [{"id": "a"}, {"id": "a"}, {"id": "b"}]}

    monkeypatch.setattr(gdrive, "bearer_get", get)
    folders = [
        {"type": "folder", "id": f"1AbCdEfGhIjKlMn{n:03d}"} for n in range(gdrive.MAX_PARENTS + 1)
    ]
    # The first chunk's raw rows pass the bound: the next chunk of folders is never asked.
    listing = await source_gdrive_items.list_items("token", folders, ["docs"], pace_s=0, limit=2)
    assert len(queries) == 1 and listing.whole is False
