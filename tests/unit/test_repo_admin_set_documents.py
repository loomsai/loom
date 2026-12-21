"""`code.repo.set_documents` with a collection as the documents' target, link rules and
path facets, and the removal of a repository whose documents are in a collection.

The target needs the caller's admin on the collection, and a collection the caller
cannot administer, or that takes no documents, reads as a namespace that does not exist.
The new fields wait for the fleet, an omitted one keeps its stored value, and the set's
card follows the documents. A repository whose documents are in a collection, or still
leave one, is not removed: its removal erases its own namespace alone, after it takes
the set's card back from the collection."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz
from server.code.api.models_repos import CodeRepoSetDocumentsInput
from server.code.app import repo_admin
from server.code.app.index import repo_registry
from server.code.domain.index import repo_documents as docs
from server.code.domain.index import repos
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.app import catalog_admin
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_repo_documents import NS, ORG, RID, World
from tests.unit.test_repo_documents import world as world

COL = "col-handbook"
SITE = "https://docs.example.com/{doc_path}"
_REPOSITORY_CARD = catalog_admin.repository_card


class _Admin:
    """The handler's world: the collections the caller administers, the checks it ran,
    the fleet, and the card's moves and writes."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.admin_of: set[str] = {COL}
        self.unverified: set[str] = set()
        self.asked: list[str] = []
        self.moves: list[tuple[str, str, str]] = []
        self.cards: list[str] = []
        world.live = [{"schema_version": docs.REPO_DOCUMENTS_COLLECTION_MIGRATION}]

        async def no_refresh(**kw: Any) -> list[Any]:
            return []

        monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
        monkeypatch.setattr(repos, "configured_repos", lambda: [world.cfg])
        monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: world)
        monkeypatch.setattr(authz, "row_in_scope", self._row_in_scope)
        monkeypatch.setattr(catalog_admin, "move_card", self._move_card)
        monkeypatch.setattr(catalog_admin, "repository_card", self._repository_card)

    async def _row_in_scope(self, org: str, ns: str, role: Any, **kw: Any) -> bool:
        assert org == ORG and role == Role.ADMIN and not kw
        self.asked.append(ns)
        return ns in self.admin_of and ns not in self.unverified

    async def _move_card(self, org: str, card_key: str, from_ns: str, to_ns: str) -> None:
        if from_ns != to_ns:
            self.moves.append((card_key, from_ns, to_ns))

    async def _repository_card(
        self, org: str, ns: str, rid: str, sent: Any, *, origins: Any, moved_from: str
    ) -> None:
        assert rid == RID
        await self._move_card(org, f"repo:{rid}", moved_from, ns)
        self.cards.append(ns)

    async def ask(self, **kw: Any) -> Any:
        return await repo_admin.handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=ORG, namespace=NS, enabled=kw.pop("enabled", True), **kw)
        )

    @property
    def stored(self) -> docs.Options | None:
        return docs.parse((self.world.state.get(docs.STATE_KEY) or {}).get("detail"))


@pytest.fixture
def admin(world: World, monkeypatch: pytest.MonkeyPatch) -> _Admin:
    return _Admin(world, monkeypatch)


@pytest.mark.asyncio
async def test_a_collection_the_caller_cannot_use_reads_as_one_that_does_not_exist(
    admin: _Admin,
) -> None:
    """Fails when a collection the caller does not administer, one whose check could not
    be verified, or one deleted, inactive or a person's own answers anything but the
    answer for a namespace that does not exist, or when any of them writes."""
    admin.world.commit({"README.md": "# Home\n"})
    await admin.ask()
    stored = dict(admin.world.state)
    admin.admin_of |= {"col-closed", "col-unread"}
    admin.unverified.add("col-unread")
    admin.world.closed.add("col-closed")
    answers = []
    for name in ("col-not-mine", "col-unread", "col-closed", "col-no-such-name"):
        if name == "col-no-such-name":
            admin.world.closed.add(name)  # the tree holds no such collection
            admin.admin_of.add(name)
        with pytest.raises(NotFoundError) as e:
            await admin.ask(collection=name)
        detail = e.value.to_detail()
        answers.append({**detail, "message": detail["message"].replace(name, "<name>")})
        assert e.value.status_code == 404
    assert answers == [answers[0]] * 4
    assert answers[0] == {
        "code": "RESOURCE_NOT_FOUND",
        "message": f"namespace '<name>' does not exist in org {ORG!r}",
    }
    assert admin.world.state == stored and not admin.moves


@pytest.mark.asyncio
async def test_a_name_that_is_no_collection_is_refused_as_such(admin: _Admin) -> None:
    for name in ("team-docs", NS):
        with pytest.raises(ValidationError) as e:
            await admin.ask(collection=name)
        assert e.value.to_detail()["code"] == "INVALID_COLLECTION" and e.value.status_code == 422
    assert admin.asked == [] and docs.STATE_KEY not in admin.world.state


@pytest.mark.parametrize(
    "rules",
    [
        {"link_strip_prefix": "/docs/"},
        {"link_extension": "html"},
        {"link_index_names": ["docs/README"]},
    ],
)
@pytest.mark.asyncio
async def test_link_rules_out_of_their_bounds_are_refused(admin: _Admin, rules: Any) -> None:
    with pytest.raises(ValidationError) as e:
        await admin.ask(**rules)
    assert e.value.to_detail()["code"] == "INVALID_LINK_RULES"
    assert docs.STATE_KEY not in admin.world.state


@pytest.mark.parametrize(
    "fields",
    [
        {"collection": COL},
        {"link_strip_prefix": "docs/"},
        {"link_extension": ".html"},
        {"link_index_names": ["README"]},
        {"path_tag_segments": 1},
        {"link_template": SITE},
    ],
)
@pytest.mark.asyncio
async def test_the_new_fields_wait_for_every_live_process(admin: _Admin, fields: Any) -> None:
    """Fails when an option an older build would read otherwise is stored while such a
    build runs: it would drop the fields, or leave `{doc_path}` in the links."""
    admin.world.live = [{"schema_version": docs.REPO_DOCUMENTS_COLLECTION_MIGRATION - 1}]
    with pytest.raises(OverloadedError) as e:
        await admin.ask(**fields)
    assert e.value.to_detail()["retry_after_s"] == 30
    assert docs.STATE_KEY not in admin.world.state and not admin.moves and not admin.cards
    admin.world.live = [{"schema_version": docs.REPO_DOCUMENTS_COLLECTION_MIGRATION}]
    await admin.ask(**fields)
    assert admin.stored is not None and admin.stored.gated()


@pytest.mark.asyncio
async def test_an_option_without_the_new_fields_needs_no_fleet(admin: _Admin) -> None:
    admin.world.live = [{"schema_version": docs.REPO_DOCUMENTS_COLLECTION_MIGRATION - 1}]
    out = await admin.ask(link_template="https://code.example.com/{commit}/{path}")
    assert (out.collection, out.link_extension, out.path_tag_segments) == ("", "keep", 0)


@pytest.mark.asyncio
async def test_omitted_fields_keep_the_stored_ones_and_a_kept_collection_is_not_asked_again(
    admin: _Admin,
) -> None:
    """Fails when a call that sends none of the new fields, as an older client's does,
    clears the target or the link rules, or when it asks again for the collection the
    option already names, left out or sent again: a maintainer who no longer
    administers it could then not save the rest of the option."""
    out = await admin.ask(
        collection=COL,
        link_template=SITE,
        link_strip_prefix="docs/src/",
        link_extension=".html",
        link_index_names=["README"],
        path_tag_segments=2,
    )
    assert (out.previous_collection, out.collection) == ("", COL)
    assert out.link_index_names == ["README"] and out.path_tag_segments == 2
    assert admin.asked == [COL]
    wanted = admin.stored
    admin.admin_of.clear()  # the maintainer is no longer an admin of it
    out = await admin.ask(enabled=False, link_template=SITE)
    assert admin.stored == docs.Options(
        enabled=False,
        link_template=SITE,
        collection=COL,
        link_rules=wanted.link_rules if wanted else docs.NO_RULES,
        path_tag_segments=2,
    )
    assert admin.asked == [COL] and out.previous_link_strip_prefix == "docs/src/"
    out = await admin.ask(collection=COL, path_tag_segments=1)
    assert admin.asked == [COL] and out.path_tag_segments == 1
    with pytest.raises(NotFoundError):
        await admin.ask(collection="col-other")
    assert admin.asked == [COL, "col-other"]
    out = await admin.ask(collection="", link_extension="keep", path_tag_segments=0)
    assert (out.previous_collection, out.collection, out.link_extension) == (COL, "", "keep")


@pytest.mark.asyncio
async def test_the_sets_card_follows_the_documents(admin: _Admin) -> None:
    """Fails when the set's card stays in the namespace the documents left, or is
    written before the target is checked."""
    await admin.ask(collection=COL)
    assert admin.moves == [(f"repo:{RID}", NS, COL)] and admin.cards == [COL]
    await admin.ask()
    assert admin.moves == [(f"repo:{RID}", NS, COL)] and admin.cards == [COL, COL]
    await admin.ask(collection="")
    assert admin.moves[-1] == (f"repo:{RID}", COL, NS) and admin.cards[-1] == NS


@pytest.mark.asyncio
async def test_a_refused_card_field_moves_neither_the_card_nor_the_option(
    admin: _Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call whose card field is refused moves the set's card to the
    collection it names while the option, and so the documents, stay where they were."""
    placed: list[tuple[str, str]] = []

    async def place(org: str, key: str, from_ns: str, to_ns: str, sent: Any) -> None:
        placed.append((from_ns, to_ns))

    async def fleet() -> None:
        return None

    monkeypatch.setattr(catalog_admin, "repository_card", _REPOSITORY_CARD)
    monkeypatch.setattr(catalog_admin, "_place_card", place)
    monkeypatch.setattr(catalog_admin, "require_cards_fleet", fleet)
    with pytest.raises(ValidationError) as e:
        await admin.ask(collection=COL, tags=[f"repo:{RID}"])
    assert e.value.to_detail()["reason"] == "reserved_prefix"
    assert not placed and docs.STATE_KEY not in admin.world.state


@pytest.mark.asyncio
async def test_a_repository_whose_documents_are_in_a_collection_is_not_removed(
    admin: _Admin,
) -> None:
    """Fails when an index whose documents are in a collection, or still leave one, is
    retired: its erasure covers its own namespace alone, and no pass would be left to
    retire them."""
    world = admin.world
    await admin.ask(collection=COL)
    cases: list[tuple[str, docs.Brought | None]] = [
        ("on", None),
        ("off, still there", docs.Brought(repo_id=RID, namespace=COL)),
        ("off, still leaving", docs.Brought(repo_id=RID, leaving=((COL, RID),))),
    ]
    for label, was in cases:
        if was is not None:
            world.option(enabled=False, collection=COL)
            world.state[docs.HEAD_KEY] = {"value": was.head, "detail": was.detail()}
        with pytest.raises(PreconditionFailedError) as e:
            await repo_admin._require_no_placed_documents(world.cfg)
        assert e.value.to_detail()["code"] == "DOCUMENTS_PLACED", label
        assert e.value.status_code == 409
        refused = repo_admin._refusal(NS, "main", e.value)
        assert (refused.code, refused.retired) == ("DOCUMENTS_PLACED", False)
        assert "code.repo.set_documents" in refused.message

    world.state[docs.HEAD_KEY] = {"value": "", "detail": docs.Brought(repo_id=RID).detail()}
    await repo_admin._require_no_placed_documents(world.cfg)
    placed = await repo_admin._card_to_take_back(world.cfg)
    assert placed == docs.Options(enabled=False, collection=COL)
    world.option(collection="")
    assert await repo_admin._card_to_take_back(world.cfg) is None


@pytest.mark.asyncio
async def test_an_entry_no_removal_holds_is_refused_for_that_before_its_documents(
    admin: _Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an operator-configured entry, which no retirement holds with
    self-service off, is first refused for its documents in a collection: the steps that
    refusal names end at a removal refused for another reason."""
    world = admin.world
    world.option(collection=COL)
    world.state[docs.HEAD_KEY] = {
        "value": "",
        "detail": docs.Brought(repo_id=RID, namespace=COL).detail(),
    }
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    with pytest.raises(ValidationError) as e:
        await repo_admin._require_retirable(world.cfg)
    assert e.value.to_detail()["code"] == "REPO_FROM_CONFIG"


@pytest.mark.asyncio
async def test_a_removal_takes_the_sets_card_back_from_the_collection(admin: _Admin) -> None:
    """Fails when a repository whose documents were turned off is removed with its set's
    card left in the collection, which the erasure of its namespace never reaches, or
    when the option still names the collection once the card is back."""
    world = admin.world
    world.option(enabled=False, collection=COL, path_tag_segments=2)
    world.state[docs.HEAD_KEY] = {"value": "", "detail": docs.Brought(repo_id=RID).detail()}
    await repo_admin._require_no_placed_documents(world.cfg)
    await repo_admin._take_back_card(world.cfg)
    assert admin.moves == [(f"repo:{RID}", COL, NS)]
    assert admin.stored == docs.Options(enabled=False, path_tag_segments=2)
    assert await repo_admin._card_to_take_back(world.cfg) is None


class _States:
    """The state rows of each code namespace."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, dict[str, str]]] = {}

    def option(self, ns: str, **fields: Any) -> None:
        options = docs.Options(**fields)
        value = "on" if options.enabled else "off"
        self.rows.setdefault(ns, {})[docs.STATE_KEY] = {"value": value, "detail": options.detail()}

    def head(self, ns: str, was: docs.Brought) -> None:
        self.rows.setdefault(ns, {})[docs.HEAD_KEY] = {"value": was.head, "detail": was.detail()}

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, str]]:
        return {k: dict(v) for k, v in self.rows.get(ns, {}).items()}

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.rows.setdefault(ns, {})[key] = {"value": value, "detail": detail}


@pytest.mark.asyncio
async def test_a_branch_no_longer_the_trunk_is_removed_once_its_documents_left(
    admin: _Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry that stopped being the trunk is refused for the option it
    kept, which only the trunk can change, once its pass retired what that option
    placed; or when its removal takes the card the trunk's own option names."""
    trunk = "code-handbook-main"
    states = _States()
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: states)
    monkeypatch.setattr(repo_admin, "trunk_namespace_of", lambda org, ns: trunk)
    cfg = admin.world.cfg
    states.option(NS, enabled=True, collection=COL)
    states.head(NS, docs.Brought(repo_id=RID, namespace=COL))
    with pytest.raises(PreconditionFailedError):
        await repo_admin._require_no_placed_documents(cfg)
    states.head(NS, docs.Brought(repo_id=RID))  # its pass retired them
    await repo_admin._require_no_placed_documents(cfg)
    assert await repo_admin._card_to_take_back(cfg) == docs.Options(enabled=True, collection=COL)
    await repo_admin._take_back_card(cfg)
    assert admin.moves == [(f"repo:{RID}", COL, NS)]

    states.option(NS, enabled=True, collection=COL)
    states.option(trunk, enabled=True, collection=COL)  # the trunk's own set is there
    assert await repo_admin._card_to_take_back(cfg) is None


def test_the_gate_names_the_migration_that_adds_the_placed_scope() -> None:
    """A renumbered file cannot open the gate before the enum value it adds exists."""
    from tests.unit.test_knowledge_source_slack import MIGRATIONS

    made = [
        p.name for p in MIGRATIONS.glob("*.sql") if "'placed' = 5" in p.read_text(encoding="utf-8")
    ]
    assert made == [f"{docs.REPO_DOCUMENTS_COLLECTION_MIGRATION:03d}_repo_documents_collection.sql"]
