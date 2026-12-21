"""Every setting change that would close marks on many documents
(`document_review.SCOPE_SETTERS`) is judged before its setter stores it: each op's
handler, called as an agent over a namespace holding a protected document, answers 423
naming the setting and stores nothing; called as a person, it stores the change; a
change that closes nothing (a switch turned on, an exclusion removed, the same
repository sent again) is not judged. The protected prefixes `namespace.register` also
sets are added only by a person, once every replica runs the migration that adds them.

A defect these fail on: a setter that stores its change before it judges it, or never
judges it, one that refuses a person, one that judges a change closing nothing, one that
passes an agent's change under Agent drafts, a refusal over a namespace the caller cannot
read that names it, a prefix stored before the fleet enforces it, or a repository card
written beside a refused switch."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_repos import CodeRepoSetDocumentsInput
from server.code.app import repo_admin
from server.code.app.index import repo_registry
from server.code.domain.index import repo_documents as docs
from server.code.domain.index import repos
from server.core.errors import AuthInsufficientError, DocumentLockedError, OverloadedError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import anchor_reconcile, catalog_admin, document_rules, sources
from server.knowledge.domain import document_review
from server.knowledge.domain.sources import KnowledgeSource, items_from_config
from server.knowledge.store.document_rules import RulesRow, rules_row
from server.knowledge.store.documents import ProtectedDoc
from tests.unit.test_knowledge_sources import FOLDER, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_namespace_register_preserve import _CH, _existing

pytestmark = pytest.mark.review_rules

ORG, NS, CNS = "acme", "docs", "code-handbook"
AGENT, PERSON = "process:ci-bot", "human:dana"
AT = datetime(2026, 1, 2, 3, 4, 5)
SOURCE = "design-decks"
REPO, REPO_ID = "acme/handbook", "r1"
EXCLUDED = (*docs.DEFAULT_AUTO_ANCHOR_EXCLUDE, "vendor/**")


class _World:
    """What the three setters store (the namespace's rules row and registry row, the
    repository's documents option, the source row), who calls them, and which scopes
    were judged; the namespace holds one protected document."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
        self.actor = AGENT
        self.reach = True  # whether the caller reads the protected document's namespace
        self.rules: dict[str, RulesRow] = {}
        self.registry = _CH(_existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG]))
        self.option: dict[str, dict[str, str]] = {}
        self.store = store
        self.judged: list[list[str]] = []  # the scopes whose protected documents were read
        config = {"folder_ids": [FOLDER]}
        store.rows[(ORG, NS, SOURCE)] = KnowledgeSource(
            org=ORG,
            namespace=NS,
            name=SOURCE,
            kind="gdrive",
            source_id="id-design-decks",
            config=config,
            items=items_from_config("gdrive", config),
        )
        trunk = repos.RepoConfig(
            org=ORG,
            namespace=CNS,
            repo=REPO,
            git_dir="",
            git_remote="https://github.com/acme/handbook.git",
            git_branch="main",
            path_prefixes=("",),
            github_token="",
        )

        async def nothing(*_: Any, **__: Any) -> None:
            return None

        async def readable(_org: str, _ref: str) -> Any:
            return SimpleNamespace(repo_id=REPO_ID)

        async def reached(_org: str, _cns: str) -> list[str]:
            return [NS]

        monkeypatch.setattr(document_rules, "review_actor", lambda: self.actor)
        monkeypatch.setattr(document_rules.document_rules, "read", self._read_rules)
        monkeypatch.setattr(document_rules.document_rules, "write", self._write_rules)
        monkeypatch.setattr(document_rules.documents, "protected_in", self._protected_in)
        monkeypatch.setattr(document_rules.authz, "row_reach", self._row_reach)
        monkeypatch.setattr(document_rules.document_anchors, "namespaces_of", reached)
        monkeypatch.setattr(document_rules, "readable_repo", readable)
        monkeypatch.setattr(sources, "readable_repo", readable)
        monkeypatch.setattr(anchor_reconcile, "focus", nothing)
        monkeypatch.setattr(namespace, "get_client", lambda: self.registry)
        monkeypatch.setattr(namespace, "resolve_subject", lambda *_a, **_k: "o@x")
        monkeypatch.setattr(repo_registry, "refresh_db_repos", nothing)
        monkeypatch.setattr(repos, "configured_repos", lambda: [trunk])
        monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: self)

    async def _read_rules(self, org: str, namespaces: Sequence[str], **_: Any) -> dict[str, Any]:
        return {ns: dict(self.rules[ns]) for ns in namespaces if ns in self.rules}

    async def _write_rules(self, row: RulesRow) -> None:
        self.rules[row["namespace"]] = row

    async def _protected_in(self, org: str, namespaces: Sequence[str]) -> ProtectedDoc:
        self.judged.append(list(namespaces))
        return ProtectedDoc(NS, "x.md", PERSON, AT)

    async def _row_reach(self, org: str, ns: str, role: Any) -> bool:
        return self.reach

    # the repository's state rows, as `CodeRepo` reads and writes them
    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, str]]:
        return {k: dict(v) for k, v in self.option.items()}

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.option[key] = {"value": value, "detail": detail}

    def stored(self) -> tuple[Any, ...]:
        """Everything a setter could store."""
        return (
            dict(self.rules),
            len(self.registry.inserts),
            dict(self.option),
            self.store.rows[(ORG, NS, SOURCE)],
        )

    def options(self) -> docs.Options:
        return docs.parse((self.option.get(docs.STATE_KEY) or {}).get("detail")) or docs.Options()

    def source_repo(self) -> str:
        return self.store.rows[(ORG, NS, SOURCE)].repo


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, fake: _Store) -> _World:
    return _World(monkeypatch, fake)


def _set_documents(**switches: Any) -> Callable[[], Awaitable[Any]]:
    return lambda: repo_admin.handle_code_repo_set_documents(
        CodeRepoSetDocumentsInput(org=ORG, namespace=CNS, enabled=True, **switches)
    )


def _register(**rules: Any) -> Callable[[], Awaitable[Any]]:
    return lambda: namespace.handle_namespace_register(
        NamespaceRegisterInput(
            org=ORG, namespace=NS, owner_email="o@x", tags=[AUTO_REGISTER_TAG], **rules
        )
    )


def _update_source(repo: str) -> Callable[[], Awaitable[Any]]:
    return lambda: sources.handle_knowledge_source_update(
        KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=SOURCE, repo=repo)
    )


@dataclass(frozen=True)
class _Case:
    op: str
    setting: Callable[[_World], Any]  # the setting's stored value
    close: Callable[[], Awaitable[Any]]  # the change that closes marks
    reopen: Callable[[], Awaitable[Any]]  # one after it that closes none
    values: tuple[Any, Any, Any]  # the setting before, after `close`, after `reopen`


_CASES: dict[document_review.ScopeAct, _Case] = {
    "auto_anchors_off": _Case(
        "code.repo.set_documents",
        lambda w: w.options().auto_anchors,
        _set_documents(auto_anchors=False),
        _set_documents(auto_anchors=True),
        (True, False, True),
    ),
    "auto_anchor_exclude": _Case(
        "code.repo.set_documents",
        lambda w: w.options().auto_anchor_exclude,
        _set_documents(auto_anchor_exclude=list(EXCLUDED)),
        _set_documents(auto_anchor_exclude=[]),
        (docs.DEFAULT_AUTO_ANCHOR_EXCLUDE, EXCLUDED, ()),
    ),
    "document_auto_anchors_off": _Case(
        "namespace.register",
        lambda w: document_rules.NamespaceAnchorRules.of(w.rules.get(NS)).auto_anchors,
        _register(document_auto_anchors=False),
        _register(document_auto_anchors=True),
        (True, False, True),
    ),
    "document_repo": _Case(
        "namespace.register",
        lambda w: document_rules.NamespaceAnchorRules.of(w.rules.get(NS)).document_repo,
        _register(document_repo=REPO),
        _register(document_repo=REPO),
        ("", REPO_ID, REPO_ID),
    ),
    "source_repo": _Case(
        "knowledge.source.update",
        _World.source_repo,
        _update_source(REPO),
        _update_source(REPO),
        ("", REPO_ID, REPO_ID),
    ),
}


def test_every_scope_act_has_a_case() -> None:
    assert {(c.op, act) for act, c in _CASES.items()} == set(document_review.SCOPE_SETTERS)


@pytest.mark.parametrize("act", list(_CASES))
async def test_every_scope_setter_judges_before_it_stores(
    world: _World, act: document_review.ScopeAct
) -> None:
    case = _CASES[act]
    before, closed, reopened = case.values
    assert case.setting(world) == before
    stored = world.stored()
    with pytest.raises(DocumentLockedError) as refused:
        await case.close()
    assert refused.value.extra["refused_action"] == act
    assert refused.value.extra["protected_by"] == PERSON
    assert world.stored() == stored, "a refused change stores nothing"
    assert world.judged == [[NS]]

    world.actor = PERSON
    await case.close()
    assert case.setting(world) == closed
    assert world.judged == [[NS]], "a person's change reads no protection"

    world.actor = AGENT
    await case.reopen()
    assert case.setting(world) == reopened
    assert world.judged == [[NS]], "a change that closes nothing is not judged"


async def test_a_card_sent_with_a_refused_switch_is_not_written(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.repo.set_documents` writes the repository's card after the switch is judged:
    a refused switch leaves the card as stored, and a person's writes both."""
    written: list[dict[str, Any]] = []

    async def card(org: str, namespace: str, repo_id: str, sent: dict[str, Any], **_: Any) -> Any:
        written.append(sent)
        return None

    monkeypatch.setattr(catalog_admin, "repository_card", card)
    close = _set_documents(auto_anchors=False, description="Holds the handbook's guides")
    with pytest.raises(DocumentLockedError):
        await close()
    assert written == [] and world.options().auto_anchors
    world.actor = PERSON
    await close()
    assert written == [{"description": "Holds the handbook's guides"}]
    assert not world.options().auto_anchors


@pytest.mark.parametrize("act", list(_CASES))
@pytest.mark.parametrize(("reach", "reason"), [(True, "review_required"), (False, "person_only")])
async def test_every_scope_setter_refuses_an_agent_under_agent_drafts(
    world: _World, act: document_review.ScopeAct, reach: bool, reason: str
) -> None:
    """Agent drafts hold the namespace's documents for a person: an agent's change that
    would close their marks is refused 403 `review_required` before it is stored, and 403
    `person_only`, naming nothing, to a caller who cannot read the namespace."""
    world.rules[NS] = rules_row(ORG, NS, None, document_review="agent_drafts", updated_at=AT)
    world.reach = reach
    stored = world.stored()
    with pytest.raises(AuthInsufficientError) as refused:
        await _CASES[act].close()
    expected = {"reason": reason, "refused_action": act}
    if not reach and act == "source_repo":
        expected = {}  # the source's admin check refuses a caller who cannot read it first
    assert refused.value.extra == expected
    assert NS not in refused.value.message or reach
    assert world.stored() == stored, "a refused change stores nothing"


async def test_a_repository_switch_over_a_namespace_the_caller_cannot_read_names_nothing(
    world: _World,
) -> None:
    world.reach = False
    stored = world.stored()
    with pytest.raises(AuthInsufficientError) as refused:
        await _CASES["auto_anchors_off"].close()
    assert refused.value.extra == {"reason": "person_only", "refused_action": "auto_anchors_off"}
    for leak in (NS, "x.md", "dana"):
        assert leak not in refused.value.message
    assert world.stored() == stored


async def test_a_prefix_is_added_only_once_every_replica_runs_its_migration(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    ready = False

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return ready

    monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: "http")
    monkeypatch.setattr(type(document_rules.settings), "auth_actually_required", lambda _s: True)
    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)
    monkeypatch.setattr(document_rules, "get_client", lambda: None)
    add = _register(protected_prefixes=["policies/"])
    stored = world.stored()
    with pytest.raises(AuthInsufficientError) as refused:
        await add()
    assert refused.value.extra == {"reason": "person_only", "refused_action": "prefixes"}
    world.actor = PERSON
    with pytest.raises(OverloadedError) as rolling:
        await add()
    assert rolling.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert asked == [document_review.PROTECTION_MIGRATION]
    assert world.stored() == stored
    ready = True
    await add()
    assert [p["prefix"] for p in world.rules[NS]["protected_prefixes"]] == ["policies/"]
