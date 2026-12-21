"""A namespace's release removes the namespace from every bot of its org registered on
it, a disabled one included, and leaves each bot's state and `updated_by` as they were.
Under the bot's lock the release reads the saved row again and rewrites it only while
the bot is in the released namespace's org and names the namespace. A release stopped
while it saves a bot keeps that bot's claim, and the namespace's, until the save has
answered, and leaves both to expire when the save is itself cut off, at the claims' end
or by a stop that does not wait for it."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import grant_claims, machines, oauth, revocation
from server.auth.jwt import mint_token, verify_token
from server.core import shielded
from server.core.errors import BackendUnavailableError, GrantBusyError
from server.identity.app import account_admin, admin_account_routes, claim_release
from server.identity.store import namespaces
from tests.unit.claims_fake import MemoryClaims
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_KEY = machines.generate_key()[1].decode()


class _Tables:
    """`loom.machine_identities` as version rows, answered newest per name, and
    `loom.namespaces` as one row a name. A read is routed by its SQL text and keeps only
    active rows when the text asks for them."""

    def __init__(self) -> None:
        self.bot_rows: list[dict[str, Any]] = []
        self.directory: dict[tuple[str, str], dict[str, Any]] = {}

    def namespace(self, org: str, name: str, *, owner: str = "owner", active: bool = True) -> None:
        self.directory[(org, name)] = {
            "org": org,
            "namespace": name,
            "owner_email": owner,
            "contact_email": "",
            "password_hash": "",
            "tags": [],
            "description": "",
            "active": active,
            "updated_at": datetime(2026, 1, 1),
        }

    def _bots(self) -> list[dict[str, Any]]:
        newest: dict[str, dict[str, Any]] = {}
        for row in sorted(self.bot_rows, key=lambda r: r["version"]):
            newest[row["name"]] = row
        return [newest[name] for name in sorted(newest)]

    def bot(self, name: str) -> dict[str, Any]:
        """The saved row of bot `name`, active or disabled."""
        (row,) = [r for r in self._bots() if r["name"] == name]
        return row

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        params = params or {}
        if "max(version)" in sql:  # `next_version`
            return [{"v": len(self.bot_rows) + 1}]
        if machines.TABLE in sql:
            rows = self._bots()
            if "active = 1" in sql:
                rows = [r for r in rows if r["active"]]
            if "name = {name:String}" in sql:
                rows = [r for r in rows if r["name"] == params["name"]]
            if "org = {org:String}" in sql:
                rows = [r for r in rows if r["org"] == params["org"]]
            if "arrayExists" in sql:
                rows = [r for r in rows if params["ns"] in [ns for ns, _ in r["ns_roles"]]]
            return [{**r, "has_key": int(bool(r["public_keys"]))} for r in rows]
        if "loom.namespaces" in sql:
            rows = [r for (org, _), r in self.directory.items() if org == params["org"]]
            if "namespace = {ns:String}" in sql:
                rows = [r for r in rows if r["namespace"] == params["ns"]]
            if "{names:Array(String)}" in sql:
                rows = [r for r in rows if r["namespace"] in params["names"]]
            if "AND active" in sql:
                rows = [r for r in rows if r["active"]]
            return [dict(r) for r in rows]
        if "loom.namespace_grants" in sql or "loom.sso_links" in sql:
            return []  # the namespace holds no grant and no SSO link
        raise AssertionError(f"no stand-in for: {sql}")

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        for row in rows:
            if table == machines.TABLE:
                self.bot_rows.append(dict(row))
            elif table == "loom.namespaces":
                self.directory[(row["org"], row["namespace"])] = dict(row)
            # any other table (the grant cache's watermark) is not read back here


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Org `acme` with the active namespaces `payroll` and `triage`, and org `globex`
    with `payroll`. `state["ended"]` holds each (subject, by, reason) whose tokens were
    ended and `state["tables"]` the two tables."""
    from server.insights.app import admin_routes
    from server.observability import audit

    tables = _Tables()
    for org, name in (("acme", "payroll"), ("acme", "triage"), ("globex", "payroll")):
        tables.namespace(org, name)
    state: dict[str, Any] = {"tables": tables, "ended": []}

    async def end_tokens(subject: str, *, by: str, reason: str) -> datetime:
        state["ended"].append((subject, by, reason))
        return datetime.now(UTC)

    async def nothing(*a: Any, **kw: Any) -> None:
        return None

    async def none_revoked(*a: Any, **kw: Any) -> bool:
        return False

    async def emit(event_type: str, **row: Any) -> str:
        return ""

    monkeypatch.setattr(machines, "get_client", lambda: tables)
    monkeypatch.setattr(claim_release, "get_client", lambda: tables)
    monkeypatch.setattr(namespaces, "_default_client", lambda: tables)
    monkeypatch.setattr(account_admin, "end_tokens", end_tokens)
    monkeypatch.setattr(revocation, "wait_out", nothing)
    monkeypatch.setattr(revocation, "revoked_outright", none_revoked)
    monkeypatch.setattr(revocation, "subjects_revoked", none_revoked)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(claim_release.grant_cache, "changed", nothing)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    return state


async def _create(
    name: str, roles: list[str], *, by: str, org: str = "acme", replace: bool = False
) -> None:
    bot = account_admin.bot_from(name=name, org=org, namespace_roles=roles, public_key_pem=_KEY)
    await account_admin.create_bot(bot, by=by, replace=replace)


async def _two_bots() -> None:
    """`ci-live`, active, and `ci-old`, disabled by another operator; both name `payroll`."""
    await _create("ci-live", ["payroll=writer", "triage=writer"], by="admin:ops")
    await _create("ci-old", ["payroll=writer", "triage=viewer"], by="admin:ops")
    assert await account_admin.disable_bot("ci-old", by="admin:ops2")


async def _release(namespace: str = "payroll", *, by: str = "nsadmin") -> Any:
    return await claim_release.release_claim(
        org="acme", namespace=namespace, reason="", actor_subject=by
    )


def _listed() -> dict[str, dict[str, Any]]:
    """The bots as `POST /v1/admin/bots.list` answers a platform admin, by name."""
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    token = mint_token(subject="ops", org="acme", namespaces=["*"], roles=["platform_admin"])
    answer = TestClient(app).post(
        "/v1/admin/bots.list", headers={"Authorization": f"Bearer {token}"}
    )
    assert answer.status_code == 200, answer.text
    return {b["name"]: b for b in answer.json()["bots"]}


def _names_as_read(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> None:
    """The release's read of the bots' names answers `names`: the read ran before the
    write the test then makes, which lands before the bot's lock is taken."""

    async def naming(org: str, namespace: str, **kw: Any) -> list[str]:
        return list(names)

    monkeypatch.setattr(machines, "naming", naming)


async def test_a_release_drops_the_namespace_from_a_disabled_bot_and_leaves_it_disabled(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _two_bots()
    # A bot of another org, registered on that org's namespace of the same name.
    await _create("gx", ["payroll=writer"], by="admin:gops", org="globex")
    world["ended"].clear()
    out = await _release()
    assert out is not None and out.released
    listed = _listed()
    assert listed["ci-old"]["namespace_roles"] == ["triage=viewer"]
    assert listed["ci-old"]["active"] is False
    assert await machines.get("ci-old") is None  # its proofs stay refused
    assert listed["ci-live"]["namespace_roles"] == ["triage=writer"]
    assert listed["ci-live"]["active"] is True
    # The other org's bot keeps its namespace, its state and the operator who registered it.
    assert (listed["gx"]["org"], listed["gx"]["namespace_roles"]) == ("globex", ["payroll=writer"])
    assert (listed["gx"]["active"], listed["gx"]["updated_by"]) == (True, "admin:gops")
    # The release ends the tokens of the released org's bots that were active when it
    # read them, and of no other bot.
    assert world["ended"] == [("sa:ci-live", "nsadmin", "namespace released")]

    # A disable that lands after the names are read and before the bot's lock.
    await _create("ci-late", ["triage=writer"], by="admin:ops")
    await _create("ci-gone", ["triage=writer"], by="admin:ops")
    _names_as_read(monkeypatch, ["ci-gone", "ci-late"])
    assert await account_admin.disable_bot("ci-gone", by="admin:ops2")
    assert await machines.forget_namespace("acme", "triage") == ["ci-gone", "ci-late"]
    listed = _listed()
    assert listed["ci-gone"]["namespace_roles"] == [] and listed["ci-gone"]["active"] is False
    assert listed["ci-late"]["namespace_roles"] == [] and listed["ci-late"]["active"] is True


async def test_a_bot_made_again_from_the_listing_names_no_released_namespace(
    world: dict[str, Any],
) -> None:
    await _two_bots()
    await _release()
    shown = {name: bot["namespace_roles"] for name, bot in _listed().items()}
    # The name is active again under another owner.
    world["tables"].namespace("acme", "payroll", owner="owner2")
    now = int(time.time())
    for name, roles in shown.items():
        await _create(name, roles, by="admin:ops", replace=True)
        bot = await machines.get(name)
        assert bot is not None, name
        issued = await oauth._machine_tokens(bot, now, now + 3600, {"by": "key"})
        token = verify_token(issued["access_token"])
        assert "payroll" not in token.namespaces, name
        assert "payroll" not in dict(token.ns_roles or ()), name
        assert "triage" in token.namespaces, name


async def test_a_release_leaves_who_last_changed_each_bot(world: dict[str, Any]) -> None:
    await _two_bots()
    before = {name: bot["updated_by"] for name, bot in _listed().items()}
    assert before == {"ci-live": "admin:ops", "ci-old": "admin:ops2"}
    written = len(world["tables"].bot_rows)
    await _release()
    assert {name: bot["updated_by"] for name, bot in _listed().items()} == before
    assert len(world["tables"].bot_rows) == written + 2  # and the release rewrote both


async def test_a_bot_moved_to_another_org_keeps_that_orgs_namespace(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create("mover", ["payroll=writer"], by="admin:ops")
    _names_as_read(monkeypatch, ["mover"])
    # A replace moves the bot to `globex`, onto that org's namespace of the same name.
    await _create("mover", ["payroll=admin"], by="admin:gops", org="globex", replace=True)
    written = len(world["tables"].bot_rows)
    assert await machines.forget_namespace("acme", "payroll") == []
    assert len(world["tables"].bot_rows) == written
    moved = _listed()["mover"]
    assert (moved["org"], moved["namespace_roles"]) == ("globex", ["payroll=admin"])
    assert moved["updated_by"] == "admin:gops"


async def test_a_bot_a_replace_took_off_the_namespace_is_not_rewritten(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create("ci-live", ["payroll=writer", "triage=writer"], by="admin:ops")
    _names_as_read(monkeypatch, ["ci-live"])
    await _create("ci-live", ["triage=writer"], by="admin:ops2", replace=True)
    written = len(world["tables"].bot_rows)
    assert await machines.forget_namespace("acme", "payroll") == []
    assert len(world["tables"].bot_rows) == written
    kept = _listed()["ci-live"]
    assert (kept["namespace_roles"], kept["updated_by"]) == (["triage=writer"], "admin:ops2")


async def test_a_second_release_changes_no_bot(world: dict[str, Any]) -> None:
    await _two_bots()
    await _release()
    written = len(world["tables"].bot_rows)
    world["ended"].clear()
    out = await _release(by="nsadmin2")  # the retry of a release
    assert out is not None and out.released
    assert len(world["tables"].bot_rows) == written
    assert world["ended"] == []


async def test_a_release_of_a_released_namespace_removes_it_from_a_bot_that_still_names_it(
    world: dict[str, Any],
) -> None:
    tables = world["tables"]
    await _create("ci-old", ["payroll=writer", "triage=viewer"], by="admin:ops")
    assert await account_admin.disable_bot("ci-old", by="admin:ops2")
    # The directory row as a release leaves it: inactive, with no owner.
    tables.namespace("acme", "payroll", owner="", active=False)
    written = len(tables.bot_rows)
    world["ended"].clear()
    out = await _release()
    assert out is not None and out.released
    assert len(tables.bot_rows) == written + 1
    kept = _listed()["ci-old"]
    assert (kept["namespace_roles"], kept["active"]) == (["triage=viewer"], False)
    assert kept["updated_by"] == "admin:ops2"
    assert world["ended"] == []  # no token is ended: no active bot named it


# What a release of `acme/payroll` holds while it saves the bot `ci`.
_HELD = {'account:["acme", "payroll"]', 'bot:"ci"'}
_SAVE = "bot-release-save ci"  # the release's save of `ci`, as the shutdown drain names it


def _claims(monkeypatch: pytest.MonkeyPatch) -> MemoryClaims:
    """The claims in process memory, for the test to read; a change waits 50 ms for one
    that is held before it answers `GrantBusyError`."""
    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    monkeypatch.setattr(grant_claims, "WAIT_S", 0.05)
    return claims


def _bot_insert_waits(
    monkeypatch: pytest.MonkeyPatch, tables: _Tables
) -> tuple[asyncio.Event, asyncio.Event]:
    """From here on an insert into the bot table sets `sent` and lands once `answer` is
    set: (`sent`, `answer`)."""
    sent, answer = asyncio.Event(), asyncio.Event()
    insert = tables.insert

    async def waiting(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if table == machines.TABLE:
            sent.set()
            await answer.wait()
        await insert(table, rows, **kw)

    monkeypatch.setattr(tables, "insert", waiting)
    return sent, answer


def _ci() -> tuple[list[str], bool, str]:
    """The namespaces, state and `updated_by` of `ci` as `bots.list` answers them."""
    ci = _listed()["ci"]
    return ci["namespace_roles"], ci["active"], ci["updated_by"]


async def test_a_release_cancelled_in_a_bot_save_keeps_the_bots_claim_until_the_save_answered(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled release raises its cancellation once the bot save in flight has
    answered, and holds the bot's claim and the namespace's until then; the shutdown
    drain waits for that save."""
    tables, claims = world["tables"], _claims(monkeypatch)
    await _create("ci", ["payroll=writer", "triage=writer"], by="admin:ops")
    sent, answer = _bot_insert_waits(monkeypatch, tables)
    release = asyncio.create_task(_release())
    await asyncio.wait_for(sent.wait(), 5)
    release.cancel()
    await asyncio.wait({release}, timeout=0.2)  # a release that ends at the cancel ends here
    assert not release.done()
    assert claims.held == _HELD
    assert _SAVE in await shielded.drain(timeout_s=0.05)  # the shutdown drain waits for it
    with pytest.raises(GrantBusyError, match="the bot ci"):
        await account_admin.disable_bot("ci", by="admin:ops2")

    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await release
    assert _SAVE not in await shielded.drain(timeout_s=1)
    assert claims.held == set()
    assert _ci() == (["triage=writer"], True, "admin:ops")

    assert await account_admin.disable_bot("ci", by="admin:ops2")
    written = len(tables.bot_rows)
    world["ended"].clear()
    out = await _release()  # the retry: the bot's save landed, so it writes no bot row
    assert out is not None and out.released
    assert len(tables.bot_rows) == written
    assert world["ended"] == []
    assert _ci() == (["triage=writer"], False, "admin:ops2")


async def test_a_release_whose_bound_runs_out_in_a_bot_save_keeps_its_claims_until_the_save_answered(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound of the change is a cut-off like a cancel: the release answers the
    bound's error once the bot save in flight has answered, and holds both claims until
    then."""
    tables, claims = world["tables"], _claims(monkeypatch)
    await _create("ci", ["payroll=writer", "triage=writer"], by="admin:ops")
    sent, answer = _bot_insert_waits(monkeypatch, tables)
    with monkeypatch.context() as short:
        short.setattr(grant_claims, "CHANGE_S", 1.0)
        release = asyncio.create_task(_release())
        await asyncio.wait_for(sent.wait(), 5)
        # Past the bound, which began before the insert was sent.
        await asyncio.wait({release}, timeout=1.2)
        assert not release.done()
        assert claims.held == _HELD
        answer.set()
        with pytest.raises(BackendUnavailableError, match="retry it") as failed:
            await release
    # The bound's own error: the save answered inside the claims, so none is left to expire.
    assert "the change to the account acme/payroll did not finish in time" in str(failed.value)
    assert claims.held == set()
    assert _ci() == (["triage=writer"], True, "admin:ops")

    written = len(tables.bot_rows)
    out = await _release()
    assert out is not None and out.released
    assert len(tables.bot_rows) == written


async def test_a_release_whose_bot_save_outlasts_its_claims_leaves_them_to_expire(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save cut off at the claims' end may still commit, so the bot's claim and the
    namespace's are left to expire, never released for another change to take at once."""
    tables, claims = world["tables"], _claims(monkeypatch)
    await _create("ci", ["payroll=writer", "triage=writer"], by="admin:ops")
    answered: list[str] = []
    insert = tables.insert

    async def slow(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if table == machines.TABLE:
            await asyncio.sleep(2)
            answered.append(table)
        await insert(table, rows, **kw)

    with monkeypatch.context() as short:
        # The claims' end comes 0.2 s after the namespace's is taken.
        short.setattr(grant_claims, "TTL_S", 2 * grant_claims._STATEMENT_S + 0.2)
        short.setattr(tables, "insert", slow)
        with pytest.raises(BackendUnavailableError, match="retry it") as failed:
            await _release()
        # The bot's bound is the one named only because the shortened TTL puts the claims'
        # end before the bound of the change.
        assert "the change to the bot ci did not finish in time" in str(failed.value)
        assert _SAVE not in await shielded.drain(timeout_s=1)
        assert answered == []
        assert claims.held == _HELD  # left to expire
        with pytest.raises(GrantBusyError, match="the account acme/payroll"):
            await _release()
        with pytest.raises(GrantBusyError, match="the bot ci"):
            await account_admin.disable_bot("ci", by="admin:ops2")
    assert _ci() == (["payroll=writer", "triage=writer"], True, "admin:ops")

    claims.held.clear()  # as their TTL ends them
    out = await _release()
    assert out is not None and out.released
    assert _ci() == (["triage=writer"], True, "admin:ops")


async def test_a_release_whose_bot_save_is_itself_cancelled_leaves_its_claims_to_expire(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop that does not wait for the save cancels the task the save runs in. The
    insert it sent may still commit, so the bot's claim and the namespace's are left to
    expire."""
    tables, claims = world["tables"], _claims(monkeypatch)
    await _create("ci", ["payroll=writer", "triage=writer"], by="admin:ops")
    sent, answer = _bot_insert_waits(monkeypatch, tables)
    release = asyncio.create_task(_release())
    await asyncio.wait_for(sent.wait(), 5)
    (save,) = [task for task in asyncio.all_tasks() if task.get_name() == _SAVE]
    save.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release
    assert not answer.is_set()
    assert claims.held == _HELD  # left to expire
    with pytest.raises(GrantBusyError, match="the bot ci"):
        await account_admin.disable_bot("ci", by="admin:ops2")
    assert _ci() == (["payroll=writer", "triage=writer"], True, "admin:ops")


async def test_a_cancelled_release_whose_bot_save_outlasts_its_claims_leaves_them_to_expire(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order the shipped bounds give: the release is cut off first and waits for its
    save, then the claims' end cuts the save off. The release ends with its cut-off and
    both claims are left to expire."""
    tables, claims = world["tables"], _claims(monkeypatch)
    await _create("ci", ["payroll=writer", "triage=writer"], by="admin:ops")
    sent, answer = _bot_insert_waits(monkeypatch, tables)
    with monkeypatch.context() as short:
        # The claims' end comes 0.5 s after the namespace's is taken.
        short.setattr(grant_claims, "TTL_S", 2 * grant_claims._STATEMENT_S + 0.5)
        release = asyncio.create_task(_release())
        await asyncio.wait_for(sent.wait(), 5)
        release.cancel()
        await asyncio.wait({release}, timeout=0.1)
        assert not release.done()  # it waits for the save, both claims held
        assert claims.held == _HELD
        with pytest.raises(asyncio.CancelledError):
            await release
    assert not answer.is_set()
    assert _SAVE not in await shielded.drain(timeout_s=1)
    assert claims.held == _HELD  # left to expire
    assert _ci() == (["payroll=writer", "triage=writer"], True, "admin:ops")


async def test_a_release_cut_off_in_its_first_bot_save_leaves_the_next_bot_to_the_retry(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    tables, claims = world["tables"], _claims(monkeypatch)
    await _create("ci", ["payroll=writer", "triage=writer"], by="admin:ops")
    await _create("ci-2", ["payroll=writer"], by="admin:ops")
    sent, answer = _bot_insert_waits(monkeypatch, tables)
    taken = len(claims.taken)
    release = asyncio.create_task(_release())
    await asyncio.wait_for(sent.wait(), 5)
    release.cancel()
    await asyncio.wait({release}, timeout=0.1)
    assert claims.held == _HELD  # the first bot's save is in flight
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await release
    assert claims.held == set()
    # The cut-off is raised before the next bot's claim is taken.
    assert claims.taken[taken:] == ['account:["acme", "payroll"]', 'bot:"ci"']
    listed = _listed()
    assert listed["ci"]["namespace_roles"] == ["triage=writer"]
    assert listed["ci-2"]["namespace_roles"] == ["payroll=writer"]

    written = len(tables.bot_rows)
    world["ended"].clear()
    out = await _release()  # the retry rewrites the bot that still names the namespace
    assert out is not None and out.released
    assert len(tables.bot_rows) == written + 1
    assert _listed()["ci-2"]["namespace_roles"] == []
    # The tokens of the bot whose save landed are not ended again.
    assert world["ended"] == [("sa:ci-2", "nsadmin", "namespace released")]


async def test_a_release_whose_bot_save_raises_releases_its_claims_and_answers_the_error(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    tables, claims = world["tables"], _claims(monkeypatch)
    await _create("ci", ["payroll=writer", "triage=writer"], by="admin:ops")
    insert = tables.insert

    async def refusing(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if table == machines.TABLE:
            raise RuntimeError("the bot row was refused")
        await insert(table, rows, **kw)

    with monkeypatch.context() as broken:
        broken.setattr(tables, "insert", refusing)
        with pytest.raises(RuntimeError, match="the bot row was refused"):
            await _release()
    assert claims.held == set()
    assert _SAVE not in await shielded.drain(timeout_s=1)
    assert _ci() == (["payroll=writer", "triage=writer"], True, "admin:ops")

    out = await _release()
    assert out is not None and out.released
    assert _ci() == (["triage=writer"], True, "admin:ops")


def _insert(
    name: str, org: str, ns_roles: list[tuple[str, str]], *, active: int, version: int
) -> str:
    pairs = ", ".join(f"('{ns}', '{role}')" for ns, role in ns_roles)
    return (
        "INSERT INTO loom.machine_identities "
        "(name, org, ns_roles, active, updated_by, updated_at, version) VALUES "
        f"('{name}', '{org}', [{pairs}], {active}, 'admin:ops', now64(3), {version})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_names_read_for_a_release_include_a_disabled_bot() -> None:
    ch = LocalCH(
        ddl("machine_identities"),
        _insert(
            "ci-live", "acme", [("payroll", "writer"), ("triage", "writer")], active=1, version=1
        ),
        _insert("ci-old", "acme", [("payroll", "writer")], active=1, version=1),
        _insert("ci-old", "acme", [("payroll", "writer")], active=0, version=2),  # disabled
        _insert("other-org", "globex", [("payroll", "writer")], active=1, version=1),
        _insert("other-ns", "acme", [("triage", "writer")], active=1, version=1),
        # Its newest row no longer names the namespace.
        _insert("was-on-it", "acme", [("payroll", "writer")], active=1, version=1),
        _insert("was-on-it", "acme", [("triage", "writer")], active=1, version=2),
    )
    every = await machines.naming("acme", "payroll", active_only=False, ch=ch)
    assert sorted(every) == ["ci-live", "ci-old"]
    assert await machines.naming("acme", "payroll", ch=ch) == ["ci-live"]
