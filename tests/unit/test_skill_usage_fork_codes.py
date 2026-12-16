"""`skill.usage` tells a fork's namespace when the skill it was forked from serves
another revision or none.

The handler runs over the in-memory skills of `tests/unit/skill_store.py`, which keeps
what the read of the rows' `origin` and the read of the originals were asked. A fork is
made by `skill.fork` where the test is about one fork, and by its stored rows where it
is about many. Each test says in its docstring which defect fails it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.identity.api.models_skills import SkillGetInput, SkillUsageInput
from server.identity.app import skill_save, skill_usage
from server.identity.app.skill_fork import handle_skill_fork
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_get
from server.identity.domain import skill_usage as usage
from server.identity.domain.skill_state import NEVER_DECIDE, VOIDING
from server.identity.store import skills as repo
from server.settings import settings
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import ORIGINAL, Skills, folder, fork_input, save_input

BOTH = (NAMESPACE, ORIGINAL)
WRITER = principal("writer", subject="alice@example.com", service_account=False, namespaces=BOTH)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False, namespaces=BOTH)
# An administrator of the fork's namespace with no role on the original's.
ADMIN_HERE = principal("admin", subject="bob@example.com", service_account=False)
NAME = "deploy-notes"
NOW = datetime(2030, 1, 2)
CHANGED, GONE = usage.FORK_ORIGINAL_CHANGED, usage.FORK_ORIGINAL_GONE
CHANGED_SENTENCE = "The skill this one was forked from now serves another revision."
GONE_SENTENCE = "The skill this one was forked from is no longer published."
UNREADABLE_SENTENCE = (
    "Forks whose original is in a namespace this token cannot read are not compared with it: "
)
V1, V2, V3 = (folder(body=f"Roll back with tag {n}.") for n in (1, 2, 3))


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    monkeypatch.setattr(skill_usage, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(skill_save, "naive_utc_now_seconds", lambda: NOW)
    monkeypatch.setattr(settings, "retention_agent_events_days", 0)
    return skill_store.install(monkeypatch)


def _publish(store: Skills, name: str = NAME, namespace: str = NAMESPACE) -> None:
    """A `publish` row for the latest saved revision of a skill."""
    rows = [r for r in store.rows if (r["namespace"], r["name"]) == (namespace, name)]
    saved = max((r for r in rows if r["act"] == "save"), key=lambda r: r["seq"])
    seq = max(r["seq"] for r in rows) + 1
    sha = saved["content_sha256"]
    store.add(name, seq, "publish", saved["revision"], sha, namespace=namespace)


async def _fork(store: Skills, expected_revision: int = 0, *, publish: bool = True) -> None:
    with acting_as(WRITER):
        out = await handle_skill_fork(fork_input(NAME, expected_revision))
    assert out.written, out
    if publish:
        _publish(store)


async def _save(store: Skills, files: Any, expected_revision: int, **fields: Any) -> None:
    """A save of the fork's namespace, published."""
    with acting_as(WRITER):
        out = await handle_skill_save(save_input(files, expected_revision, **fields))
    assert out.written, out
    _publish(store)


async def _report(auth: AuthInfo | None = WRITER, **fields: Any) -> dict[str, Any]:
    with acting_as(auth):
        out = await skill_usage.handle_skill_usage(
            SkillUsageInput(org=ORG, namespace=NAMESPACE, **fields)
        )
    return out.model_dump()


async def _stale(auth: AuthInfo | None = WRITER, name: str = NAME) -> list[str]:
    [skill] = [s for s in (await _report(auth))["skills"] if s["name"] == name]
    stale: list[str] = skill["stale"]
    return stale


async def _forked_and_moved_on(store: Skills) -> tuple[str, str]:
    """The original published, forked and the fork published, then the original
    publishes revision 2. The two hashes of the original."""
    first = store.original(V1)
    await _fork(store)
    return first, store.original(V2, revision=2)


def _stored_fork(store: Skills, name: str, namespace: str, sha: str = "f" * 64) -> None:
    """The rows of a published fork of `namespace`'s skill `name`, which serves another
    hash than the one forked."""
    original = {"namespace": namespace, "name": name, "revision": 1, "content_sha256": sha}
    origin = json.dumps({"forked_from": original})
    store.add(name, 1, "save", 1, sha, source_class="imported", origin=origin)
    store.add(name, 2, "publish", 1, sha)
    store.add(name, 1, "save", 1, sha, namespace=namespace)
    store.add(name, 2, "save", 2, "e" * 64, namespace=namespace)
    store.add(name, 3, "publish", 2, "e" * 64, namespace=namespace)


async def test_original_publishing_a_new_revision_marks_the_fork(store: Skills) -> None:
    """Fails when the code or its sentence is absent after the original publishes
    revision 2, is answered before it, is withheld from a reader of both namespaces, or
    a report for one skill reads more than one row and one original."""
    store.original(V1)
    await _fork(store)
    assert await _stale() == []
    store.original(V2, revision=2)

    for auth in (WRITER, VIEWER):
        [skill] = (await _report(auth))["skills"]
        assert skill["stale"] == [CHANGED], auth.subject
        assert skill["statement"].endswith(CHANGED_SENTENCE)
    assert CHANGED_SENTENCE == usage._STALE_SENTENCE[CHANGED]

    store.add("other-notes", 1, "save", 1, "c" * 64)
    [named] = (await _report(name=NAME))["skills"]
    assert named["stale"] == [CHANGED]
    assert store.origins_asked[-1] == [(NAME, 1)]
    assert store.last_asked[-1]["namespaces"] == [ORIGINAL]
    assert store.last_asked[-1]["names"] == [NAME]


async def test_forking_again_and_publishing_clears_the_code(store: Skills) -> None:
    """Fails when a fork of the original's new revision, once published, keeps the
    code."""
    await _forked_and_moved_on(store)
    assert await _stale() == [CHANGED]

    await _fork(store, 1)

    assert await _stale() == []


async def test_a_fork_brought_level_by_a_plain_save_has_no_code(store: Skills) -> None:
    """Fails when the code stays after the fork's namespace saves and publishes the
    original's new text by hand, or when the original serving the forked text again
    does not clear it."""
    first, second = await _forked_and_moved_on(store)
    await _save(store, V2, 1)
    assert await _stale() == []

    # The fork moves on alone, and the original publishes its first text again.
    await _save(store, V3, 2)
    assert await _stale() == [CHANGED]
    store.add(NAME, 5, "publish", 1, first, namespace=ORIGINAL)
    assert first != second and await _stale() == []


async def test_forking_again_after_a_level_save_records_the_new_hash(store: Skills) -> None:
    """Fails when the lineage read after the second fork still names the hash the first
    fork copied: the fork's own edit over it would read as an original that changed."""
    _, second = await _forked_and_moved_on(store)
    await _save(store, V2, 1)
    await _fork(store, 2)
    with acting_as(WRITER):
        got = await handle_skill_get(SkillGetInput(org=ORG, namespace=NAMESPACE, name=NAME))
    assert got.forked_from is not None and got.forked_from.content_sha256 == second

    await _save(store, V3, 3)

    assert await _stale() == []
    # The row read is the second fork's: revision 3, written at `seq` 5.
    assert store.origins_asked[-1] == [(NAME, 5)]


async def test_archived_original_marks_the_fork_gone(store: Skills) -> None:
    """Fails when a fork of an archived skill has no code, the code of a changed
    original, or no sentence."""
    first = store.original(V1)
    await _fork(store)
    store.add(NAME, 3, "archive", 1, first, namespace=ORIGINAL)

    [skill] = (await _report(VIEWER))["skills"]

    assert skill["stale"] == [GONE]
    assert skill["statement"].endswith(GONE_SENTENCE)
    assert GONE_SENTENCE == usage._STALE_SENTENCE[GONE]


async def test_a_deleted_original_marks_the_fork_gone(store: Skills) -> None:
    """Fails when a fork whose original had every revision deleted, or whose rows have
    left the table, is not told the original is gone."""
    await _forked_and_moved_on(store)
    store.add(NAME, 5, "delete", 2, "", namespace=ORIGINAL)
    assert await _stale() == [GONE]

    store.rows = [r for r in store.rows if r["namespace"] != ORIGINAL]
    assert await _stale() == [GONE]


async def test_codes_are_withheld_without_the_viewer_role(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an administrator of the fork's namespace with no role on the
    original's is answered either code, or the originals' read names that namespace;
    and when a server with sign-in off, whose one user reads every namespace, is not."""
    first, _ = await _forked_and_moved_on(store)
    assert await _stale(ADMIN_HERE) == []
    store.add(NAME, 5, "archive", 2, first, namespace=ORIGINAL)
    assert await _stale(ADMIN_HERE) == []
    assert store.last_asked == []
    # The lineage was read: it is the caller's own namespace's row.
    assert store.origins_asked == [[(NAME, 1)], [(NAME, 1)]]

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert await _stale(None) == [GONE]
    assert store.last_asked[-1]["namespaces"] == [ORIGINAL]


async def test_report_counts_forks_the_caller_cannot_compare(store: Skills) -> None:
    """Fails when the report's statement is silent for a caller who cannot read a
    fork's original, names the original's namespace anywhere in the answer, or counts
    a fork for a caller who was compared."""
    await _forked_and_moved_on(store)
    _stored_fork(store, "second-notes", "elsewhere")
    store.add("own-notes", 1, "save", 1, "c" * 64)

    answer = await _report(ADMIN_HERE)

    assert answer["statement"].endswith(f"{UNREADABLE_SENTENCE}2.")
    said = json.dumps(answer, default=str)
    assert ORIGINAL not in said and "elsewhere" not in said
    assert [s["stale"] for s in answer["skills"]] == [[], [], []]
    # A reader of one of the two originals is compared with it and counted the other.
    compared = await _report(WRITER)
    assert compared["statement"].endswith(f"{UNREADABLE_SENTENCE}1.")
    assert {s["name"]: s["stale"] for s in compared["skills"]}[NAME] == [CHANGED]
    everywhere = principal("viewer", namespaces=(*BOTH, "elsewhere"))
    assert "Forks" not in (await _report(everywhere))["statement"]


async def test_more_than_20_original_namespaces_are_counted_not_compared(store: Skills) -> None:
    """Fails when a report of 25 forks from 25 namespaces reads more than 20 of them,
    reads others than those of the first 20 forks by name, answers a code past them, or
    its statement omits the 5."""
    names = [f"notes-{n:02d}" for n in range(25)]
    # The namespaces sort against the forks' names: the cap follows the forks.
    held = {name: f"team-{24 - n:02d}" for n, name in enumerate(names)}
    for name, namespace in held.items():
        _stored_fork(store, name, namespace)
    reader = principal("viewer", namespaces=(NAMESPACE, *held.values()))

    answer = await _report(reader)

    [asked] = store.last_asked
    assert asked["namespaces"] == [held[name] for name in names[:20]]
    assert asked["names"] == names[:20]
    stale = {s["name"]: s["stale"] for s in answer["skills"]}
    assert stale == {name: [CHANGED] if name in names[:20] else [] for name in names}
    assert answer["statement"].endswith(
        "A report compares the forks of at most 20 original namespaces, in the order of "
        "the forks' names; forks not compared for that: 5."
    )
    assert usage.FORK_NAMESPACES_MAX == 20 and "team-" not in answer["statement"]


async def test_lineage_is_that_of_the_served_revision(store: Skills) -> None:
    """Fails when a draft forked again clears the code while the served revision is
    still behind, or the lineage is read from the draft's row."""
    await _forked_and_moved_on(store)
    await _fork(store, 1, publish=False)

    assert await _stale() == [CHANGED]
    # The draft's row is asked for the evidence it names, never for the lineage: a
    # reader below writer, who is told of no draft, asks the served revision's row alone.
    assert store.origins_asked[-1] == [(NAME, 1), (NAME, 3)]
    assert await _stale(VIEWER) == [CHANGED]
    assert store.origins_asked[-1] == [(NAME, 1)]

    _publish(store)
    assert await _stale() == []
    assert store.origins_asked[-1] == [(NAME, 3)]


async def test_a_writer_is_compared_at_the_latest_revision_of_an_unserved_fork(
    store: Skills,
) -> None:
    """Fails when a fork that was never published has no code for a writer of its
    namespace after the original moved on."""
    store.original(V1)
    await _fork(store, publish=False)
    assert await _stale() == []
    store.original(V2, revision=2)

    assert await _stale() == [CHANGED]


async def test_a_reader_below_writer_is_not_compared_on_an_unserved_fork(store: Skills) -> None:
    """Fails when the row of a draft or an original is read for a skill the caller is
    not reported."""
    store.original(V1)
    await _fork(store, publish=False)
    store.original(V2, revision=2)

    answer = await _report(VIEWER)

    assert answer["skills"] == [] and "Forks" not in answer["statement"]
    assert store.origins_asked == [] and store.last_asked == []


async def test_an_import_from_elsewhere_ends_the_fork_codes(store: Skills) -> None:
    """Fails when a later save that declares its text imported, with no fork behind
    it, is still compared with the skill the revision below it was forked from."""
    await _forked_and_moved_on(store)
    assert await _stale() == [CHANGED]

    await _save(store, V3, 1, source_class="imported")

    assert await _stale() == []
    # The nearest import is the new save's row, which names no original to read.
    assert store.origins_asked[-1] == [(NAME, 3)]
    assert len(store.last_asked) == 1


async def test_a_namespace_without_an_import_reads_no_lineage_and_no_original(
    store: Skills,
) -> None:
    """Fails when a namespace that holds no imported save pays the read of an `origin`
    for a lineage, or of an original."""
    store.original(V1)
    store.add("own-notes", 1, "save", 1, "c" * 64)
    store.add("own-notes", 2, "publish", 1, "c" * 64)
    store.add("own-notes", 3, "save", 2, "d" * 64, source_class="derived")

    answer = await _report()

    assert [s["stale"] for s in answer["skills"]] == [[]]
    # The one row a writer's report asks for is the open draft's, for its evidence.
    assert store.origins_asked == [[("own-notes", 3)]] and store.last_asked == []
    # A reader below writer is told of no draft: its report asks for no row.
    assert [s["stale"] for s in (await _report(VIEWER))["skills"]] == [[]]
    assert len(store.origins_asked) == 1 and store.last_asked == []


async def test_an_original_read_without_its_deciding_rows_is_gone_never_an_older_revision(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that raced a publish, and so holds the original's `delete`
    rows alone, is answered as an original that serves another revision, or when the
    handler asks for other rows than the listing's: an older `publish` row would then
    stand in for the one being written."""
    first, _ = await _forked_and_moved_on(store)
    store.add(NAME, 5, "delete", 1, first, namespace=ORIGINAL)
    assert await _stale() == [CHANGED]
    asked: list[tuple[Sequence[str], Sequence[str]]] = []
    whole = store.last_acts_but

    async def racing(
        org: str, namespaces: list[str], skipped: Sequence[str], **named: Any
    ) -> list[dict[str, Any]]:
        asked.append((skipped, named["every"]))
        return [r for r in await whole(org, namespaces, skipped, **named) if r["act"] == "delete"]

    monkeypatch.setattr(repo, "last_acts_but", racing)

    assert await _stale() == [GONE]
    assert asked == [(NEVER_DECIDE, VOIDING)]


def test_fork_code_table() -> None:
    """Fails when an original that serves nothing is not gone, one that serves a third
    hash is not changed, or a fork level with its original, by a save or because the
    original serves the forked text again, has a code."""
    forked, own, other = "a" * 64, "b" * 64, "c" * 64
    assert usage.fork_code(forked, forked, "") == GONE
    assert usage.fork_code(forked, own, "") == GONE
    assert usage.fork_code(forked, forked, other) == CHANGED
    assert usage.fork_code(forked, own, other) == CHANGED
    assert usage.fork_code(forked, own, own) == ""
    assert usage.fork_code(forked, own, forked) == ""
    assert usage.fork_code(forked, forked, forked) == ""
    assert {GONE, CHANGED} == {"fork_original_gone", "fork_original_changed"}


async def test_usage_of_200_forks_runs_two_added_statements(store: Skills) -> None:
    """Fails when the number of statements a report runs grows with the number of
    forks: 200 forks of 20 namespaces are read by one statement for their lineage and
    one for their originals, as two forks are."""
    namespaces = [f"team-{n:02d}" for n in range(20)]
    reader = principal("viewer", namespaces=(NAMESPACE, *namespaces))
    for n in range(2):
        _stored_fork(store, f"notes-{n:03d}", namespaces[n % 20])
    await _report(reader)
    few = (len(store.origins_asked), len(store.last_asked), len(store.ledger_asked))
    for n in range(2, 200):
        _stored_fork(store, f"notes-{n:03d}", namespaces[n % 20])

    answer = await _report(reader)

    many = (len(store.origins_asked), len(store.last_asked), len(store.ledger_asked))
    assert few == (1, 1, 1) and many == (2, 2, 2)
    assert len(store.origins_asked[-1]) == 200
    assert store.last_asked[-1]["namespaces"] == namespaces
    assert len(store.last_asked[-1]["names"]) == 200
    assert [s["stale"] for s in answer["skills"]] == [[CHANGED]] * 200
    assert "Forks" not in answer["statement"] and "forks" not in answer["statement"]


async def test_usage_fails_when_the_originals_cannot_be_read(store: Skills) -> None:
    """Fails when a report whose read of the originals raised is answered, as if no
    original had moved on."""
    await _forked_and_moved_on(store)
    store.last_fails = True
    with pytest.raises(RuntimeError, match="the read of the last acts failed"):
        await _report()


async def test_usage_fails_when_the_lineage_cannot_be_read(store: Skills) -> None:
    """Fails when a report whose read of the rows' `origin` raised is answered, as if
    the namespace held no fork."""
    await _forked_and_moved_on(store)
    store.origins_fail = True
    with pytest.raises(RuntimeError, match="the read of the origins failed"):
        await _report()
