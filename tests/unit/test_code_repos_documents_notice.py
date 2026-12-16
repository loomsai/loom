"""`code.repos` serves, in a readable repository's `documents` block, the id its
documents' addresses carry, whether the caller can turn its Markdown files into
documents, and the person's text on doing so: the notice while they are off, worded for
a caller who can or for anyone else, none once they are on or when the files would have
no address, and what turning them on does in both cases. A check of the caller that
cannot run says no and notes it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import authz
from server.code.app import repos
from server.code.domain.index import repo_documents
from server.core.errors import BackendUnavailableError, IdentityIncompleteError
from server.knowledge.domain import mark_notes
from server.observability import degradations


def _state(*, enabled: bool) -> dict[str, dict[str, str]]:
    options = repo_documents.Options(enabled=enabled)
    return {repo_documents.STATE_KEY: {"value": "", "detail": options.detail()}}


def test_off_serves_the_notice_for_an_admin_and_for_a_reader() -> None:
    admin = repos._documents("widgets", _state(enabled=False), repo_id="r1", can_enable=True)
    reader = repos._documents("widgets", _state(enabled=False), repo_id="r1", can_enable=False)
    assert admin is not None and reader is not None
    assert (admin.repo_id, admin.can_enable, reader.can_enable) == ("r1", True, False)
    assert admin.notice == mark_notes.documents_off_notice("widgets", can_enable=True)
    assert reader.notice == mark_notes.documents_off_notice("widgets", can_enable=False)
    assert admin.enable_effects == reader.enable_effects
    assert admin.enable_effects == mark_notes.documents_enable_effects("widgets")


def test_on_serves_no_notice_and_still_the_effects() -> None:
    on = repos._documents("widgets", _state(enabled=True), repo_id="r1", can_enable=True)
    assert on is not None and on.enabled
    assert (on.notice, on.enable_effects) == ("", mark_notes.documents_enable_effects("widgets"))


def test_a_repository_whose_files_have_no_address_gets_no_notice() -> None:
    """`code.repo.set_documents` refuses it, so nothing offers to turn it on."""
    off = repos._documents("widgets", _state(enabled=False), repo_id="", can_enable=True)
    assert off is not None and not off.enabled
    assert (off.notice, off.repo_id) == ("", "")


def test_a_caller_who_does_not_read_the_trunk_gets_no_block() -> None:
    assert repos._documents("widgets", None, repo_id="r1", can_enable=True) is None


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
