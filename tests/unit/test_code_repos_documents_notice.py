"""`code.repos` serves, in a readable repository's `documents` block, the id its
documents' addresses carry, whether the caller can turn its Markdown files into
documents, and the person's text on doing so: the notice while they are off, worded for
a caller who can or for anyone else, none once they are on or when the files would have
no address, and what turning them on does in both cases. A check of the caller that
cannot run says no and notes it. Where the documents are names a collection, and counts
its documents, only to a caller who reads it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import authz
from server.code.app import repos
from server.code.domain.index import repo_documents
from server.code.domain.index.repo_documents import Brought
from server.core.errors import BackendUnavailableError, IdentityIncompleteError
from server.knowledge.domain import mark_notes
from server.observability import degradations

COL = "col-handbook"


def _state(
    *, enabled: bool, collection: str = "", was: Brought | None = None
) -> dict[str, dict[str, str]]:
    options = repo_documents.Options(enabled=enabled, collection=collection)
    state = {repo_documents.STATE_KEY: {"value": "", "detail": options.detail()}}
    if was is not None:
        state[repo_documents.HEAD_KEY] = {"value": was.head, "detail": was.detail()}
    return state


def _block(state: Any, *, repo_id: str = "r1", can_enable: bool = True, reads: bool = True) -> Any:
    async def reading(_collection: tuple[str, str]) -> bool:
        return reads

    return asyncio.run(
        repos._documents(
            ("o", "widgets"), state, repo_id=repo_id, can_enable=can_enable, reads=reading
        )
    )


def test_off_serves_the_notice_for_an_admin_and_for_a_reader() -> None:
    admin = _block(_state(enabled=False))
    reader = _block(_state(enabled=False), can_enable=False)
    assert admin is not None and reader is not None
    assert (admin.repo_id, admin.can_enable, reader.can_enable) == ("r1", True, False)
    assert admin.notice == mark_notes.documents_off_notice("widgets", can_enable=True)
    assert reader.notice == mark_notes.documents_off_notice("widgets", can_enable=False)
    assert admin.enable_effects == reader.enable_effects
    assert admin.enable_effects == mark_notes.documents_enable_effects("widgets")


def test_on_serves_no_notice_and_still_the_effects() -> None:
    on = _block(_state(enabled=True))
    assert on is not None and on.enabled
    assert (on.notice, on.enable_effects) == ("", mark_notes.documents_enable_effects("widgets"))


def test_a_repository_whose_files_have_no_address_gets_no_notice() -> None:
    """`code.repo.set_documents` refuses it, so nothing offers to turn it on."""
    off = _block(_state(enabled=False), repo_id="")
    assert off is not None and not off.enabled
    assert (off.notice, off.repo_id) == ("", "")


def test_a_caller_who_does_not_read_the_trunk_gets_no_block() -> None:
    assert _block(None) is None


def test_the_block_names_the_collection_that_holds_the_documents() -> None:
    """Fails when the block names the trunk for documents a pass wrote into a collection,
    or names no target before the first pass there."""
    there = Brought(head="abc", count=4, digest="d", repo_id="r1", namespace=COL, dated=True)
    block = _block(_state(enabled=True, collection=COL, was=there))
    assert (block.namespace, block.collection, block.count, block.leaving) == (COL, COL, 4, False)
    before = _block(_state(enabled=True, collection=COL, was=Brought(count=2, repo_id="r1")))
    assert (before.namespace, before.collection, before.count) == ("widgets", COL, 2)


def test_documents_still_in_a_collection_the_option_left_are_leaving() -> None:
    """Fails when documents a pass wrote into a collection read as settled once the option
    is off or names another target, or while the head row lists a collection to leave."""
    there = Brought(head="abc", count=4, repo_id="r1", namespace=COL, dated=True)
    assert _block(_state(enabled=False, collection=COL, was=there)).leaving
    assert _block(_state(enabled=True, was=there)).leaving
    listed = Brought(head="abc", repo_id="r1", leaving=((COL, "r1"),))
    assert _block(_state(enabled=True, was=listed)).leaving
    assert not _block(_state(enabled=False, was=Brought(repo_id="r1"))).leaving


def test_a_caller_who_cannot_read_the_collection_learns_neither_its_name_nor_its_count() -> None:
    """Fails when a reader of the repository who cannot read the collection is told its
    name, where the documents are, or how many there are, or when a maintainer, who sets
    the option that names it, is not."""
    there = Brought(head="abc", count=4, repo_id="r1", namespace=COL, dated=True)
    state = _state(enabled=True, collection=COL, was=there)
    block = _block(state, can_enable=False, reads=False)
    assert (block.namespace, block.collection, block.count) == ("", "", 0)
    assert COL not in block.enable_effects
    kept = _block(state, can_enable=True, reads=False)
    assert (kept.namespace, kept.collection, kept.count) == (COL, COL, 4)


def test_what_turning_them_on_does_names_the_collections_readers() -> None:
    """Fails when the text a person consents to before turning the documents on says they
    reach the repository's readers while the option writes them into a collection, or
    names the collection to a person the block does not name it to."""
    state = _state(enabled=False, collection=COL)
    maintainer = _block(state, can_enable=True, reads=False)
    reader = _block(state, can_enable=False, reads=True)
    for told in (maintainer, reader):
        assert told.enable_effects == mark_notes.documents_enable_effects("widgets", collection=COL)
    untold = _block(state, can_enable=False, reads=False)
    unnamed = mark_notes.documents_enable_effects("widgets", collection=COL, named=False)
    assert untold.enable_effects == unnamed
    assert untold.notice == mark_notes.documents_off_notice(
        "widgets", can_enable=False, collection=COL, named=False
    )


def test_a_collection_that_takes_no_documents_is_said() -> None:
    gone = Brought(
        head="abc", repo_id="r1", namespace=COL, unavailable=repo_documents.COLLECTION_UNAVAILABLE
    )
    block = _block(_state(enabled=True, collection=COL, was=gone), can_enable=False, reads=False)
    assert block.unavailable == "collection_unavailable" and block.collection == ""


def test_each_collection_is_checked_once_a_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the listing asks the caller's reach of one collection once per
    repository, or reads an unverifiable check as a yes."""
    asked: list[tuple[str, str]] = []

    async def reach(org: str, namespace: str, role: Any) -> bool | None:
        asked.append((org, namespace))
        return None if namespace == "col-unread" else True

    monkeypatch.setattr(authz, "row_reach", reach)

    async def ask() -> list[bool]:
        reads = repos._collection_checks()
        return [await reads(("o", ns)) for ns in (COL, COL, "col-unread", "col-unread")]

    assert asyncio.run(ask()) == [True, True, False, False]
    assert asked == [("o", COL), ("o", "col-unread")]


@pytest.mark.parametrize(
    ("refusal", "noted"),
    [
        (PermissionError("admin required"), False),
        (IdentityIncompleteError("scoped token needs org and namespace"), False),
        (BackendUnavailableError("cannot read the platform admins"), True),
    ],
)
def test_a_check_that_cannot_run_says_no_and_notes_it(
    monkeypatch: pytest.MonkeyPatch, refusal: Exception, noted: bool
) -> None:
    async def check(*a: Any, **k: Any) -> None:
        raise refusal

    monkeypatch.setattr(authz, "check_authorized", check)

    async def ask() -> tuple[bool, list[str]]:
        degradations.begin()
        state = repos._DirectoryState({}, {}, {}, {}, set())
        can = await repos._can_set_documents(object(), state, ("o", "widgets"))
        return can, degradations.current()

    can, notes = asyncio.run(ask())
    assert can is False
    unread = "BACKEND_UNAVAILABLE: cannot read the platform admins"
    assert notes == ([f"identity: documents_enable_unchecked ({unread})"] if noted else [])
