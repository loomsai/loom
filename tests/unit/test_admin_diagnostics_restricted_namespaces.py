"""The platform-admin diagnostics and a restricted namespace, on clickhouse-local against
the real tables.

`events.tail`, `budget.violations`, `consumers` (its rows, its outcome feedback and its
tagging) and `fleet.cost` grouped by namespace or agent leave out the rows of each
restricted namespace the restricted gate refuses the caller at viewer, in their
statements: before a group, a sum or a limit. The rows are matched as `(org, namespace)`,
so a standard namespace of the same name in another org stays. `fleet.cost` grouped by
org and `audit.summary` naming no namespace count every row; `audit.summary` naming such
a namespace counts none of it. A caller the gate admits reads the rows. A restricted set
that cannot be read in one org answers 503. With auth off nothing is left out.

A diagnostic reads the restricted rows of the orgs it spans in one statement, and binds an
org list longer than one parameter carries in as many parameters as it needs."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.code.domain.index.repos as repos
import server.identity.app.namespace_classification as nc
from server.auth import aliases, authz, scim, tenancy
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import mint_token, verify_token
from server.core.ch_params import fits
from server.core.errors import (
    BackendUnavailableError,
    OrgSuspendedError,
    register_exception_handler,
)
from server.insights.app import admin_routes
from server.insights.store import admin as admin_repo
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# `vault` is restricted in `acme` and standard in `globex`; `crypt` is restricted in
# `globex`. Oldest event first: the two newest are the restricted namespaces'.
_PLACES = (
    ("acme", "triage"),
    ("globex", "web"),
    ("globex", "vault"),
    ("globex", "crypt"),
    ("acme", "vault"),
)
_RESTRICTED = {"acme": frozenset({"vault"}), "globex": frozenset({"crypt"})}
_HIDDEN = {("acme", "vault"), ("globex", "crypt")}
_READABLE = sorted(set(_PLACES) - _HIDDEN)
_TABLES = ("agent_events", "agent_events_private", "audit_log", "events", "code_search_outcome")
_HOUR = {"since_seconds": 3600}
# The classification readers, which the `state` fixture stands in for.
_READERS = {"restricted_set": nc.restricted_set, "restricted_sets": nc.restricted_sets}


def _inserts() -> list[str]:
    """One request event, one audit row, one budget violation and one outcome row in each
    place, each named after its place."""
    violation = json.dumps({"operation": "memory.get"})
    out = []
    for age, (org, ns) in enumerate(reversed(_PLACES), start=1):
        name = f"{org}-{ns}"
        out += [
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, operation, kind,"
            " consumer, upstream_cost_usd, request_id)"
            f" VALUES (now64(3) - INTERVAL {age} MINUTE, '{org}', '{ns}', '{name}-agent',"
            f" 'memory.get', 'request', '{name}-bot', 1.25, 'req-{name}')",
            "INSERT INTO loom.audit_log (ts, org, namespace, event_type)"
            f" VALUES (now64(3), '{org}', '{ns}', 'memory.deleted')",
            "INSERT INTO loom.events (kind, org, namespace, payload)"
            f" VALUES ('budget_violation', '{org}', '{ns}', '{violation}')",
            "INSERT INTO loom.code_search_outcome (ts, org, namespace, source, action)"
            f" VALUES (now(), '{org}', '{ns}', '{name}-hook', 'opened_file')",
        ]
    return out


class _Recording:
    """A client that keeps the parameters of each statement it is sent, then runs it."""

    def __init__(self, ch: KeptCH) -> None:
        self.ch = ch
        self.sent: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None) -> Any:
        self.sent.append(dict(params or {}))
        return await self.ch.query_all(sql, params)


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Auth on, the rows of `_PLACES` behind the admin store, and the restricted gate's
    inputs: `restricted` by org, `unread` the orgs whose restricted set cannot be read,
    `asked` the orgs it was read for, `grants` by (org, namespace, subject),
    `grants_unread` to fail the grant read, `repositories` the configured code entries,
    `held` what the cell check raises for an org, and `sent` the parameters of each
    statement the admin store sent."""
    client = _Recording(KeptCH(tmp_path, *(ddl(t) for t in _TABLES), *_inserts()))
    state: dict[str, Any] = {
        "restricted": dict(_RESTRICTED),
        "unread": set(),
        "asked": [],
        "grants": {},
        "grants_unread": False,
        "repositories": [],
        "held": {},
        "sent": client.sent,
    }

    async def restricted_set(org: str) -> frozenset[str]:
        state["asked"].append(org)
        if org in state["unread"]:
            raise ClassificationUnavailable("the directory cannot be read")
        return state["restricted"].get(org, frozenset())

    async def restricted_sets(orgs: list[str]) -> dict[str, frozenset[str]]:
        return {org: await restricted_set(org) for org in orgs}

    async def read_grant(org: str, namespace: str, spellings: list[str]) -> Role | None:
        if state["grants_unread"]:
            raise RuntimeError("the grant read failed")
        return state["grants"].get((org, namespace, spellings[0]))

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    async def admits(auth: Any, *, org: str | None = None) -> bool:
        return False

    async def ensure_held(org: str | None, auth: Any) -> None:
        if org in state["held"]:
            raise state["held"][org]

    def entry(org: str, namespace: str) -> Any:
        found = (c for c in state["repositories"] if (c.org, c.namespace) == (org, namespace))
        return next(found, None)

    monkeypatch.setattr(admin_repo, "_default_client", lambda: client)
    monkeypatch.setattr(nc, "restricted_set", restricted_set)
    monkeypatch.setattr(nc, "restricted_sets", restricted_sets)
    monkeypatch.setattr(nc, "_cache", {})
    monkeypatch.setattr(repos, "config_entries", lambda: list(state["repositories"]))
    monkeypatch.setattr(repos, "config_entry", entry)
    monkeypatch.setattr(authz, "read_grant_role", read_grant)
    monkeypatch.setattr(aliases, "subject_aliases", spellings)
    monkeypatch.setattr(scim, "refuses_auth", admits)
    monkeypatch.setattr(tenancy, "ensure_held", ensure_held)
    monkeypatch.setattr(settings, "restricted_serve", True)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    return state


def _token(*namespaces: str) -> str:
    """A platform admin of `acme` named `ops`, on a `*` claim unless it names namespaces."""
    return mint_token(
        subject="ops", org="acme", namespaces=list(namespaces or ("*",)), roles=["platform_admin"]
    )


def _post(route: str, body: dict[str, Any], token: str | None = "") -> Any:
    """The route's answer for the `*` platform admin, for `token`, or (None) with no
    bearer."""
    app = FastAPI()
    app.include_router(admin_routes.admin_router)
    register_exception_handler(app)
    headers = {} if token is None else {"Authorization": f"Bearer {token or _token()}"}
    return TestClient(app).post(f"/v1/admin/{route}", json=body, headers=headers)


def _rows(route: str, body: dict[str, Any], token: str | None = "") -> list[dict[str, Any]]:
    answer = _post(route, body, token)
    assert answer.status_code == 200, answer.text
    return list(answer.json()["rows"])


def _tail(body: dict[str, Any], token: str | None = "") -> list[tuple[str, str]]:
    """(org, namespace) of each row `events.tail` lists, newest first."""
    rows = _rows("events.tail", {**_HOUR, **body}, token)
    for r in rows:  # a listed row names its own place and nothing of another
        assert r["request_id"] == f"req-{r['org']}-{r['namespace']}"
    return [(r["org"], r["namespace"]) for r in rows]


# ---- the refused caller ----------------------------------------------------------


def test_events_tail_leaves_out_the_restricted_namespaces_the_gate_refuses(state) -> None:
    assert sorted(_tail({})) == _READABLE


def test_events_tail_naming_a_refused_namespace_answers_as_for_one_with_no_events(state) -> None:
    assert _tail({"org": "acme", "namespace": "vault"}) == _tail({"namespace": "nosuch"}) == []
    # The pair is matched: the standard namespace of that name in another org is listed.
    assert _tail({"namespace": "vault"}) == [("globex", "vault")]


def test_events_tail_fills_its_limit_with_rows_the_caller_may_read(state) -> None:
    """The two newest events are the restricted namespaces': a page of two holds the two
    newest of the others."""
    assert _tail({"limit": 2}) == [("globex", "vault"), ("globex", "web")]


def test_budget_violations_count_only_the_namespaces_the_caller_may_read(state) -> None:
    answer = _post("budget.violations", _HOUR)
    assert answer.status_code == 200, answer.text
    out = answer.json()
    assert {r["namespace"]: r["violations"] for r in out["rows"]} == {
        "triage": 1,
        "web": 1,
        "vault": 1,  # globex's alone
    }
    assert out["total_violations"] == 3


@pytest.mark.parametrize("group_by", ["namespace", "agent"])
def test_fleet_cost_by_namespace_or_agent_leaves_out_the_refused_namespaces(
    state, group_by: str
) -> None:
    rows = _rows("fleet.cost", {**_HOUR, "group_by": group_by})
    keyed = {r["key"]: (r["total_cost_usd"], r["total_calls"]) for r in rows}
    names = (
        {ns for _, ns in _READABLE}
        if group_by == "namespace"
        else {f"{org}-{ns}-agent" for org, ns in _READABLE}
    )
    # `vault` sums globex's event alone.
    assert keyed == {name: (1.25, 1) for name in names}


def test_fleet_cost_by_org_is_whole_and_asks_for_no_restricted_set(state) -> None:
    rows = _rows("fleet.cost", {**_HOUR, "group_by": "org"})
    assert {r["key"]: (r["total_cost_usd"], r["total_calls"]) for r in rows} == {
        "acme": (2.5, 2),
        "globex": (3.75, 3),
    }
    assert state["asked"] == []


def test_consumers_leave_out_the_refused_namespaces_rows_outcomes_and_tagging(state) -> None:
    answer = _post("consumers", {"windows_seconds": [3600]})
    assert answer.status_code == 200, answer.text
    (window,) = answer.json()["windows"]
    readable = [f"{org}-{ns}" for org, ns in _READABLE]
    calls = {r["consumer"]: (r["calls"], r.get("outcome_rows") or 0) for r in window["rows"]}
    assert calls == {
        **{f"{name}-bot": (1, 0) for name in readable},
        **{f"{name}-hook": (0, 1) for name in readable},
    }
    assert sorted((t["org"], t["agent"]) for t in window["tagging"]) == sorted(
        (org, f"{org}-{ns}-agent") for org, ns in _READABLE
    )


def test_audit_summary_naming_a_refused_namespace_counts_none_of_it(state) -> None:
    def counts(body: dict[str, Any]) -> dict[str, int]:
        return {r["event_type"]: r["count"] for r in _rows("audit.summary", {**_HOUR, **body})}

    assert counts({"org": "acme", "namespace": "vault"}) == counts({"namespace": "nosuch"}) == {}
    # Naming no org, the name counts the org in which the gate does not refuse it.
    assert counts({"namespace": "vault"}) == {"memory.deleted": 1}
    assert counts({"namespace": "triage"}) == {"memory.deleted": 1}
    # Naming no namespace, the counts are whole, and no restricted set is asked for.
    state["asked"].clear()
    assert counts({}) == {"memory.deleted": len(_PLACES)}
    assert state["asked"] == []


# ---- the caller the gate admits ----------------------------------------------------


def test_a_caller_the_gate_admits_reads_the_namespaces_rows(state) -> None:
    """A token that names the namespace, whose role reaches viewer and whose own subject
    holds a live direct grant, is admitted; the same grant under a `*` claim is not."""
    state["grants"][("acme", "vault", "ops")] = Role.VIEWER
    assert sorted(_tail({}, _token("ops", "vault"))) == sorted([*_READABLE, ("acme", "vault")])
    assert _tail({"org": "acme", "namespace": "vault"}, _token("ops", "vault")) == [
        ("acme", "vault")
    ]
    assert sorted(_tail({})) == _READABLE


def test_a_token_that_names_the_namespace_reads_none_of_it_without_a_grant(state) -> None:
    """Naming the namespace is one of the gate's two factors: with no direct grant stored
    for the token's subject, the caller reads what the `*` claim reads."""
    assert sorted(_tail({}, _token("ops", "vault"))) == _READABLE


def test_with_restricted_reads_switched_off_the_admitted_caller_lists_none_of_it(
    state, monkeypatch: pytest.MonkeyPatch
) -> None:
    state["grants"][("acme", "vault", "ops")] = Role.VIEWER
    monkeypatch.setattr(settings, "restricted_serve", False)
    assert sorted(_tail({}, _token("ops", "vault"))) == _READABLE


def test_a_grant_that_cannot_be_read_hides_its_namespace(state) -> None:
    state["grants"][("acme", "vault", "ops")] = Role.VIEWER
    state["grants_unread"] = True
    assert sorted(_tail({}, _token("ops", "vault"))) == _READABLE


# ---- what cannot be told -----------------------------------------------------------


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("events.tail", _HOUR),
        ("budget.violations", _HOUR),
        ("consumers", {"windows_seconds": [3600]}),
        ("fleet.cost", {**_HOUR, "group_by": "namespace"}),
        ("audit.summary", {**_HOUR, "namespace": "vault"}),
    ],
)
def test_a_restricted_set_unread_in_one_org_answers_503(
    state, route: str, body: dict[str, Any]
) -> None:
    state["unread"].add("globex")
    answer = _post(route, body)
    assert answer.status_code == 503, answer.text
    assert not {"rows", "windows"} & set(answer.json())


async def test_a_restricted_repository_is_read_while_the_cell_holds_its_org(state) -> None:
    """A platform admin reads a registered repository. One whose org the cell check
    refuses is hidden with nothing raised; a check that cannot tell is raised."""
    state["restricted"] = {"acme": frozenset({"vault"})}
    state["repositories"] = [
        SimpleNamespace(org="globex", namespace="crypt", classification="restricted")
    ]
    caller = verify_token(_token())
    orgs = ["acme", "globex"]
    assert await admin_routes.hidden_namespaces(caller, orgs) == [("acme", "vault")]
    state["held"]["globex"] = OrgSuspendedError("globex", "suspended")
    assert await admin_routes.hidden_namespaces(caller, orgs) == sorted(_HIDDEN)
    state["held"]["globex"] = BackendUnavailableError("the cell cannot tell")
    with pytest.raises(BackendUnavailableError):
        await admin_routes.hidden_namespaces(caller, orgs)


async def test_the_helper_asks_nothing_with_no_caller_or_no_org(state) -> None:
    assert await admin_routes.hidden_namespaces(None, ["acme", "globex"]) == []
    assert await admin_routes.hidden_namespaces(verify_token(_token()), []) == []
    assert await admin_routes.hidden_namespaces(verify_token(_token()), None) == []
    assert state["asked"] == []


# ---- the statements ----------------------------------------------------------------


def test_every_statement_that_binds_orgs_binds_the_hidden_pairs(state) -> None:
    """The pair list rides beside the orgs on each statement, the empty list included."""
    for route, body in (
        ("events.tail", _HOUR),
        ("budget.violations", _HOUR),
        ("consumers", {"windows_seconds": [3600]}),
        ("fleet.cost", {**_HOUR, "group_by": "agent"}),
        ("fleet.cost", {**_HOUR, "group_by": "org"}),
    ):
        state["sent"].clear()
        assert _post(route, body).status_code == 200
        scoped = [p for p in state["sent"] if "orgs" in p]
        assert scoped, route
        whole = route == "fleet.cost" and body["group_by"] == "org"
        for params in scoped:
            assert params["orgs"] == ["acme", "globex"]
            assert sorted(map(tuple, params["ns_hidden"])) == ([] if whole else sorted(_HIDDEN))


async def test_more_hidden_pairs_than_one_parameter_carries_are_bound_in_parameters_that_fit(
    tmp_path: Path,
) -> None:
    """1,102 hidden pairs, a list longer than one parameter may be, on a client that
    refuses a longer parameter: `events_tail`, which builds its own terms, and
    `budget_violations`, which takes the shared filter, read both orgs and leave out the
    first hidden pair and the last. Fails when the pair list is bound whole, and when a
    statement reads part of it."""
    orgs = ["acme", "globex"]
    hidden = [
        ("acme", "vault"),
        *(("acme", f"m{i:063d}") for i in range(1100)),
        ("globex", "crypt"),
    ]
    assert not fits(hidden)
    ch = FieldBoundCH(tmp_path, *(ddl(t) for t in _TABLES), *_inserts())

    tail = await admin_repo.events_tail(3600, 10, orgs=orgs, hidden=hidden, ch=ch)
    assert sorted((r["org"], r["namespace"]) for r in tail) == _READABLE
    violations = await admin_repo.budget_violations(3600, 10, orgs=orgs, hidden=hidden, ch=ch)
    assert sorted(r["namespace"] for r in violations) == ["triage", "vault", "web"]
    assert {r["namespace"]: r["violations"] for r in violations}["vault"] == 1  # globex's
    assert ch.statements == 2


# ---- the restricted rows of several orgs ---------------------------------------------


class _Directory:
    """A directory client that keeps the parameters of each statement it is sent and
    answers the restricted or closed rows of the orgs they name; `down` fails the read."""

    def __init__(self) -> None:
        self.rows: dict[str, list[tuple[str, bool, bool]]] = {}
        self.sent: list[dict[str, Any]] = []
        self.down = False

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sent.append(dict(params))
        if self.down:
            raise RuntimeError("the directory is down")
        return [
            {"org": org, "namespace": ns, "restricted": restricted, "closed": closed}
            for org in _orgs_of(params)
            for ns, restricted, closed in self.rows.get(org, ())
        ]


def _orgs_of(params: dict[str, Any]) -> list[str]:
    """The orgs a directory statement binds, in one parameter or in several."""
    return [org for part in params.values() for org in ([part] if isinstance(part, str) else part)]


@pytest.fixture
def directory(state, monkeypatch: pytest.MonkeyPatch) -> _Directory:
    """The classification readers themselves behind `state`, with no snapshot, on a
    directory client that records."""
    client = _Directory()
    for name, reader in _READERS.items():
        monkeypatch.setattr(nc, name, reader)
    monkeypatch.setattr(nc, "_closed", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    return client


async def test_a_diagnostic_reads_the_restricted_rows_of_its_orgs_in_one_statement(
    directory: _Directory,
) -> None:
    """One statement names every org that has no snapshot, however many they are. A second
    diagnostic inside the snapshot's lifetime sends none, and neither does the gate's read
    of an org, one the statement answered no row for included. A diagnostic over those
    orgs and one more names that one alone, and answers the pairs of them all."""
    caller = verify_token(_token())
    for count in (1, 10, 100):
        nc.reset()
        orgs = [f"org{i:03d}" for i in range(count)]
        # Every other org holds a restricted namespace and a closed one; the rest none.
        directory.rows = {org: [("vault", True, False), ("club", False, True)] for org in orgs[::2]}
        directory.sent.clear()
        hidden = await admin_routes.hidden_namespaces(caller, orgs)
        assert len(directory.sent) == 1
        assert _orgs_of(directory.sent[0]) == orgs
        assert hidden == [(org, "vault") for org in orgs[::2]]
        assert await admin_routes.hidden_namespaces(caller, orgs) == hidden
        for org in orgs:
            held = {"vault"} if org in directory.rows else set()
            assert await nc.restricted_set(org) == held
            assert nc.may_be_closed(org, "club") is (org in directory.rows)
        assert len(directory.sent) == 1
        # An org with no snapshot beside the fresh ones; it sorts before them.
        directory.rows["added"] = [("vault", True, False)]
        assert await admin_routes.hidden_namespaces(caller, [*orgs, "added"]) == [
            ("added", "vault"),
            *hidden,
        ]
        assert len(directory.sent) == 2 and _orgs_of(directory.sent[-1]) == ["added"]


async def test_a_failed_read_serves_the_last_snapshots_or_answers_503_after_one_statement(
    directory: _Directory,
) -> None:
    """With the directory down, a diagnostic reads its orgs in one statement and answers
    from their lapsed snapshots; an org that has none answers 503 after that one
    statement, with no check started. The failed read keeps no snapshot for that org: once
    the directory reads again, one statement names it with the lapsed ones."""
    caller = verify_token(_token())
    orgs = [f"org{i:02d}" for i in range(10)]
    for org in orgs:
        nc._cache[org] = (0.0, frozenset({"vault"}))  # lapsed
    directory.down = True
    assert await admin_routes.hidden_namespaces(caller, orgs) == [(org, "vault") for org in orgs]
    # The diagnostic's statement names every org; each later one is the gate's own read of
    # the org it is asked about, which a lapsed snapshot sends.
    assert _orgs_of(directory.sent[0]) == orgs
    assert all(set(params) == {"org"} for params in directory.sent[1:])

    directory.sent.clear()
    with pytest.raises(BackendUnavailableError):
        await admin_routes.hidden_namespaces(caller, [*orgs, "unseen"])
    assert len(directory.sent) == 1
    assert "unseen" not in nc._cache and "unseen" not in nc._closed

    directory.sent.clear()
    directory.down = False
    directory.rows = {"unseen": [("vault", True, False)]}
    every = [*orgs, "unseen"]
    assert await admin_routes.hidden_namespaces(caller, every) == [("unseen", "vault")]
    assert [_orgs_of(params) for params in directory.sent] == [every]


_NAMESPACE_ROWS = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, classification, join_policy,"
    " updated_at) VALUES"
    " ('acme', 'vault', '', 'restricted', 'inherit', '2026-01-01 00:00:00'),"
    " ('acme', 'club', '', 'standard', 'closed', '2026-01-01 00:00:00'),"
    " ('acme', 'reopened', '', 'restricted', 'closed', '2026-01-01 00:00:00'),"
    " ('globex', 'crypt', '', 'restricted', 'closed', '2026-01-01 00:00:00'),"
    " ('globex', 'vault', '', 'standard', 'inherit', '2026-01-01 00:00:00'),"
    " ('initech', 'web', '', 'standard', 'inherit', '2026-01-01 00:00:00')",
    # A newer version of the row: neither restricted nor closed any more.
    "INSERT INTO loom.namespaces (org, namespace, owner_email, classification, join_policy,"
    " updated_at) VALUES ('acme', 'reopened', '', 'standard', 'inherit', '2026-01-02 00:00:00')",
)


async def test_the_rows_of_several_orgs_fold_as_each_org_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On the directory table: the statement that reads several orgs answers each org the
    restricted and the closed names its own statement answers, from the newest version of
    each row, and an org with no such row an empty set."""
    ch = KeptCH(tmp_path, ddl("namespaces"), *_NAMESPACE_ROWS)
    monkeypatch.setattr(nc, "_cache", {})
    monkeypatch.setattr(nc, "_closed", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    orgs = ["acme", "globex", "initech"]
    names = ("vault", "club", "reopened", "crypt", "web")

    def closed() -> set[tuple[str, str]]:
        return {(org, ns) for org in orgs for ns in names if nc.may_be_closed(org, ns)}

    together = await nc.restricted_sets(orgs)
    closed_together = closed()
    nc.reset()
    alone = {org: await nc.restricted_set(org) for org in orgs}
    assert together == alone
    assert together == {"acme": {"vault"}, "globex": {"crypt"}, "initech": set()}
    assert closed_together == closed() == {("acme", "club"), ("globex", "crypt")}


async def test_an_org_list_longer_than_one_parameter_is_bound_in_parameters_that_fit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An org list longer than one parameter may be, on a client that refuses a longer
    parameter: `events_tail`, which builds its own terms, and `budget_violations`, which
    takes the shared filter, read the rows of the first org and of the last, and so does
    the read of the restricted rows. Fails when the list is bound whole, and when a
    statement reads part of it."""
    orgs = ["acme", *(f"o{i:015d}" for i in range(3300)), "globex"]
    assert not fits(orgs)
    ch = FieldBoundCH(
        tmp_path, *(ddl(t) for t in _TABLES), ddl("namespaces"), *_inserts(), *_NAMESPACE_ROWS
    )

    tail = await admin_repo.events_tail(3600, 10, orgs=orgs, ch=ch)
    assert sorted((r["org"], r["namespace"]) for r in tail) == sorted(_PLACES)
    violations = await admin_repo.budget_violations(3600, 10, orgs=orgs, ch=ch)
    assert {r["namespace"]: r["violations"] for r in violations} == {
        "triage": 1,
        "web": 1,
        "vault": 2,  # acme's and globex's
        "crypt": 1,
    }

    monkeypatch.setattr(nc, "_cache", {})
    monkeypatch.setattr(nc, "_closed", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    wide = ["acme", *(f"{i:04d}".ljust(64, "o") for i in range(2000)), "globex"]
    assert not fits(wide)
    sets = await nc.restricted_sets(wide)
    assert {org: names for org, names in sets.items() if names} == {
        "acme": {"vault"},
        "globex": {"crypt"},
    }
    assert sorted(sets) == sorted(wide)
    assert ch.statements == 3


def test_with_auth_off_nothing_is_left_out(state, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    # A call that names no org binds neither list.
    assert sorted(_tail({}, None)) == sorted(_PLACES)
    assert not any({"orgs", "ns_hidden"} & set(p) for p in state["sent"])
    # A call that names an org binds it, and an empty pair list beside it.
    state["sent"].clear()
    assert sorted(_tail({"org": "acme"}, None)) == [("acme", "triage"), ("acme", "vault")]
    assert [(p["orgs"], p["ns_hidden"]) for p in state["sent"]] == [(["acme"], [])]
    assert state["asked"] == []
