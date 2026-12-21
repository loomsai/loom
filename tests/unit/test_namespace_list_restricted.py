"""namespace.list and a restricted namespace, on clickhouse-local against the real table.

The listing leaves out every restricted namespace the restricted gate refuses its caller
at viewer: a soft-deleted one, a repository whose rule resolves to approval and one the
repository configuration alone restricts included. The statement leaves them out, so a
page holds `limit` rows while more follow and a tag only such a namespace carries is
answered as a tag no namespace carries. The names left out are bound in as many
parameters as they need, in one statement a page; a list that fits one parameter is one
term. A caller the gate admits lists the row with every field, its classification
included. A call repeated with one
idempotency key runs the handler again. With the restricted set unread the answer lists
no namespace and `degraded` says so."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.auth.bearer as bearer_mod
from server.auth import authz, context, fail_closed, sharing
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.ch_params import fits
from server.identity.api.models import NamespaceListInput, NamespaceListOutput
from server.identity.api.ops_namespace import namespace_list as namespace_list_op
from server.identity.app import namespace
from server.identity.app import namespace_classification as nc
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, KeptCH, LocalCH, ddl
from tests.unit.nesting_transports import wire

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# ann, boss, gil, lister, mem and vic each own a standard namespace of their name. Three
# namespaces are restricted: `vault`, which ann and gil hold a viewer grant on and vic
# an admin grant; `crypt`, soft-deleted; and `repo`, a repository whose rule resolves to
# approval. Nobody holds a grant on the last two.
_ROWS = (
    ddl("namespaces"),
    "INSERT INTO loom.namespaces (org, namespace, owner_email, classification, active,"
    " created_at, updated_at) VALUES"
    " ('o', 'ann', 'ann', 'standard', 1, now(), now()),"
    " ('o', 'boss', 'boss', 'standard', 1, now(), now()),"
    " ('o', 'gil', 'gil', 'standard', 1, now(), now()),"
    " ('o', 'lister', 'lister', 'standard', 1, now(), now()),"
    " ('o', 'mem', 'mem', 'standard', 1, now(), now()),"
    " ('o', 'vic', 'vic', 'standard', 1, now(), now()),"
    " ('o', 'crypt', 'vic', 'restricted', 0, now(), now())",
    "INSERT INTO loom.namespaces (org, namespace, owner_email, description, tags,"
    " budget_alert_inbox, retention_days, daily_cost_cap_usd, classification, active,"
    " created_at, updated_at) VALUES"
    " ('o', 'vault', 'vic', 'merger plan', ['legal'], 'vault-alerts', 30, 12.5,"
    " 'restricted', 1, now(), now())",
    "INSERT INTO loom.namespaces (org, namespace, owner_email, kind, visibility,"
    " join_policy, tags, classification, active, created_at, updated_at) VALUES"
    " ('o', 'repo', 'vic', 'code', 'private', 'approval', ['code'], 'restricted', 1,"
    " now(), now())",
)
# The direct grants the restricted gate asks for, by (org, namespace, subject).
_GRANTS = {
    ("o", "vault", "ann"): Role.VIEWER,
    ("o", "vault", "gil"): Role.VIEWER,
    ("o", "vault", "vic"): Role.ADMIN,
}

_STANDARD = ["ann", "boss", "gil", "lister", "mem", "vic"]
_NO_ROW = NamespaceListOutput(rows=[]).model_dump()


class _Recording(LocalCH):
    """LocalCH that keeps the text and the parameters of each statement it is sent."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)


@pytest.fixture
def handler_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Recording]:
    """The handler's client over the rows. The classification is read from the same rows
    through a client of its own, so `sent` holds the handler's statements only. The
    caller reads no collection: the rows hold none."""
    client, directory_client = _Recording(*_ROWS), LocalCH(*_ROWS)
    monkeypatch.setattr(namespace, "get_client", lambda: client)
    monkeypatch.setattr("server.core.ch.get_client", lambda: directory_client)

    async def _grant(org: str, name: str, subject: str) -> Role | None:
        return _GRANTS.get((org, name, subject))

    async def _no_collection(auth: Any, org: str) -> list[str]:
        return []

    monkeypatch.setattr(authz, "grant_role_for", _grant)
    monkeypatch.setattr(sharing, "readable", _no_collection)
    monkeypatch.setattr(settings, "restricted_serve", True)
    nc.reset()
    yield client
    nc.reset()


def _caller(subject: str, *namespaces: str, role: Role = Role.ORG_ADMIN) -> AuthInfo:
    return AuthInfo(
        subject=subject, org="o", namespaces=namespaces, roles=(role,), is_service_account=False
    )


async def _list(caller: AuthInfo | None, **kw: Any) -> NamespaceListOutput:
    """namespace.list of org `o` as `caller`."""
    context.set_current_auth(caller)
    try:
        return await namespace.handle_namespace_list(NamespaceListInput(org="o", **kw))
    finally:
        context.set_current_auth(None)


def _names(out: NamespaceListOutput) -> list[str]:
    return [row.namespace for row in out.rows]


async def _pages(caller: AuthInfo | None, limit: int) -> list[list[str]]:
    """The names on every page of the listing, `limit` rows a page."""
    pages: list[list[str]] = []
    cursor = None
    while True:
        out = await _list(caller, limit=limit, cursor=cursor)
        pages.append(_names(out))
        assert out.truncated is (out.next_cursor is not None)
        if out.next_cursor is None:
            return pages
        cursor = out.next_cursor


# Callers the restricted gate refuses at viewer on `vault`, `crypt` and `repo`.
_REFUSED = {
    "star-claim-no-grant": _caller("boss", "*"),
    "star-claim-admin-grant": _caller("vic", "*"),
    "claim-does-not-cover-it": _caller("lister", "lister"),
    "claim-names-it-no-grant": _caller("boss", "boss", "vault"),
    "platform-admin": _caller("root", "*", role=Role.PLATFORM_ADMIN),
}


@needs_clickhouse
@pytest.mark.parametrize("caller", list(_REFUSED.values()), ids=list(_REFUSED))
async def test_a_restricted_namespace_the_caller_may_not_read_is_not_listed(
    handler_client: _Recording, caller: AuthInfo
) -> None:
    """The gate needs a claim that names the namespace and a live direct grant: a `*`
    claim, a grant under a `*` claim, a claim that names another namespace, a claim that
    names it with no grant and a platform admin are each refused. None lists `vault`,
    the repository `repo` or, with the soft-deleted rows asked for, `crypt`. The
    statement leaves them out: each page holds its three rows and the last has no
    cursor. The restricted set was read, so nothing is noted."""
    degradations.begin()
    assert _names(await _list(caller)) == _STANDARD
    assert _names(await _list(caller, active_only=False)) == _STANDARD
    assert await _pages(caller, limit=3) == [["ann", "boss", "gil"], ["lister", "mem", "vic"]]
    hidden = [params["ns_hidden"] for _, params in handler_client.sent]
    assert hidden == [["crypt", "repo", "vault"]] * 4
    assert degradations.current() == []


# 1,100 more restricted namespaces of 64 characters each, nobody holding a grant: with
# the three above, more names than one parameter carries.
_MANY_RESTRICTED = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, classification, active,"
    " created_at, updated_at)"
    " SELECT 'o', concat('r', leftPad(toString(number), 63, '0')), 'vic', 'restricted', 1,"
    " now(), now() FROM numbers(1100)"
)


@pytest.fixture
def many_restricted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, handler_client: _Recording
) -> FieldBoundCH:
    """`handler_client` with `_MANY_RESTRICTED` in the rows, the handler's client one
    that refuses a parameter longer than a form field carries."""
    client = FieldBoundCH(tmp_path, *_ROWS, _MANY_RESTRICTED)
    directory_client = LocalCH(*_ROWS, _MANY_RESTRICTED)
    monkeypatch.setattr(namespace, "get_client", lambda: client)
    monkeypatch.setattr("server.core.ch.get_client", lambda: directory_client)
    return client


@needs_clickhouse
async def test_more_restricted_namespaces_than_one_parameter_carries_are_all_left_out(
    many_restricted: FieldBoundCH,
) -> None:
    """1,103 restricted namespaces the gate refuses a `*` claim, their names longer
    together than one parameter may be: the listing holds the six standard namespaces
    and none of the restricted ones, a walk at three rows a page ends after the second
    page, and each page is one statement. Fails when a parameter is longer than a form
    field, and when a name bound in a later parameter is listed."""
    boss = _caller("boss", "*")
    assert not fits(["crypt", "repo", "vault", *(f"r{i:063d}" for i in range(1100))])
    assert _names(await _list(boss)) == _STANDARD
    assert many_restricted.statements == 1
    assert await _pages(boss, limit=3) == [["ann", "boss", "gil"], ["lister", "mem", "vic"]]
    assert many_restricted.statements == 3


# The statement the handler sends for a list of names that fits one parameter.
_ONE_PARAMETER_TEXT = (
    "SELECT namespace, kind, owner_email, description, tags, active,"
    " conversation_logging_enabled, capture_generation_io, coverage_sweep,"
    " consolidation_enabled, daily_cost_cap_usd, daily_user_cost_cap_usd,"
    " budget_alert_inbox, reminder_inbox, conflict_threshold, retention_days, warm_days,"
    " toString(visibility) AS visibility, curator_mode, review_policy, user_corrections,"
    " link_suggestions, toString(classification) AS classification, created_at, updated_at"
    " FROM loom.namespaces FINAL"
    " WHERE org = {org:String}"
    " AND (NOT startsWith(namespace, {col_prefix:String})"
    " OR namespace IN {col_readable:Array(String)})"
    " AND namespace NOT IN {ns_hidden:Array(String)}"
    " AND active = true"
    " ORDER BY namespace LIMIT {lim:UInt32}"
)


@needs_clickhouse
async def test_names_that_fit_one_parameter_are_one_term_and_read_the_directory_rows_once(
    handler_client: _Recording, tmp_path: Path
) -> None:
    """For the three restricted namespaces of the rows the statement holds one
    `NOT IN` term over the one parameter `ns_hidden`, and answering it reads 14 rows.
    Fails when a short list gains a term, a parameter or a read."""
    assert _names(await _list(_caller("boss", "*"))) == _STANDARD
    ((sql, params),) = handler_client.sent
    assert " ".join(sql.split()) == _ONE_PARAMETER_TEXT
    assert [name for name in params if name.startswith("ns_hidden")] == ["ns_hidden"]
    assert params["ns_hidden"] == ["crypt", "repo", "vault"]
    assert KeptCH(tmp_path, *_ROWS).rows_read(sql, params) == 14


@needs_clickhouse
async def test_a_tag_only_such_a_namespace_carries_answers_as_a_tag_no_namespace_carries(
    handler_client: _Recording,
) -> None:
    """`legal` is on `vault` alone and `code` on `repo` alone. The answer for each equals
    the answer for a tag on no namespace, field by field, and the handler sends one
    statement for each: the same text, whose parameters differ by the tags alone."""
    boss = _caller("boss", "*")
    answers = [
        (await _list(boss, tags=[tag])).model_dump() for tag in ("legal", "code", "nosuchtag")
    ]
    assert answers == [_NO_ROW] * 3
    texts = {sql for sql, _ in handler_client.sent}
    without_tags = [{k: v for k, v in p.items() if k != "tags"} for _, p in handler_client.sent]
    assert len(handler_client.sent) == 3 and len(texts) == 1
    assert without_tags[0] == without_tags[1] == without_tags[2]
    assert [p["tags"] for _, p in handler_client.sent] == [["legal"], ["code"], ["nosuchtag"]]


class _ConfigRestricts:
    """The wired directory, whose repository configuration restricts `names` of org `o`."""

    def __init__(self, wired: Any, *names: str) -> None:
        self._wired, self._names = wired, set(names)

    def restricted_code_namespaces(self, org: str) -> set[str]:
        return set(self._names) if org == "o" else set()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wired, name)


@needs_clickhouse
async def test_a_namespace_restricted_by_the_repository_configuration_alone_is_not_listed(
    handler_client: _Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repository configuration restricts `mem`, whose directory row says
    `standard`. The listing asks the gate, not the row's own column: a caller whose claim
    is every name is not listed `mem`, and the statement leaves it out with the three
    restricted rows."""
    wired = context.directory()
    monkeypatch.setattr(context, "directory", lambda: _ConfigRestricts(wired, "mem"))
    out = await _list(_caller("boss", "*"), active_only=False)
    assert _names(out) == ["ann", "boss", "gil", "lister", "vic"]
    assert [params["ns_hidden"] for _, params in handler_client.sent] == [
        ["crypt", "mem", "repo", "vault"]
    ]


@needs_clickhouse
async def test_a_caller_the_gate_admits_lists_it_whole(handler_client: _Recording) -> None:
    """ann's token names `vault` and she holds a direct grant on it: her listing holds
    its row with every field, and its tag finds it. `repo` and `crypt`, which her token
    does not name, are left out."""
    ann = _caller("ann", "ann", "vault")
    out = await _list(ann, active_only=False)
    assert _names(out) == ["ann", "boss", "gil", "lister", "mem", "vault", "vic"]
    vault = next(row for row in out.rows if row.namespace == "vault")
    assert vault.model_dump(exclude={"created_at", "updated_at"}) == {
        "namespace": "vault",
        "kind": "memory",
        "owner_email": "vic",
        "description": "merger plan",
        "tags": ["legal"],
        "active": True,
        "consolidation_enabled": False,
        "daily_cost_cap_usd": 12.5,
        "daily_user_cost_cap_usd": 0.0,
        "budget_alert_inbox": "vault-alerts",
        "reminder_inbox": "",
        "conflict_threshold": None,
        "retention_days": 30,
        "warm_days": 0,
        "visibility": "private",
        "curator_mode": "off",
        "review_policy": "off",
        "user_corrections": None,
        "link_suggestions": None,
        "classification": "restricted",
    }
    # The dashboard leaves a restricted row out of what an org admin's reach manages.
    assert {r.classification for r in out.rows if r.namespace != "vault"} == {"standard"}
    assert _names(await _list(ann, tags=["legal"])) == ["vault"]
    assert await _pages(ann, limit=3) == [
        ["ann", "boss", "gil"],
        ["lister", "mem", "vault"],
        ["vic"],
    ]


@needs_clickhouse
def test_a_call_repeated_with_one_idempotency_key_runs_the_handler_again(
    handler_client: _Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Behind the real router, two tokens of ann send one body under one key. The token
    that names `vault` lists it; the `*` token, which the restricted gate refuses there,
    is answered by a run of its own, without `vault`. Each call sends the handler's
    statement, and no answer is kept for a later call."""
    served = wire(monkeypatch, [namespace_list_op])
    monkeypatch.setattr(
        bearer_mod, "authenticate_token", AsyncMock(side_effect=lambda _token: served.auth)
    )
    names_vault, star = _caller("ann", "ann", "vault"), _caller("ann", "*")
    with_vault = ["ann", "boss", "gil", "lister", "mem", "vault", "vic"]

    for caller, names in ((names_vault, with_vault), (star, _STANDARD)):
        served.auth = caller
        handler_client.sent.clear()
        answer = served.post(namespace_list_op, {"org": "o"}, "one-key")
        assert answer.status_code == 200, answer.text
        assert [row["namespace"] for row in answer.json()["rows"]] == names
        assert len(handler_client.sent) == 1  # the handler's statement, sent for this call
    assert served.stored == {}


@needs_clickhouse
async def test_with_no_caller_every_namespace_is_listed(handler_client: _Recording) -> None:
    """With auth off the listing holds the restricted namespaces too, and the
    soft-deleted one when it is asked for."""
    assert _names(await _list(None)) == [
        "ann",
        "boss",
        "gil",
        "lister",
        "mem",
        "repo",
        "vault",
        "vic",
    ]
    assert _names(await _list(None, active_only=False)) == [
        "ann",
        "boss",
        "crypt",
        "gil",
        "lister",
        "mem",
        "repo",
        "vault",
        "vic",
    ]
    assert _names(await _list(None, tags=["legal"])) == ["vault"]


def test_an_unread_classification_lists_no_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the restricted set unreadable the answer holds no row and no cursor. Nothing
    is read: neither the caller's collection grants nor the directory rows. The request
    is the server's, and `degraded` says the set was not read."""

    class _Down:
        def restricted_code_namespaces(self, org: str) -> set[str]:
            raise ClassificationUnavailable(org)

    class _NoStatement:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            raise AssertionError(f"a statement was sent: {sql}")

    async def _no_grant_read(auth: Any, org: str) -> list[str]:
        raise AssertionError("the caller's collection grants were read")

    monkeypatch.setattr(context, "directory", lambda: _Down())
    monkeypatch.setattr(namespace, "get_client", lambda: _NoStatement())
    monkeypatch.setattr(sharing, "readable", _no_grant_read)

    async def _answer() -> tuple[NamespaceListOutput, bool, list[str]]:
        request_work.begin()
        degradations.begin()
        out = await _list(_caller("boss", "*"), active_only=False, tags=["legal"])
        return out, fail_closed.answered_unverified(), degradations.current()

    out, the_servers, degraded = asyncio.run(_answer())
    assert out.model_dump() == _NO_ROW
    assert the_servers is True
    assert degraded == ["identity: restricted_unread"]
