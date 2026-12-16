"""`taken_up` answers the namespaces of its input that the caller took up: named by the
token, the caller's own personal collection, held by a live grant `namespace.list_mine`
does not flag new, or inherited from a creator whose own row is not new and not
restricted. A grant alone is its sender's act."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any, cast

import pytest

import server.identity.app.namespace_membership as membership
from server.auth.directory import ClassificationUnavailable
from server.core.principals import personal_name
from server.identity.api.models import NamespaceListMineInput
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

# A person's login: a flat token that names no namespace.
_KIM = principal(namespaces=("*",), subject="kim", service_account=False)
# A client token, which holds no grant unless a row names it.
_TOKEN = principal(namespaces=("*",), subject="sa:t-1")


@pytest.fixture(autouse=True)
def _spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The directory ties `kim` to `kim@acme.dev`; every other subject stands alone."""

    async def _aliases(org: str, subject: str, *, ch: object = None) -> list[str]:
        return ["kim", "kim@acme.dev"] if subject == "kim" else [subject]

    monkeypatch.setattr("server.auth.aliases.subject_aliases", _aliases)


def _creator(monkeypatch: pytest.MonkeyPatch, creator: str | None) -> None:
    """Every client token reads through `creator`'s grants; through nobody's when None."""

    async def _inheriting(org: str, subject: str, *, ch: object = None) -> str | None:
        return creator if subject.startswith("sa:") else None

    monkeypatch.setattr("server.auth.service_accounts.inheriting_creator", _inheriting)


def _tables() -> list[str]:
    return [ddl("namespace_grants"), ddl("namespaces"), ddl("namespace_visits")]


def _grant(
    namespace: str,
    subject: str,
    *,
    by: str,
    at: int = 0,
    status: str = "active",
    left: bool = False,
) -> str:
    """A grant on `namespace` made by `by` at second `at`; revoked when `left`."""
    return (
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at, "
        "granted_by, revoked_at, version, status) VALUES "
        f"('acme', '{namespace}', '{subject}', 'viewer', toDateTime({at}), '{by}', "
        f"{'toDateTime(0)' if left else 'NULL'}, 1, '{status}')"
    )


def _visit(namespace: str, subject: str, *, at: int) -> str:
    return (
        "INSERT INTO loom.namespace_visits (org, namespace, subject, last_seen_at) VALUES "
        f"('acme', '{namespace}', '{subject}', toDateTime({at}))"
    )


def _row(namespace: str, *, is_new: int = 0) -> dict[str, Any]:
    """A membership row as the statement answers it, for the tests no SQL rule decides."""
    return {"namespace": namespace, "role": "viewer", "status": "active", "is_new": is_new}


class _Rows:
    """Answers the membership read with the rows held for the subjects it names."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.rows = rows or {}

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [r for subject in params["subs"] for r in self.rows.get(subject, [])]


class _Down:
    async def query_all(self, sql: str, params: object = None) -> list[dict[str, Any]]:
        raise RuntimeError("clickhouse down")


async def test_token_named_is_taken_up() -> None:
    """Fails when a namespace in the token's claim is dropped, or a `*` claim counts."""
    asked = ["team-other", "team-named", "team-scoped"]
    flat = principal(namespaces=("team-named", "*"), subject="kim", service_account=False)
    with acting_as(flat):
        assert await membership.taken_up("acme", asked, ch=_Rows()) == ["team-named"]
    scoped = principal(namespaces=(), subject="kim", ns_roles=(("team-scoped", "viewer"),))
    with acting_as(scoped):
        assert await membership.taken_up("acme", asked, ch=_Rows()) == ["team-scoped"]
        # The claim settles every namespace asked about, so nothing is read.
        assert await membership.taken_up("acme", ["team-scoped"], ch=_Down()) == ["team-scoped"]
    with acting_as(principal(org="other", namespaces=("team-named",), subject="kim")):
        assert await membership.taken_up("acme", asked, ch=_Rows()) == []


async def test_the_callers_own_personal_collection_is_taken_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an end user's own personal collection, which takes no grant, reads as not
    taken up (My files would never reach the file hook), or when another end user's
    counts."""
    mine, theirs = personal_name("acme", "user:dana"), personal_name("acme", "user:lee")
    _creator(monkeypatch, None)
    with acting_as(principal(namespaces=("*",), subject="user:dana", service_account=False)):
        assert await membership.taken_up("acme", [theirs, mine], ch=_Rows()) == [mine]
        # Owning it settles it, so nothing is read.
        assert await membership.taken_up("acme", [mine], ch=_Down()) == [mine]


@needs_clickhouse
async def test_unvisited_grant_is_not_taken_up() -> None:
    """Fails when another principal's grant with no later visit is answered, or a visit
    under an alias or a grant the subject made is dropped."""
    ch = LocalCH(
        *_tables(),
        _grant("team-unseen", "kim", by="op", at=100),
        _grant("team-stale", "kim", by="op", at=100),
        _visit("team-stale", "kim", at=99),
        _grant("team-seen", "kim", by="op", at=100),
        _visit("team-seen", "kim", at=100),
        # Granted under the email in another case, opened under the login handle.
        _grant("team-alias", "Kim@Acme.dev", by="op", at=100),
        _visit("team-alias", "kim", at=200),
        _grant("team-own", "kim", by="kim", at=100),
        # Another person's namespace, which that person opened.
        _grant("team-lee", "lee", by="lee", at=100),
        _visit("team-lee", "lee", at=200),
    )
    asked = ["team-unseen", "team-stale", "team-seen", "team-alias", "team-own", "team-lee"]
    with acting_as(_KIM):
        taken = await membership.taken_up("acme", asked, ch=ch)
    assert taken == ["team-seen", "team-alias", "team-own"]


@needs_clickhouse
async def test_inherited_rows_use_the_creator_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an inheriting token takes up a namespace its creator never opened, or a
    restricted one."""
    entry = {
        "org": "acme",
        "namespace": "code-acme-private",
        "repo": "acme/private",
        "git_branch": "master",
        "classification": "restricted",
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))

    async def _restricted(org: str) -> frozenset[str]:
        return frozenset({"team-secret"})

    monkeypatch.setattr("server.identity.app.namespace_classification.restricted_set", _restricted)
    ch = LocalCH(
        *_tables(),
        _grant("team-open", "kim", by="op", at=100),
        _visit("team-open", "kim", at=200),
        # Never opened by the creator, though `namespace.list_mine` flags no inherited row new.
        _grant("team-closed", "kim", by="op", at=100),
        _grant("team-secret", "kim", by="kim", at=100),  # restricted by the directory
        _grant("code-acme-private", "kim", by="kim", at=100),  # restricted by its entry
        # The token's own grant, which it opened itself.
        _grant("team-agent", "sa:t-1", by="kim", at=100),
        _visit("team-agent", "sa:t-1", at=200),
    )
    asked = ["team-open", "team-closed", "team-secret", "code-acme-private", "team-agent"]
    with acting_as(_TOKEN):
        _creator(monkeypatch, "kim")
        assert await membership.taken_up("acme", asked, ch=ch) == ["team-open", "team-agent"]
        _creator(monkeypatch, None)  # a token that does not inherit
        assert await membership.taken_up("acme", asked, ch=ch) == ["team-agent"]


async def test_failed_read_raises_and_order_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an error answers a list, or the order differs from the input."""
    rows = [_row("team-a"), _row("team-z"), _row("team-b"), _row("team-c", is_new=1)]
    with acting_as(_KIM):
        with pytest.raises(RuntimeError, match="clickhouse down"):
            await membership.taken_up("acme", ["team-a"], ch=_Down())
        assert await membership.taken_up("acme", [], ch=_Down()) == []  # nothing to read for
        asked = ["team-c", "team-b", "team-d", "team-a"]
        # In the order asked, and never a namespace that was not asked about (`team-z`).
        assert await membership.taken_up("acme", asked, ch=_Rows({"kim": rows})) == [
            "team-b",
            "team-a",
        ]

    async def _unreadable(org: str) -> frozenset[str]:
        raise ClassificationUnavailable("directory down")

    monkeypatch.setattr("server.identity.app.namespace_classification.restricted_set", _unreadable)
    _creator(monkeypatch, "kim")
    # Which inherited namespaces are restricted is unknown: no list is answered.
    with acting_as(_TOKEN), pytest.raises(ClassificationUnavailable):
        await membership.taken_up("acme", ["team-a"], ch=_Rows({"kim": rows}))


@needs_clickhouse
async def test_a_pending_grant_takes_up_nothing() -> None:
    """Fails when a grant that is not active (pending, revoked) is answered."""
    ch = LocalCH(
        *_tables(),
        _grant("team-asked", "kim", by="kim", at=100, status="pending"),
        _grant("team-left", "kim", by="kim", at=100, left=True),
        _visit("team-left", "kim", at=200),
        _grant("team-held", "kim", by="kim", at=100),
    )
    with acting_as(_KIM):
        taken = await membership.taken_up("acme", ["team-asked", "team-left", "team-held"], ch=ch)
    assert taken == ["team-held"]


@needs_clickhouse
async def test_list_mine_and_taken_up_read_one_condition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when, for the same rows, `namespace.list_mine` shows a namespace as not new
    and the helper leaves it out, or the reverse. Each namespace is held by a live grant."""
    ch = LocalCH(
        *_tables(),
        _grant("team-own", "kim", by="kim", at=100),
        _grant("team-seen", "kim@acme.dev", by="op", at=100),
        _visit("team-seen", "kim", at=200),
        _grant("team-unseen", "kim@acme.dev", by="op", at=100),
        # Held under both spellings: the grant the person made stands for the other.
        _grant("team-both", "kim@acme.dev", by="op", at=100),
        _grant("team-both", "kim", by="kim", at=50),
        # Never opened under the email, and asked for under the login handle since.
        _grant("team-asked", "kim@acme.dev", by="op", at=100),
        _grant("team-asked", "kim", by="kim", at=150, status="pending"),
    )
    monkeypatch.setattr(membership, "get_client", lambda: ch)
    with acting_as(_KIM):
        listed = await membership.handle_namespace_list_mine(NamespaceListMineInput(org="acme"))
        shown = {r.namespace: r.is_new for r in listed.rows}
        taken = await membership.taken_up("acme", sorted(shown), ch=ch)
    assert shown == {
        "team-asked": False,
        "team-both": False,
        "team-own": False,
        "team-seen": False,
        "team-unseen": True,
    }
    assert taken == sorted(ns for ns, is_new in shown.items() if not is_new)


async def test_sign_in_off_reads_the_single_users_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when, with no principal, the single user's grant is dropped, or a deployment
    that requires sign-in answers a namespace to nobody."""
    ch = _Rows({"you": [_row("local")], "kim": [_row("team-a")]})
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: False)
    assert await membership.taken_up("acme", ["team-a", "local"], ch=ch) == ["local"]
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    assert await membership.taken_up("acme", ["team-a", "local"], ch=_Down()) == []


# ---- `in_sessions` on `namespace.list_mine` -------------------------------------------


async def _listed(ch: object, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The rows `namespace.list_mine` answers the acting caller."""
    monkeypatch.setattr(membership, "get_client", lambda: ch)
    return (await membership.handle_namespace_list_mine(NamespaceListMineInput(org="acme"))).rows


@needs_clickhouse
async def test_in_sessions_equals_what_the_pack_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a row's `in_sessions` differs from its membership in `taken_up` of the
    same names, as it does when the field is derived from `is_new`: a namespace the token
    names is taken up while its grant is new, and an inherited row is never flagged new."""

    async def _restricted(org: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr("server.identity.app.namespace_classification.restricted_set", _restricted)
    ch = LocalCH(
        *_tables(),
        _grant("team-seen", "kim", by="op", at=100),
        _visit("team-seen", "kim", at=200),
        _grant("team-unseen", "kim", by="op", at=100),
        # Named by the person's token and never opened: new, and taken up.
        _grant("team-named", "kim", by="op", at=100),
    )
    names = ["team-named", "team-seen", "team-unseen"]
    named = principal(namespaces=("team-named", "*"), subject="kim", service_account=False)
    with acting_as(named):
        _creator(monkeypatch, None)
        rows = await _listed(ch, monkeypatch)
        taken = await membership.taken_up("acme", names, ch=ch)
    assert {r.namespace: (r.is_new, r.in_sessions) for r in rows} == {
        "team-named": (True, True),
        "team-seen": (False, True),
        "team-unseen": (True, False),
    }
    assert {r.namespace for r in rows if r.in_sessions} == set(taken)
    # A client token reads the three through its creator: what the creator opened is in its
    # sessions, and the creator's own token naming a namespace takes up nothing for it.
    with acting_as(_TOKEN):
        _creator(monkeypatch, "kim")
        rows = await _listed(ch, monkeypatch)
        taken = await membership.taken_up("acme", names, ch=ch)
    assert {r.namespace: (r.inherited, r.is_new, r.in_sessions) for r in rows} == {
        "team-named": (True, False, False),
        "team-seen": (True, False, True),
        "team-unseen": (True, False, False),
    }
    assert {r.namespace for r in rows if r.in_sessions} == set(taken)


@needs_clickhouse
async def test_a_collection_row_answers_its_take_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a collection row the knowledge fan-out reads answers null, a grant
    someone sent and the caller never opened answers true, or a row nothing reads the
    take-up of (a repository; a collection the fan-out does not read) answers true or
    false."""
    ch = LocalCH(
        *_tables(),
        _grant("col-research", "kim", by="kim", at=100),
        _grant("col-sent", "kim", by="op", at=100),
        _grant("col-opened", "kim", by="op", at=100),
        _visit("col-opened", "kim", at=200),
        _grant("code-acme-app", "kim", by="kim", at=100),
        "INSERT INTO loom.namespaces (org, namespace, kind) VALUES "
        "('acme', 'code-acme-app', 'code')",
        _grant("team-own", "kim", by="kim", at=100),
    )
    with acting_as(_KIM):
        _creator(monkeypatch, None)
        rows = await _listed(ch, monkeypatch)
        assert {r.namespace: (r.kind, r.in_sessions) for r in rows} == {
            "col-research": ("collection", True),
            "col-sent": ("collection", False),
            "col-opened": ("collection", True),
            "code-acme-app": ("code", None),
            "team-own": ("memory", True),
        }
        monkeypatch.setattr(settings, "knowledge_search_fanout_kinds", "memory")
        rows = await _listed(ch, monkeypatch)
    assert {r.namespace: r.in_sessions for r in rows if r.kind == "collection"} == {
        "col-research": None,
        "col-sent": None,
        "col-opened": None,
    }


@needs_clickhouse
async def test_a_visit_takes_up_a_namespace_reached_without_a_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a visit takes up a namespace the caller holds an unopened grant on (the
    visit before the grant), a visit under another spelling of the caller is missed, a
    namespace reached without a grant of the caller counts unvisited, or a visit counts
    for a namespace outside `visited` (what memory reads pass)."""
    ch = LocalCH(
        *_tables(),
        # reached through an ancestor's, a group's or the org's grant: no row of kim's
        _visit("col-child", "kim@acme.dev", at=50),
        # a grant sent after kim's last visit: new, and the visit does not take it up
        _grant("col-sent", "kim", by="op", at=100),
        _visit("col-sent", "kim", at=50),
    )
    asked = ["col-child", "col-unvisited", "col-sent"]
    _creator(monkeypatch, None)
    with acting_as(_KIM):
        assert await membership.taken_up("acme", asked, ch=ch, visited=asked) == ["col-child"]
        assert await membership.taken_up("acme", asked, ch=ch) == []


async def test_document_take_up_reads_the_knowledge_fan_out_with_visits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the document take-up reads another fan-out than the knowledge search's
    kinds, asks it for a cut (a cut reads which namespaces are public), keeps the home
    namespace, or judges the others without their visits."""
    from server.auth.fanout import Fanout

    asked: list[tuple[Any, ...]] = []

    async def _fan_out(org: str, cap: Any = None, kinds: Any = None) -> Fanout:
        asked.append((org, cap, kinds))
        return Fanout(
            org=org,
            namespaces=("home", "col-a", "team-b"),
            cap=cap,
            ordered=False,
            public=frozenset(),
            kinds=kinds,
        )

    async def _taken(org: str, namespaces: Any, **kw: Any) -> list[str]:
        own = kw.get("own")
        if own is not None:
            await own
        asked.append((list(namespaces), list(kw.get("visited", ()))))
        return ["col-a"]

    monkeypatch.setattr("server.auth.fanout.resolve_fanout", _fan_out)
    monkeypatch.setattr(membership, "taken_up", _taken)
    monkeypatch.setattr(membership, "get_client", lambda: _Rows())
    monkeypatch.setattr(settings, "knowledge_search_fanout_kinds", "memory,collection")
    _creator(monkeypatch, None)
    with acting_as(_KIM):
        assert await membership.taken_up_document_namespaces("acme", "home") == ["col-a"]
    assert asked == [
        ("acme", sys.maxsize, "memory,collection"),
        (["col-a", "team-b"], ["col-a", "team-b"]),
    ]


@needs_clickhouse
async def test_a_pending_grant_answers_null(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request that gives no access yet answers `true` or `false`."""
    ch = LocalCH(
        *_tables(),
        _grant("team-asked", "kim", by="kim", at=100, status="pending"),
        _grant("team-unseen", "kim", by="op", at=100),
    )
    with acting_as(_KIM):
        _creator(monkeypatch, None)
        rows = await _listed(ch, monkeypatch)
    assert {r.namespace: (r.status, r.in_sessions) for r in rows} == {
        "team-asked": ("pending", None),
        "team-unseen": ("active", False),
    }


class _CountedRows(_Rows):
    """Counts the reads, and fails each one past `good` when it is set."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]], good: int | None = None) -> None:
        super().__init__(rows)
        self.good = good
        self.reads = 0

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads += 1
        if self.good is not None and self.reads > self.good:
            raise RuntimeError("clickhouse down")
        return await super().query_all(sql, params)


def _held(namespace: str, *, is_new: int = 0) -> dict[str, Any]:
    """`_row` with the column `namespace.list_mine` reads beside it."""
    return {**_row(namespace, is_new=is_new), "joined_at": None}


async def test_a_failed_take_up_read_answers_null_and_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the list raises with the grant read of `taken_up`, a row answers `true`
    or `false` for a state that was not read, or the answer carries no note."""
    from server.observability import degradations

    # The list's own read answers; the next one, the grant read of `taken_up`, fails.
    ch = _CountedRows({"kim": [_held("team-a"), _held("team-b", is_new=1)]}, good=1)
    _creator(monkeypatch, None)
    degradations.begin()
    with acting_as(_KIM):
        rows = await _listed(ch, monkeypatch)
    assert ch.reads == 2
    assert {r.namespace: r.in_sessions for r in rows} == {"team-a": None, "team-b": None}
    assert "namespace.list_mine: in_sessions_unread (RuntimeError)" in degradations.current()


async def test_a_list_of_200_rows_makes_one_take_up_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `taken_up` is called more than once for a list, as once for each row
    would be, or the grants are read more than twice (the list's read and that call's)."""
    names = [f"team-{i:03d}" for i in range(200)]
    asked: list[list[str]] = []
    real = membership.taken_up

    async def _counted(org: str, namespaces: Any, *, ch: Any = None, **kw: Any) -> list[str]:
        asked.append(list(namespaces))
        return await real(org, namespaces, ch=ch, **kw)

    monkeypatch.setattr(membership, "taken_up", _counted)
    _creator(monkeypatch, None)
    ch = _CountedRows({"kim": [_held(ns, is_new=i % 2) for i, ns in enumerate(names)]})
    with acting_as(_KIM):
        rows = await _listed(ch, monkeypatch)
    assert asked == [names]
    assert ch.reads == 2
    assert {r.namespace: r.in_sessions for r in rows} == {
        ns: i % 2 == 0 for i, ns in enumerate(names)
    }


class _Sent(_Rows):
    """`_Rows` that says when the membership read was sent."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(rows)
        self.sent = asyncio.Event()

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sent.set()
        return await super().query_all(sql, params)


async def test_the_callers_grants_are_read_beside_the_fan_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of the caller's grants waits for the fan-out's answer: the
    list of taken-up namespaces then answers after both reads in turn, and the taken-up
    reads of a search start that much later."""
    from server.auth.fanout import Split

    ch = _Sent({"kim": [_row("team-seen"), _row("team-new", is_new=1)]})

    async def _fan_out(org: str, namespace: str, scope: str, **_: Any) -> Split:
        # Answers only once the grants read was sent.
        async with asyncio.timeout(2):
            await ch.sent.wait()
        return Split(["home", "team-seen", "team-new", "team-ungranted"], [])

    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", _fan_out)
    monkeypatch.setattr(membership, "get_client", lambda: ch)
    _creator(monkeypatch, None)
    with acting_as(_KIM):
        assert await membership.taken_up_memory_namespaces("acme", "home") == ["team-seen"]


async def test_a_fan_out_with_no_other_namespace_answers_none_and_leaves_no_read_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the grants read sent beside the fan-out outlives a fan-out that named
    no other namespace or failed, or when its own failure then fails the list."""
    from server.auth.fanout import Split

    stopped: list[str] = []

    class _Stuck:
        async def query_all(self, sql: str, params: object = None) -> list[dict[str, Any]]:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.append("grants")
                raise
            return []

    answers: list[Any] = [Split(["home"], []), RuntimeError("fan-out unread")]

    async def _fan_out(org: str, namespace: str, scope: str, **_: Any) -> Split:
        await asyncio.sleep(0)  # the grants read is sent meanwhile
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return cast(Split, answer)

    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", _fan_out)
    monkeypatch.setattr(membership, "get_client", lambda: _Stuck())
    with acting_as(_KIM):
        assert await membership.taken_up_memory_namespaces("acme", "home") == []
        assert stopped == ["grants"]
        with pytest.raises(RuntimeError, match="fan-out unread"):
            await membership.taken_up_memory_namespaces("acme", "home")
        assert stopped == ["grants", "grants"]
        monkeypatch.setattr(membership, "get_client", lambda: _Down())
        answers.append(Split(["home"], []))
        assert await membership.taken_up_memory_namespaces("acme", "home") == []
