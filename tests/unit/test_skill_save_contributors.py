"""A saved revision records everyone behind its unpublished text.

`contributors` holds each saver's subject and the principal that created its token,
carried from the revision a save replaces while that text was never published. A
reviewer may be none of them. These tests fail when a second writer's save drops the
first author, or when a draft saved over a published revision carries more than its
saver.
"""

from __future__ import annotations

import pytest

from server.identity.app.skill_save import handle_skill_save
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
BOB = principal("writer", subject="bob@example.com", service_account=False)
# A token Alice minted for a job: its subject is the job's, its creator is Alice.
JOB = principal("writer", subject="sa:nightly", creator="alice@example.com")


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


async def _save(store: Skills, auth: object, body: str) -> list[str]:
    latest = max((r["revision"] for r in store.rows if r["act"] == "save"), default=0)
    with acting_as(auth):  # type: ignore[arg-type]
        out = await handle_skill_save(save_input(folder(body=body), latest))
    assert out.written, out
    return list(store.rows[-1]["contributors"])


async def test_a_second_writers_save_keeps_the_first_author(store: Skills) -> None:
    assert await _save(store, ALICE, "one") == ["alice@example.com"]
    assert await _save(store, BOB, "two") == ["alice@example.com", "bob@example.com"]
    # Alice saving again adds nobody and drops nobody.
    assert await _save(store, ALICE, "three") == ["alice@example.com", "bob@example.com"]


async def test_a_token_counts_as_its_subject_and_the_principal_that_created_it(
    store: Skills,
) -> None:
    assert await _save(store, JOB, "one") == ["sa:nightly", "alice@example.com"]
    assert await _save(store, BOB, "two") == ["sa:nightly", "alice@example.com", "bob@example.com"]


async def test_a_rejected_revisions_authors_are_carried(store: Skills) -> None:
    """A rejected revision's text was never published: whoever builds on it is saving
    part of text its author wrote."""
    await _save(store, ALICE, "one")
    store.add("deploy-notes", 2, "reject", 1, store.rows[0]["content_sha256"])
    assert await _save(store, BOB, "two") == ["alice@example.com", "bob@example.com"]


@pytest.mark.parametrize("then", [(), ("archive",)], ids=["published", "withdrawn"])
async def test_a_draft_saved_over_a_published_revision_carries_only_its_saver(
    store: Skills, then: tuple[str, ...]
) -> None:
    """Rows a later build writes: revision 1 was published, and in one case the skill
    was archived after. Its text was reviewed, so the next draft starts a new set."""
    await _save(store, ALICE, "one")
    sha = store.rows[0]["content_sha256"]
    store.add("deploy-notes", 2, "publish", 1, sha)
    for seq, act in enumerate(then, start=3):
        store.add("deploy-notes", seq, act, 1, sha)
    assert await _save(store, BOB, "two") == ["bob@example.com"]
    # The draft over it is unpublished text again: the next saver joins Bob.
    assert await _save(store, ALICE, "three") == ["bob@example.com", "alice@example.com"]


async def test_with_sign_in_off_a_row_records_no_author_and_no_contributor(
    store: Skills,
) -> None:
    out = await handle_skill_save(save_input(folder()))
    assert out.written and out.revision_state == "draft"
    [row] = store.rows
    assert (row["actor"], row["contributors"], row["user_id"]) == ("", [], "-")
