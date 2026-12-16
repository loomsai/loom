"""A person disconnects their own worker account with `knowledge.source.worker_disconnect`.

The handler runs in this process against real Postgres (accounts, approvals, the erasure
ledger) and real ClickHouse (the source registry, the audit log). The worker is scripted
at the channel's transport as the connect-routes tests script it; its revoke route is
the companion's own route and `AuthorizationService` over the scripted secret mount, so
the binding and token records are the real ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest

from tests.integration._eventually import eventually
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn
from tests.integration.test_pg_authority import process_ch as process_ch
from tests.integration.test_worker_authorize_routes import _KEY_ID, _json, _Worker, _World
from tests.integration.test_worker_authorize_routes import world as world  # the fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "source_worker" / "tests"))

from scripted_mount import MOUNT, MOUNT_TOKEN, ScriptedMount

if TYPE_CHECKING:
    from asyncpg import Connection

    from server.knowledge.api.models_worker_setup import WorkerDisconnectOutput

_REVOKE = "/v1/authorize/revoke"
_FAMILY = {"iss", "aud", "iat", "exp", "operation", "binding"}


class _Companion(_Worker):
    """The scripted worker, with the companion's own revoke route over a scripted
    mount. A finish stores the binding record and two versions of a token record, as
    the companion's finish and a later refresh leave them."""

    def __init__(self, scene: _World) -> None:
        from loom_source_worker.authorization import AuthorizationService
        from loom_source_worker.credential_store import VaultCredentialStore
        from loom_source_worker.http_service import _AuthorizeRoute
        from pydantic import SecretStr
        from starlette.applications import Starlette
        from starlette.routing import Route

        super().__init__(scene.worker_id, scene.grant_key)
        self.mount = ScriptedMount()
        self.store = VaultCredentialStore(
            origin="https://vault.example:8200",
            mount=MOUNT,
            worker_id=scene.worker_id,
            token=lambda: SecretStr(MOUNT_TOKEN),
            timeout_seconds=5,
            _transport=self.mount.transport,
        )
        self.service = AuthorizationService(
            worker_id=scene.worker_id,
            issuer="loom",
            verifier=scene.grant_key.public_key(),
            profiles=(),
            store=self.store,
            state_key=b"synthetic-state-key-0123456789abcdef",
            key_id=_KEY_ID,
            client_secrets={},
            slot=contextlib.nullcontext,
        )
        route = _AuthorizeRoute(self.service, "authorize_revoke")
        self.app = Starlette(routes=[Route(_REVOKE, route, methods=["POST"])])
        self.token = f"planted-token-{uuid4().hex}"
        self.grants: list[str] = []
        # Holds every revoke request until it is set; `arrived` is set by the first.
        self.gate: asyncio.Event | None = None
        self.arrived = asyncio.Event()
        self.down = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != _REVOKE:
            answer = await super().__call__(request)
            await self._store_finished()
            return answer
        self.calls.append(_REVOKE)
        if self.down:
            raise httpx.ConnectError("the worker is down")
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            self.arrived.set()
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(self.service_seconds)
            if self.overloaded.get(_REVOKE):
                self.overloaded[_REVOKE] -= 1
                return _json({"status": "overloaded"}, 429)
            assert request.content == b""
            grant = request.headers["authorization"].removeprefix("Bearer ")
            self.grants.append(grant)
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                served = await client.post(_REVOKE, headers={"Authorization": f"Bearer {grant}"})
            return _json(served.json(), served.status_code)
        finally:
            self.inflight -= 1

    async def _store_finished(self) -> None:
        from loom_source_worker.credential_store import CredentialRecord, TokenRecord
        from loom_source_worker.enrollment import EnrollmentBinding
        from pydantic import SecretStr

        for connection, binding in self.stored.items():
            if self.mount.version(self.path(connection)):
                continue
            record = CredentialRecord(
                binding=EnrollmentBinding.model_validate_json(json.dumps(binding)).connection(),
                state="active",
                auth="oauth",
                audience="https://mcp.example/rpc",
            )
            assert await self.store.create_binding(record)
            token = TokenRecord(access_token=SecretStr(self.token), expires_at=2**40)
            for version in (0, 1):
                assert await self.store.put_token(UUID(connection), token, version=version)

    def path(self, connection: str | UUID, *, token: bool = False) -> str:
        return f"{self.worker_id}/{connection}" + ("/token" if token else "")

    def binding(self, connection: str | UUID) -> dict[str, Any] | None:
        stored = self.mount.stored(self.path(connection))
        return None if stored is None else json.loads(stored)

    def claims(self, index: int = -1) -> dict[str, Any]:
        return jwt.decode(
            self.grants[index],
            self.grant_verifier,
            algorithms=["EdDSA"],
            issuer="loom",
            audience=f"urn:loom:source-worker:{self.worker_id}:enrollment",
        )

    @property
    def revokes(self) -> int:
        return self.count(_REVOKE)


class _Scene:
    def __init__(self, base: _World, companion: _Companion, conn: Connection) -> None:
        self.world, self.worker, self.conn = base, companion, conn
        self.org, self.namespace = base.org, base.namespace

    async def connect(self, name: str) -> UUID:
        """The connection a person authorized through the two browser routes."""
        token = self.world.person(name)
        state, cookie = await self.world.started(token)
        entry = await self.world.entry(state)
        assert entry is not None
        assert (await self.world.finish(token, state, cookie))[:2] == self.world.connected
        return UUID(entry["connection_id"])

    async def account(
        self,
        name: str,
        *,
        digest: str | None = None,
        worker_id: UUID | None = None,
        generation: int = 1,
    ) -> UUID:
        """An active account row, as an enrollment of an operator's connection leaves it."""
        connection = uuid4()
        await self.conn.execute(
            "INSERT INTO loom.mcp_worker_accounts (org, namespace, agent, subject, session_id,"
            " actor, source_class, worker_id, profile_digest, connection_id, generation, active)"
            " VALUES ($1, $2, '-', $3, '-', $4, 'asserted', $5, $6, $7, $8, true)",
            self.org,
            self.namespace,
            name,
            f"human:{name}",
            worker_id or self.world.worker_id,
            digest or self.world.digest,
            connection,
            generation,
        )
        return connection

    async def rows(self) -> dict[UUID, tuple[str, int, bool]]:
        """Every account of the organization: its owner, generation and standing."""
        found = await self.conn.fetch(
            "SELECT connection_id, subject, generation, active FROM loom.mcp_worker_accounts "
            "WHERE org = $1",
            self.org,
        )
        return {
            row["connection_id"]: (row["subject"], row["generation"], row["active"])
            for row in found
        }

    async def disconnect(
        self, name: str, *, member: bool = True, **changes: Any
    ) -> WorkerDisconnectOutput:
        """The op's answer for a signed-in person. Each call is a task, as each request
        is, so the caller it binds stays its own."""
        from server.auth.bearer import verify_bearer_header
        from server.auth.context import set_current_auth
        from server.knowledge.api.models_worker_setup import WorkerDisconnectInput
        from server.knowledge.app.mcp_worker_setup_disconnect import handle_worker_disconnect

        token = self.world.person(name, member=member)
        fields = {
            "org": self.org,
            "namespace": self.namespace,
            "worker_id": self.world.worker_id,
            "profile_digest": self.world.digest,
        } | changes

        async def call() -> WorkerDisconnectOutput:
            set_current_auth(await verify_bearer_header(f"Bearer {token}"))
            return await handle_worker_disconnect(WorkerDisconnectInput(**fields))

        return await asyncio.create_task(call())

    async def reads(self, name: str, connection: UUID) -> bool:
        """Whether a live read through the account is still served: the account as a
        read resolves it, and the frame's delivery check under its lock."""
        from server.knowledge.app import mcp_worker_pg_directory as directory
        from server.knowledge.app.mcp_worker_read import WorkerReadRefused, WorkerReadScope
        from server.knowledge.domain.mcp_worker_source import ReaderConnection
        from server.knowledge.store import pg_worker_row_lock as row_lock

        world = self.world
        current = await directory.current_connection(
            self.org, self.namespace, name, world.worker_id, connection
        )
        assert current is not None
        generation = current.binding.connection_generation
        owner = ReaderConnection(name, world.worker_id, connection, generation, world.digest)
        scope = WorkerReadScope(
            worker_id=world.worker_id,
            org=self.org,
            namespace=self.namespace,
            source_id=uuid4(),
            selection_generation=1,
            requester=name,
            connection_id=connection,
            connection_generation=generation,
            profile_digest=world.digest,
            approval_generation=world.generation,
            resource_id="doc:one",
            source_owner=owner,
        )
        try:
            async with row_lock.scope_transaction(self.org, self.namespace) as conn:
                await directory._account_space(conn, scope, name, connection, generation)
        except WorkerReadRefused:
            assert not current.active
            return False
        assert current.active
        return True


def _answer(out: WorkerDisconnectOutput) -> tuple[str, int, str, str]:
    return out.status, out.accounts, out.credential, out.copies


@pytest.fixture
async def scene(
    world: _World, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Scene]:
    from server.knowledge.app import mcp_worker_setup_disconnect as disconnect

    companion = _Companion(world)
    world.worker = companion
    # A routes file of its own channel to the companion.
    world.provision(person_authorization=True)
    monkeypatch.setattr(disconnect, "require_worker_member", world._member)
    try:
        yield _Scene(world, companion, pg_conn)
    finally:
        await companion.store.aclose()
        await companion.service.aclose()


@pytest.mark.asyncio
async def test_a_disconnect_revokes_the_account_and_deletes_the_token(scene: _Scene) -> None:
    connection = await scene.connect("alice")
    worker = scene.worker
    assert worker.mount.version(worker.path(connection, token=True)) == 2
    assert await scene.reads("alice", connection)
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "deleted", "none")
    # Loom's half: the row is inactive at its generation, under the caller's origin.
    assert await scene.rows() == {connection: ("alice", 1, False)}
    origin = await scene.conn.fetchrow(
        "SELECT agent, user_id, session_id, actor, source_class FROM loom.mcp_worker_accounts "
        "WHERE org = $1",
        scene.org,
    )
    assert tuple(origin) == ("-", "-", "session-alice", "human:alice", "asserted")
    assert not await scene.reads("alice", connection)
    # The worker's half: no version of the token, and a revoked binding record.
    assert worker.path(connection, token=True) not in worker.mount.paths
    record = worker.binding(connection)
    assert record is not None and (record["state"], record["auth"]) == ("revoked", "oauth")
    # One grant: the family's claims alone, for the account as Loom's row holds it.
    assert worker.revokes == 1
    claims = worker.claims()
    assert set(claims) == _FAMILY and claims["operation"] == "authorize_revoke"
    assert 1 <= claims["exp"] - claims["iat"] <= 30
    binding = claims["binding"]
    assert UUID(binding.pop("nonce")).int
    assert binding == {
        "org": scene.org,
        "requester": "alice",
        "worker_id": str(scene.world.worker_id),
        "profile_digest": scene.world.digest,
        "connection_id": str(connection),
        "generation": 1,
    }
    # A second call changes nothing and answers the same word.
    before = worker.mount.snapshot()
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "deleted", "none")
    assert worker.mount.snapshot() == before and worker.revokes == 2


@pytest.mark.asyncio
async def test_a_person_who_authorized_twice_has_no_token_left_after_one_disconnect(
    scene: _Scene,
) -> None:
    first, second = await scene.connect("alice"), await scene.connect("alice")
    assert first != second
    assert _answer(await scene.disconnect("alice")) == ("ok", 2, "deleted", "none")
    assert await scene.rows() == {first: ("alice", 1, False), second: ("alice", 1, False)}
    worker = scene.worker
    for connection in (first, second):
        assert worker.path(connection, token=True) not in worker.mount.paths
        record = worker.binding(connection)
        assert record is not None and record["state"] == "revoked"
    assert {claims["binding"]["connection_id"] for claims in map(worker.claims, (0, 1))} == {
        str(first),
        str(second),
    }


@pytest.mark.asyncio
async def test_a_live_read_is_denied_before_the_companion_answers(scene: _Scene) -> None:
    connection = await scene.connect("alice")
    worker = scene.worker
    worker.gate = asyncio.Event()
    waiting = asyncio.create_task(scene.disconnect("alice"))
    async with asyncio.timeout(30):
        await worker.arrived.wait()
    # The worker has the request and has answered nothing: Loom's half already holds.
    assert not waiting.done()
    assert not await scene.reads("alice", connection)
    assert (await scene.rows())[connection] == ("alice", 1, False)
    assert worker.mount.version(worker.path(connection, token=True)) == 2
    worker.gate.set()
    assert _answer(await waiting) == ("ok", 1, "deleted", "none")
    assert worker.path(connection, token=True) not in worker.mount.paths


@pytest.mark.asyncio
async def test_stored_copies_are_kept_and_the_source_is_not_retired(
    scene: _Scene, ch_client: Any, monkeypatch: pytest.MonkeyPatch, worker_source_org: Any
) -> None:
    from server.code.app.index.pass_budget import PassBudget
    from server.core.diagnostics import private_work
    from server.knowledge.app import mcp_worker_runtime as runtime
    from server.knowledge.app import mirrors, source_sync, source_sync_worker
    from server.knowledge.app.mcp_worker_pg_directory import live_directory
    from server.knowledge.domain.mcp_identity import resource_uri
    from server.knowledge.domain.mcp_worker_source import (
        WORKER_SOURCE_VERSION,
        WorkerSourceConfig,
        encode_worker_source,
    )
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_id_tag
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import source_retirements
    from server.knowledge.store import sources as store
    from server.settings import settings

    # A deployment that keeps copies: the profile and the collection's approval take the
    # snapshot mode, and the sync reads the accounts as a worker process does.
    world = scene.world
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    world.provision(person_authorization=True, copies=True)
    world.generation = await world.approve(
        expected=world.generation, modes=approvals.LIVE | approvals.SNAPSHOT
    )
    routes = runtime.current_routes()
    assert routes is not None
    directory = live_directory(routes)
    monkeypatch.setattr(runtime, "_directory", directory)
    connection = await scene.connect("alice")
    config = WorkerSourceConfig(
        version=WORKER_SOURCE_VERSION,
        worker_id=world.worker_id,
        profile_digest=world.digest,
        approval_generation=world.generation,
        owner_connection_id=connection,
        owner_connection_generation=1,
        selection_generation=1,
        mode="snapshot",
        reader_policy="owner_only",
    )
    source = encode_worker_source(
        org=worker_source_org(scene.org),
        namespace=scene.namespace,
        name="handbook",
        source_id=uuid4(),
        owner="alice",
        config=config,
        selection=({"type": "resource", "id": "doc:one"},),  # type: ignore[arg-type]
    )
    await store.insert_worker_registration(source)
    registered = await store.get_source(scene.org, scene.namespace, "handbook")
    assert registered is not None

    async def current() -> None:
        return None

    # A copy where the source's sync writes it, under the tag that makes it the source's.
    mirror = await mirrors.ensure_mirror(scene.org, scene.namespace, still_current=current)
    tag = source_id_tag(registered.source_id)
    uri = resource_uri(registered.source_id, "doc:one")
    ch_client.insert(
        "loom.documents",
        [[scene.org, mirror, uri, "Handbook", [tag], SYNC_WORKER_ACTOR]],
        column_names=["org", "namespace", "source_uri", "title", "tags", "actor"],
    )
    assert await store.count_documents(scene.org, mirror, tag) == 1
    assert await source_sync_worker.authority(registered, directory) == "current"
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "deleted", "kept")
    # The source's next turn, with its copy due: it confirms nothing and ends nothing.
    started = time.monotonic()
    run = source_sync.Pass(PassBudget(started, started + 60), 40)

    async def turn() -> Any:
        with private_work():  # as the pass runs a mirrored source's turn
            return await source_sync_worker.turn(registered, {}, run)

    # A task of its own, so the worker identity the turn sets stays in it.
    result = await asyncio.create_task(turn())
    assert (result.status, result.complete) == ("owner_unavailable", False)
    assert await source_sync_worker.authority(registered, directory) == "revoked"
    # A disconnect is not an erasure: the copy's row and the source's row are as they
    # were, and no retirement is queued for the copies.
    assert await store.count_documents(scene.org, mirror, tag) == 1
    kept = await store.get_source(scene.org, scene.namespace, "handbook")
    assert kept is not None and kept.active and not kept.pending_delete
    assert kept.connection_id == str(connection)
    queued = source_retirements.Retirement(
        scene.org, scene.namespace, "handbook", registered.source_id, registered.kind, mirror
    )
    assert not await source_retirements.pending(queued)
    # Another person's source on another account does not make this caller's `kept`.
    await scene.connect("bob")
    assert _answer(await scene.disconnect("bob")) == ("ok", 1, "deleted", "none")


@pytest.mark.asyncio
async def test_an_operators_record_is_left_and_answered_kept(scene: _Scene) -> None:
    connection = await scene.account("alice", generation=3)
    worker = scene.worker
    for version in range(3):
        worker.mount.seed(
            worker.path(connection),
            {
                "binding": {
                    "worker_id": str(scene.world.worker_id),
                    "org": scene.org,
                    "owner": "alice",
                    "connection_id": str(connection),
                    "generation": 3,
                    "profile_digest": scene.world.digest,
                },
                "state": "active",
                "auth": "bearer",
                "audience": "https://mcp.example/rpc",
                "token": f"{worker.token}-{version}",
                "expires_at": 2**40,
            },
        )
    before = worker.mount.snapshot()
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "kept", "none")
    # Byte for byte: Loom deletes no record an operator wrote.
    assert worker.mount.snapshot() == before
    assert worker.revokes == 1 and worker.claims()["binding"]["generation"] == 3
    # Loom's half still holds.
    assert await scene.rows() == {connection: ("alice", 3, False)}


@pytest.mark.asyncio
async def test_a_profile_without_person_authorization_sends_nothing_to_the_worker(
    scene: _Scene,
) -> None:
    operators = "c" * 64  # provisioned, with accounts an operator provisions
    connection = await scene.account("alice", digest=operators)
    out = await scene.disconnect("alice", profile_digest=operators)
    assert _answer(out) == ("ok", 1, "kept", "none")
    assert scene.worker.calls == [] and scene.worker.mount.requests == []
    assert await scene.rows() == {connection: ("alice", 1, False)}


@pytest.mark.asyncio
async def test_a_caller_with_no_account_answers_none_and_changes_nothing(scene: _Scene) -> None:
    # A sentinel: another person's account on the same profile, which a wrong scope
    # would find.
    other = await scene.connect("bob")
    worker = scene.worker
    stamp = await scene.conn.fetchval(
        "SELECT updated_at FROM loom.mcp_worker_accounts WHERE org = $1", scene.org
    )
    before, calls = worker.mount.snapshot(), list(worker.calls)
    assert _answer(await scene.disconnect("alice")) == ("ok", 0, "none", "none")
    assert await scene.rows() == {other: ("bob", 1, True)}
    assert stamp == await scene.conn.fetchval(
        "SELECT updated_at FROM loom.mcp_worker_accounts WHERE org = $1", scene.org
    )
    assert worker.mount.snapshot() == before and worker.calls == calls


@pytest.mark.asyncio
async def test_a_link_in_flight_is_no_account_to_disconnect(scene: _Scene) -> None:
    """The row a finish wrote before it sent the worker the code is not an account yet:
    its owner's disconnect finds none, changes nothing and sends the worker nothing."""
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    world = scene.world
    account = accounts.AccountKey(
        scene.org, scene.namespace, "alice", world.worker_id, world.digest, uuid4()
    )
    origin = accounts.WriteOrigin("-", "session-alice", "human:alice", "asserted")
    async with accounts.owner_transaction(account) as conn:
        assert await accounts.open_link(conn, account, origin, seconds=120)
    row = "SELECT updated_at, link_until FROM loom.mcp_worker_accounts WHERE org = $1"
    before = await scene.conn.fetchrow(row, scene.org)
    assert before["link_until"] is not None
    assert _answer(await scene.disconnect("alice")) == ("ok", 0, "none", "none")
    assert await scene.rows() == {account.connection_id: ("alice", 1, False)}
    assert await scene.conn.fetchrow(row, scene.org) == before
    assert scene.worker.revokes == 0


@pytest.mark.asyncio
async def test_another_persons_account_on_the_same_profile_is_untouched(scene: _Scene) -> None:
    mine, theirs = await scene.connect("alice"), await scene.connect("bob")
    worker = scene.worker
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "deleted", "none")
    assert await scene.rows() == {mine: ("alice", 1, False), theirs: ("bob", 1, True)}
    assert worker.revokes == 1 and worker.claims()["binding"]["requester"] == "alice"
    assert worker.mount.version(worker.path(theirs, token=True)) == 2
    record = worker.binding(theirs)
    assert record is not None and record["state"] == "active"
    assert await scene.reads("bob", theirs)


@pytest.mark.asyncio
async def test_a_disconnect_in_an_erasing_namespace_is_denied(scene: _Scene) -> None:
    connection = await scene.connect("alice")
    before = scene.worker.mount.snapshot()
    await scene.world.erasure_starts(scene.conn)
    # The erasure revokes and deletes the accounts itself.
    assert _answer(await scene.disconnect("alice")) == ("denied", 0, "none", "none")
    assert await scene.rows() == {connection: ("alice", 1, True)}
    assert scene.worker.revokes == 0 and scene.worker.mount.snapshot() == before


@pytest.mark.asyncio
async def test_a_caller_outside_the_collection_is_denied(scene: _Scene) -> None:
    connection = await scene.connect("alice")
    outsider = await scene.disconnect("mallory", member=False)
    assert _answer(outsider) == ("denied", 0, "none", "none")
    # A member who was removed keeps their token: the owner erasure deletes it.
    scene.world.members.discard("alice")
    removed = await scene.disconnect("alice", member=False)
    assert _answer(removed) == ("denied", 0, "none", "none")
    assert await scene.rows() == {connection: ("alice", 1, True)}
    assert scene.worker.revokes == 0
    # A deployment with no routes file answers a member `unavailable`.
    from server.knowledge.app import mcp_worker_runtime as runtime

    scene.world.monkeypatch.setattr(runtime, "_routes", None)
    unprovisioned = await scene.disconnect("alice")
    assert _answer(unprovisioned) == ("unavailable", 0, "none", "none")
    assert await scene.rows() == {connection: ("alice", 1, True)}


@pytest.mark.asyncio
async def test_an_account_re_enrolled_between_the_read_and_the_lock_is_revoked_at_its_current_generation(
    scene: _Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    connection = await scene.account("alice", generation=1)
    lock, moved = accounts.lock_account, []

    async def re_enrolled_first(conn: Any, account: Any) -> None:
        # Another request's enrollment commits after the list was read and before the
        # account is locked.
        if not moved:
            moved.append(account.connection_id)
            await scene.conn.execute(
                "UPDATE loom.mcp_worker_accounts SET generation = 2 WHERE org = $1", scene.org
            )
        await lock(conn, account)

    monkeypatch.setattr(accounts, "lock_account", re_enrolled_first)
    out = await scene.disconnect("alice")
    assert moved == [connection]
    assert out.status == "ok" and out.accounts == 1
    assert await scene.rows() == {connection: ("alice", 2, False)}
    assert scene.worker.claims()["binding"]["generation"] == 2


@pytest.mark.asyncio
async def test_a_worker_or_profile_no_longer_provisioned_answers_kept_and_is_named(
    scene: _Scene, caplog: pytest.LogCaptureFixture
) -> None:
    from server.knowledge.app import mcp_worker_setup_disconnect as disconnect

    removed_profile, removed_worker = "d" * 64, uuid4()
    on_profile = await scene.account("alice", digest=removed_profile)
    on_worker = await scene.account("alice", worker_id=removed_worker)
    with caplog.at_level(logging.DEBUG):
        profile = await scene.disconnect("alice", profile_digest=removed_profile)
        worker = await scene.disconnect("alice", worker_id=removed_worker)
    assert _answer(profile) == _answer(worker) == ("ok", 1, "kept", "none")
    assert await scene.rows() == {on_profile: ("alice", 1, False), on_worker: ("alice", 1, False)}
    assert scene.worker.calls == []
    # One line each, which holds the worker's id and nothing else.
    lines = [r.getMessage() for r in caplog.records if r.name == disconnect.__name__]
    assert lines == [
        f"worker_credential_unreached worker_id={scene.world.worker_id}",
        f"worker_credential_unreached worker_id={removed_worker}",
    ]


@pytest.mark.asyncio
async def test_more_active_accounts_than_one_call_takes_answer_pending_until_none_is_left(
    scene: _Scene,
) -> None:
    for _ in range(40):
        await scene.account("alice")
    first = await scene.disconnect("alice")
    # 32 a call, active ones first; the 33rd is active, so the call is not complete.
    assert _answer(first) == ("ok", 32, "pending", "none")
    assert sum(not active for _s, _g, active in (await scene.rows()).values()) == 32
    assert scene.worker.revokes == 32
    second = await scene.disconnect("alice")
    assert _answer(second) == ("ok", 32, "deleted", "none")
    assert not any(active for _s, _g, active in (await scene.rows()).values())
    assert _answer(await scene.disconnect("alice")) == ("ok", 32, "deleted", "none")
    # Every account's revocation reached the worker.
    asked = {scene.worker.claims(n)["binding"]["connection_id"] for n in range(64)}
    assert asked == {str(connection) for connection in await scene.rows()}


@pytest.mark.asyncio
async def test_the_event_row_holds_no_token(
    scene: _Scene, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core.ch import get_client
    from server.knowledge.api.models_worker_setup import WorkerDisconnectInput
    from server.knowledge.api.ops_worker_setup import knowledge_source_worker_disconnect as op
    from server.transport import post_rows

    connection = await scene.connect("alice")
    worker = scene.worker
    with caplog.at_level(logging.DEBUG):
        out = await scene.disconnect("alice")
        # A disconnect the worker fails leaves no line either.
        again = await scene.connect("alice")
        worker.down = True
        pending = await scene.disconnect("alice")
        assert (out.credential, pending.credential) == ("deleted", "pending")
        # The rows a served call leaves, as either transport writes them.
        sent = WorkerDisconnectInput(
            org=scene.org,
            namespace=scene.namespace,
            worker_id=scene.world.worker_id,
            profile_digest=scene.world.digest,
        )
        for answer in (out, pending):
            await post_rows.post_handler_rows(
                op,
                transport="http",
                request_id=uuid4().hex,
                org=scene.org,
                namespace=scene.namespace,
                agent="-",
                actor="human:alice",
                input_obj=sent,
                elapsed_ms=1,
                response_body=answer.model_dump(mode="json"),
                idem=(None, None),
                replay_headers={},
            )
    (grant,) = worker.grants
    markers = [worker.token, grant, grant.split(".")[1], grant.split(".")[2]]
    for marker in markers:
        assert marker not in caplog.text
    # The answer holds four values, none of them an id of the connection.
    assert set(out.model_dump()) == {"status", "accounts", "credential", "copies"}
    for value in (str(connection), str(again)):
        assert value not in out.model_dump_json() + pending.model_dump_json()

    async def audited() -> bool:
        rows = await get_client().query_all(
            "SELECT count() AS n FROM loom.audit_log WHERE org = {org:String} "
            "AND event_type = 'knowledge.source.worker_disconnect'",
            {"org": scene.org},
        )
        return rows[0]["n"] >= 2

    await eventually(audited, description="the disconnect's audit rows")
    for table in ("loom.agent_events", "loom.audit_log"):
        for marker in markers:
            rows = await get_client().query_all(
                f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} "
                "AND position(toJSONString(tuple(*)), {marker:String}) > 0",
                {"org": scene.org, "marker": marker},
            )
            assert rows[0]["n"] == 0, table


@pytest.mark.asyncio
async def test_fifty_disconnects_of_one_account_at_once(
    scene: _Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fifty calls against the channel's two enrollment slots: one of them writes the
    revocation, each answers a word the caller can act on, and one more call leaves
    no token."""
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    connection = await scene.connect("alice")
    revoke, written = accounts.revoke_account, []

    async def counted(*args: Any, **kwargs: Any) -> bool:
        done = await revoke(*args, **kwargs)
        written.append(done)
        return done

    monkeypatch.setattr(accounts, "revoke_account", counted)
    worker = scene.worker
    worker.service_seconds = 0.01
    async with asyncio.timeout(120):
        answers = await asyncio.gather(*(scene.disconnect("alice") for _ in range(50)))
    assert written == [True]
    for out in answers:
        if out.status == "ok":
            assert (out.accounts, out.copies) == (1, "none")
            assert out.credential in {"deleted", "pending"}, out
        else:
            assert _answer(out) == ("overloaded", 0, "none", "none")
    assert any(out.status == "ok" for out in answers)
    # Never a third request at once: the channel's enrollment share is two.
    assert worker.peak <= 2
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "deleted", "none")
    assert worker.path(connection, token=True) not in worker.mount.paths
    assert await scene.rows() == {connection: ("alice", 1, False)}


@pytest.mark.asyncio
async def test_the_companion_is_down_through_a_disconnect(scene: _Scene) -> None:
    connection = await scene.connect("alice")
    worker = scene.worker
    worker.down = True
    loop = asyncio.get_running_loop()
    began = loop.time()
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "pending", "none")
    # Inside the worker loop's deadline, and Loom's half holds without the worker.
    assert loop.time() - began < 10
    assert not await scene.reads("alice", connection)
    assert worker.mount.version(worker.path(connection, token=True)) == 2
    # A worker that answers `overloaded` past the deadline is `pending` too.
    worker.down = False
    worker.overloaded = {_REVOKE: 10**6}
    from server.knowledge.app import mcp_worker_setup_disconnect as disconnect

    scene.world.monkeypatch.setattr(disconnect, "_WORKER_SECONDS", 1.0)
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "pending", "none")
    assert worker.revokes > 2
    # The worker is back: the next call completes the deletion.
    worker.overloaded = {}
    assert _answer(await scene.disconnect("alice")) == ("ok", 1, "deleted", "none")
    assert worker.path(connection, token=True) not in worker.mount.paths
    record = worker.binding(connection)
    assert record is not None and record["state"] == "revoked"
