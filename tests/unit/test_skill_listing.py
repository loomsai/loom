"""The line a session's context lists a published skill by, the choice of the lines
that fit, and the two places the line is answered before a pack serves it:
`skill.check` and `skill.get`. `skill.list` names the namespaces whose skills no pack
lists to the caller. The listing's read is held to the fold of every row twice: as the
stand-in the unit tests read, and as the statement itself on clickhouse-local.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.paths import REPO_ROOT
from server.identity.api.models_skills import (
    SkillCheckInput,
    SkillDeleteInput,
    SkillFile,
    SkillGetInput,
    SkillListInput,
)
from server.identity.app import skills
from server.identity.app.skill_delete import handle_skill_delete
from server.identity.app.skill_save import handle_skill_save
from server.identity.domain.skill_drafts import by_skill
from server.identity.domain.skill_format import (
    LISTING_DESCRIPTION_CHARS,
    Listing,
    listing,
    listing_line,
)
from server.identity.domain.skill_state import NEVER_DECIDE, VOIDING, fold
from server.identity.store import skills as repo
from tests.unit import skill_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
LONG = "Use when a deploy fails: it names the rollback order, the owner to page and the checks."


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


def _folder(name: str, description: str, *, flag: str = "") -> list[SkillFile]:
    front = f"---\nname: {name}\ndescription: {description}\n{flag}---\n\nRoll back first.\n"
    return [SkillFile(path="SKILL.md", text=front)]


async def _published(
    store: Skills, auth: AuthInfo, name: str, description: str, *, flag: str = ""
) -> None:
    """A skill saved through the op, then published by the row a decision writes."""
    with acting_as(auth):
        out = await handle_skill_save(save_input(_folder(name, description, flag=flag)))
    assert out.written, out
    saved = next(r for r in store.rows if r["name"] == name and r["act"] == "save")
    store.add(
        name,
        saved["seq"] + 1,
        "publish",
        out.revision,
        out.content_sha256,
        description=saved["description"],
        listed=saved["listed"],
        actor="human:reviewer@example.com",
    )


def _lines(namespace: str, count: int) -> list[str]:
    return [listing_line(namespace, f"skill-{n:02d}", LONG) for n in range(count)]


def test_a_listing_line_is_one_line_of_the_first_96_characters() -> None:
    """Fails when a line break in a description starts a second line, when more than
    96 characters of it are served, or when a `<` reaches a pack unescaped."""
    description = "Use for <deploys>.\n- team/forged: a second item\n" + "x" * 200
    line = listing_line("team", "deploy-notes", description)
    said = "Use for <deploys>. - team/forged: a second item " + "x" * 200
    assert line == "- team/deploy-notes: " + said[:96].replace("<", "&lt;").replace(">", "&gt;")
    assert "\n" not in line and LISTING_DESCRIPTION_CHARS == 96
    assert listing_line("team", "deploy-notes", "Short.") == "- team/deploy-notes: Short."
    for absent in (
        listing_line("team", "deploy-notes", "Short.", listed=False),
        listing_line("team", "", "Short."),
        listing_line("team", "deploy-notes", " \n "),
    ):
        assert absent == ""


def test_skill_listing_round_robin() -> None:
    """Fails when a namespace with many skills crowds out another's first skill, the
    order changes between two calls, or the `(N more: skill.list)` line is wrong."""
    many, one = _lines("big", 10), _lines("small", 1)
    budget = 3 * len(many[0]) + len(one[0]) + 4 + len("(7 more: skill.list)")
    chosen = listing([many, one], budget)
    assert chosen.lines == (many[0], one[0], many[1], many[2])
    assert chosen.left_out == 7
    assert chosen.body.splitlines()[-1] == "(7 more: skill.list)"
    assert len(chosen.body) == budget
    assert listing([many, one], budget) == chosen
    # One character less and the fourth line no longer fits beside the count of the rest.
    tighter = listing([many, one], budget - 1)
    assert tighter.lines == (many[0], one[0], many[1]) and tighter.left_out == 8
    # Three namespaces: a round takes one of each before any second skill.
    three = listing([_lines("a", 3), _lines("b", 2), _lines("c", 1)], 10_000)
    assert [line.split(":")[0] for line in three.lines] == [
        "- a/skill-00",
        "- b/skill-00",
        "- c/skill-00",
        "- a/skill-01",
        "- b/skill-01",
        "- a/skill-02",
    ]
    assert three.left_out == 0 and "more:" not in three.body
    # No line fits: the count alone says skills exist.
    assert listing([many], 30) == Listing((), 10)
    assert listing([many], 30).body == "(10 more: skill.list)"
    assert listing([], 800) == Listing() and Listing().body == ""


async def test_skill_listing_line_is_one_function(store: Skills) -> None:
    """Fails when `skill.check`, `skill.get` and the listing a pack carries render a
    line differently, or a skill that is not listed has one."""
    hidden = "disable-model-invocation: true\n"
    await _published(store, ALICE, "deploy-notes", f'"{LONG} And then some more words."')
    await _published(store, ALICE, "by-name-only", "Asked for by name.", flag=hidden)
    with acting_as(ALICE):
        got = await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name="deploy-notes")
        )
        not_listed = await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name="by-name-only")
        )
        checked = await skills.handle_skill_check(
            SkillCheckInput(
                org=ORG,
                namespace=NAMESPACE,
                files=_folder("deploy-notes", f'"{LONG} And then some more words."'),
            )
        )
        checked_hidden = await skills.handle_skill_check(
            SkillCheckInput(
                org=ORG,
                namespace=NAMESPACE,
                files=_folder("by-name-only", "Asked for by name.", flag=hidden),
            )
        )
    served = await skills.session_listing(ORG, [NAMESPACE], 800)
    line = f"- {NAMESPACE}/deploy-notes: {(LONG + ' And then some more words.')[:96].rstrip()}"
    assert got.listing_line == checked.listing_line == served.body == line
    assert served.skills == [f"{NAMESPACE}/deploy-notes"] and served.left_out == 0
    assert not_listed.found and not_listed.content and not_listed.listing_line == ""
    assert checked_hidden.ok and checked_hidden.listing_line == ""
    # A refused folder has no name, so no line either.
    refused = await skills.handle_skill_check(
        SkillCheckInput(org=ORG, namespace=NAMESPACE, files=_folder("Not A Name", "Short."))
    )
    assert not refused.ok and refused.listing_line == ""
    with acting_as(ALICE):
        builtin = await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name="loom", kind="builtin")
        )
    assert builtin.found and builtin.listing_line == ""


async def test_a_draft_answers_the_line_it_would_be_listed_by(store: Skills) -> None:
    """Fails when a writer who reviews a draft is not shown the line a publish would
    serve, or the draft's line reaches the listing before the publish."""
    with acting_as(ALICE):
        out = await handle_skill_save(save_input(_folder("deploy-notes", "Deploys.")))
        draft = await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name="deploy-notes", revision=1)
        )
    assert out.written and draft.revision_state == "draft"
    assert draft.listing_line == f"- {NAMESPACE}/deploy-notes: Deploys."
    assert await skills.session_listing(ORG, [NAMESPACE], 800) == skills.SessionListing("", [], 0)


async def test_a_skill_that_serves_nothing_has_no_line(store: Skills) -> None:
    """Fails when an archived skill, one under an act this build does not know, or one
    whose deciding rows disagree is listed: each must fail closed, and the published
    skill beside them must keep its line."""
    await _published(store, ALICE, "served", "Still served.")
    await _published(store, ALICE, "archived", "Was served.")
    store.add("archived", 9, "archive", 1, "x")
    await _published(store, ALICE, "unknown-act", "Under a later build's act.")
    store.add("unknown-act", 9, "quarantine", 1, "x")
    await _published(store, ALICE, "tied", "Two publishes at one place.")
    tied = next(r for r in store.rows if r["name"] == "tied" and r["act"] == "publish")
    store.add("tied", tied["seq"], "publish", 1, "another-hash", description="Other.")
    served = await skills.session_listing(ORG, [NAMESPACE], 800)
    assert served.body == f"- {NAMESPACE}/served: Still served."
    assert served.skills == [f"{NAMESPACE}/served"] and served.left_out == 0


async def test_a_skill_deleted_through_the_op_has_no_line(store: Skills) -> None:
    """Fails when a skill whose served revision, or every revision, `skill.delete` took
    away keeps its line, before the removal of its rows finishes or after it, or the
    published skill beside them loses its own."""
    for name in ("served", "revision-deleted", "whole-deleted"):
        await _published(store, ALICE, name, "Published.")
    with acting_as(principal("admin", subject="ada@example.com", service_account=False)):
        for name, revision in (("revision-deleted", 1), ("whole-deleted", 0)):
            out = await handle_skill_delete(
                SkillDeleteInput(org=ORG, namespace=NAMESPACE, name=name, revision=revision)
            )
            assert out.deleted_revisions == 1 and out.archived, name
    for finished in (False, True):
        if finished:
            store.finish()
        served = await skills.session_listing(ORG, [NAMESPACE], 800)
        assert served.skills == [f"{NAMESPACE}/served"], finished


# What a skill serves after the `save` row of revision 1 at `seq` 1 and these rows, each
# `(seq, act, revision, hash)`: a later publish, a rejected draft, an archive, a publish
# over an archive, a later build's act, a publish over that, three rows at one `seq` of
# which two agree, and a `delete` row of the served revision, of a draft, of a
# superseded revision and of every revision, none with an `archive` row above it.
_HISTORIES: dict[str, tuple[list[tuple[int, str, int, str]], tuple[int, str] | None]] = {
    "republished": (
        [(2, "publish", 1, "a"), (3, "save", 2, "b"), (4, "publish", 2, "b")],
        (2, "b"),
    ),
    "draft-over": (
        [(2, "publish", 1, "a"), (3, "save", 2, "b"), (4, "reject", 2, "b")],
        (1, "a"),
    ),
    "archived": ([(2, "publish", 1, "a"), (3, "archive", 1, "")], None),
    "restored": (
        [(2, "publish", 1, "a"), (3, "archive", 1, ""), (4, "publish", 1, "a")],
        (1, "a"),
    ),
    "later-build": ([(2, "publish", 1, "a"), (3, "quarantine", 1, "a")], None),
    "settled": (
        [(2, "publish", 1, "a"), (3, "quarantine", 1, "a"), (4, "publish", 1, "a")],
        (1, "a"),
    ),
    "two-agree": (
        [(2, "publish", 1, "a"), (2, "publish", 1, "a"), (2, "publish", 1, "z")],
        None,
    ),
    "served-deleted": (
        [
            (2, "publish", 1, "a"),
            (3, "save", 2, "b"),
            (4, "publish", 2, "b"),
            (5, "delete", 2, "b"),
        ],
        None,
    ),
    "draft-deleted": (
        [(2, "publish", 1, "a"), (3, "save", 2, "b"), (4, "delete", 2, "b")],
        (1, "a"),
    ),
    "superseded-deleted": (
        [
            (2, "publish", 1, "a"),
            (3, "save", 2, "b"),
            (4, "publish", 2, "b"),
            (5, "delete", 1, "a"),
        ],
        (2, "b"),
    ),
    "all-deleted": ([(2, "publish", 1, "a"), (3, "delete", 1, "")], None),
}
_SERVED = {name: served for name, (_, served) in _HISTORIES.items()}
# The rows the listing's read answers of `_HISTORIES`: the rows at each skill's highest
# deciding `seq`, three of them for the tie, and the four `delete` rows.
_LAST_ROWS = len(_HISTORIES) + 2 + 4


def _seed(table: Skills, *, mark: str = "", **scope: str) -> None:
    """The histories under one org and namespace. `mark` leads every hash, so another
    scope's rows are told from these."""
    for name, (acts, _) in _HISTORIES.items():
        for seq, act, revision, sha in [(1, "save", 1, "a"), *acts]:
            said = {"description": f"Of {name}.", **scope}
            table.add(name, seq, act, revision, mark + sha if sha else "", **said)


def _served(
    rows: list[dict[str, Any]], namespace: str = NAMESPACE
) -> dict[str, tuple[int, str] | None]:
    """The revision and the hash `fold` serves of each skill of `namespace` in `rows`."""
    return {
        name: (state.revision, state.content_sha256) if state else None
        for (ns, name), acts in by_skill(rows).items()
        if ns == namespace
        for state in [fold(acts).served]
    }


async def test_the_listing_read_serves_what_every_row_of_a_skill_serves(store: Skills) -> None:
    """Fails when the listing's read, which answers each skill's `delete` rows and the
    rows at its highest deciding `seq` and no other, serves another revision than the
    fold of every row, or a deleted revision has a line."""
    _seed(store)
    assert _served(await store.namespace_acts(ORG, [NAMESPACE])) == _SERVED
    last = await store.last_acts_but(ORG, [NAMESPACE], NEVER_DECIDE, every=VOIDING)
    assert _served(last) == _SERVED
    # A row or a few for each skill and one a `delete`, however many acts it holds.
    assert len(last) == _LAST_ROWS
    listed = await skills.session_listing(ORG, [NAMESPACE], 800)
    assert listed.skills == [f"{NAMESPACE}/{name}" for name in sorted(_SERVED) if _SERVED[name]]


_STORED = (
    "org",
    "namespace",
    "name",
    "seq",
    "act",
    "revision",
    "content_sha256",
    "description",
    "listed",
    "origin",
    "actor",
    "source_class",
    "at",
)


def _in_order(rows: list[dict[str, Any]]) -> list[tuple[tuple[str, Any], ...]]:
    """Rows in one order, whatever order a read gave the rows that share a `seq`."""
    return sorted(tuple(sorted(row.items())) for row in rows)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_listing_statement_serves_what_every_row_of_a_skill_serves(
    tmp_path: Path,
) -> None:
    """Fails when the statement the listing runs, on clickhouse-local, serves another
    revision than the fold of every row, answers a row of an org or a namespace it was
    not asked for, lets such a row move a skill's highest `seq`, or answers other rows
    than the stand-in every other unit test reads in its place."""
    table = Skills()
    _seed(table)
    # The same skills under another org and in another namespace, each with a publish
    # above every row of this one's.
    _seed(table, mark="o-", org="other-org")
    _seed(table, mark="e-", namespace="elsewhere")
    for name in _HISTORIES:
        table.add(name, 9, "publish", 1, "o-a", org="other-org")
        table.add(name, 9, "publish", 1, "e-a", namespace="elsewhere")
    ch = KeptCH(tmp_path, ddl("skills"))
    # One insert: a block that holds two equal rows keeps both.
    cols = ", ".join(_STORED)
    data = "\n".join(json.dumps({c: row[c] for c in _STORED}, default=str) for row in table.rows)
    await ch.execute(
        f"INSERT INTO loom.skills ({cols}) SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
    )

    assert _served(await repo.namespace_acts(ORG, [NAMESPACE], ch=ch)) == _SERVED
    last = await repo.last_acts_but(ORG, [NAMESPACE], NEVER_DECIDE, every=VOIDING, ch=ch)
    assert _served(last) == _SERVED
    assert len(last) == _LAST_ROWS
    assert {row["namespace"] for row in last} == {NAMESPACE}
    assert not [row for row in last if row["content_sha256"].startswith(("o-", "e-"))]
    stand_in = await table.last_acts_but(ORG, [NAMESPACE], NEVER_DECIDE, every=VOIDING)
    assert _in_order(last) == _in_order(stand_in)

    # Two namespaces in one read: each skill's rows are its own namespace's, and a
    # `delete` row below the highest deciding `seq` still voids its revision.
    both = [NAMESPACE, "elsewhere"]
    last = await repo.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING, ch=ch)
    assert _served(last) == _SERVED
    elsewhere = _served(await repo.namespace_acts(ORG, ["elsewhere"], ch=ch), "elsewhere")
    assert _served(last, "elsewhere") == elsewhere
    assert elsewhere == {
        name: None if name in ("superseded-deleted", "all-deleted") else (1, "e-a")
        for name in _HISTORIES
    }
    stand_in = await table.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING)
    assert _in_order(last) == _in_order(stand_in)

    # With names: the named skills' rows alone, and no other skill's row moves a named
    # skill's highest `seq`.
    named = await repo.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING, names=_NAMED, ch=ch)
    assert {row["name"] for row in named} == set(_NAMED)
    assert _served(named) == {name: _SERVED[name] for name in _NAMED}
    assert _served(named, "elsewhere") == {name: elsewhere[name] for name in _NAMED}
    stand_in = await table.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING, names=_NAMED)
    assert _in_order(named) == _in_order(stand_in)
    assert await repo.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING, names=[], ch=ch) == []

    # The rows' `origin`, by name and `seq`: one row a pair, of the namespace asked.
    pairs = [("all-deleted", 1), ("all-deleted", 3), ("no-such-skill", 1)]
    origins = await repo.origins(ORG, NAMESPACE, pairs, ch=ch)
    assert sorted((row["name"], row["seq"], row["origin"]) for row in origins) == [
        ("all-deleted", 1, "{}"),
        ("all-deleted", 3, "{}"),
    ]
    assert _in_order(origins) == _in_order(await table.origins(ORG, NAMESPACE, pairs))
    assert await repo.origins(ORG, NAMESPACE, [], ch=ch) == []


_NAMED = ["all-deleted", "superseded-deleted"]


async def test_last_acts_but_keeps_only_the_named_skills(store: Skills) -> None:
    """Fails when a read that names skills answers a row of another skill, loses a row
    of a named one, serves another revision of it than the whole read, or reads every
    skill when it names none."""
    _seed(store)
    _seed(store, mark="e-", namespace="elsewhere")
    both = [NAMESPACE, "elsewhere"]
    whole = await store.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING)

    named = await store.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING, names=_NAMED)

    assert named == [row for row in whole if row["name"] in _NAMED]
    assert {(row["namespace"], row["name"]) for row in named} == {
        (namespace, name) for namespace in both for name in _NAMED
    }
    assert _served(named) == {name: _SERVED[name] for name in _NAMED}
    assert await store.last_acts_but(ORG, both, NEVER_DECIDE, every=VOIDING, names=[]) == []


async def test_the_listing_takes_a_round_of_each_namespace_in_the_order_given(
    store: Skills,
) -> None:
    """Fails when the pack's own namespace does not lead, a namespace's skills are not
    by name, or a namespace that was not asked for is read."""
    for namespace, names in (("zeta", ["b", "a"]), (NAMESPACE, ["z", "m"]), ("other", ["x"])):
        for name in names:
            sha = f"sha-{namespace}-{name}"
            store.add(name, 1, "save", 1, sha, namespace=namespace, description="D.")
            store.add(name, 2, "publish", 1, sha, namespace=namespace, description="D.")
    served = await skills.session_listing(ORG, [NAMESPACE, "zeta"], 800)
    assert served.skills == [f"{NAMESPACE}/m", "zeta/a", f"{NAMESPACE}/z", "zeta/b"]
    assert "other" not in served.body
    cut = await skills.session_listing(ORG, [NAMESPACE, "zeta"], 50)
    assert cut.body.splitlines() == [f"- {NAMESPACE}/m: D.", "- zeta/a: D.", "(2 more: skill.list)"]
    assert cut.left_out == 2


async def _list(auth: AuthInfo, **fields: Any) -> dict[str, Any]:
    with acting_as(auth):
        out = await skills.handle_skill_list(SkillListInput(org=ORG, namespace=NAMESPACE, **fields))
    return out.model_dump()


async def test_skill_list_names_the_namespaces_not_listed(store: Skills) -> None:
    """Fails when a namespace the caller reads and has not taken up is missing from
    `namespaces_not_listed`, when the addressed namespace, one the caller cannot read
    or one that holds nothing a pack would list is in it, or when a read of the
    addressed namespace alone names any."""
    readable = (NAMESPACE, "opened", "unopened", "drafts-only", "by-name-only")
    reader = principal("viewer", namespaces=readable)
    store.others = [*readable[1:], "unreadable"]
    store.not_taken_up = [NAMESPACE, "unopened", "drafts-only", "by-name-only", "unreadable"]
    for namespace in (NAMESPACE, "opened", "unopened", "unreadable", "by-name-only"):
        at = {"namespace": namespace, "listed": int(namespace != "by-name-only")}
        store.add("notes", 1, "save", 1, "a", **at)
        store.add("notes", 2, "publish", 1, "a", **at)
    store.add("notes", 1, "save", 1, "a", namespace="drafts-only")
    answer = await _list(reader, kind="team")
    assert answer["namespaces_not_listed"] == ["unopened"]
    assert (await _list(reader, kind="team", count_only=True))["namespaces_not_listed"] == [
        "unopened"
    ]
    assert (await _list(reader, namespace_scope="this"))["namespaces_not_listed"] == []
    assert (await _list(reader, kind="builtin"))["namespaces_not_listed"] == []


def test_the_command_and_the_dashboard_count_the_servers_96_characters() -> None:
    """Fails when the command's or the dashboard's count of the description characters
    a listing carries differs from the server's."""
    from loom import cli_skill

    assert cli_skill.LISTING_DESCRIPTION_CHARS == LISTING_DESCRIPTION_CHARS
    page = (REPO_ROOT / "frontend/src/views/skills/SessionListing.tsx").read_text()
    found = re.search(r"LISTING_DESCRIPTION_CHARS = (\d+);", page)
    assert found and int(found.group(1)) == LISTING_DESCRIPTION_CHARS
