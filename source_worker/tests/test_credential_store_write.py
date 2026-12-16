"""The worker's writes into its own secret mount: a binding record created once and a
token record beside it."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from loom_source_worker.credential_store import CredentialRecord, TokenRecord, VaultCredentialStore
from loom_source_worker.direct_backend import ApprovedProfile, DirectBackend
from loom_source_worker.mcp_client import MCPSourceConfig
from loom_source_worker.protocol import ConnectionBinding
from loom_source_worker.read_service import ReadFailure
from pydantic import SecretStr, ValidationError
from scripted_mount import MOUNT, MOUNT_TOKEN, ScriptedMount

WORKER = UUID("83d061b4-2542-4db7-adc0-4b81b3280c08")
AUDIENCE = "https://mcp.example/rpc"
ACCESS = "synthetic-access-token"
REFRESH = "synthetic-refresh-token"
OPERATOR = "synthetic-operator-token"
ROTATED = "synthetic-rotated-access"


@pytest.fixture
def mount() -> ScriptedMount:
    return ScriptedMount()


@pytest.fixture
async def store(mount: ScriptedMount) -> AsyncIterator[VaultCredentialStore]:
    store = VaultCredentialStore(
        origin="https://vault.example:8200",
        mount=MOUNT,
        worker_id=WORKER,
        token=lambda: SecretStr(MOUNT_TOKEN),
        timeout_seconds=1,
        _transport=mount.transport,
    )
    yield store
    await store.aclose()


def _binding(connection_id: UUID, **changes: Any) -> ConnectionBinding:
    fields: dict[str, Any] = {
        "worker_id": WORKER,
        "org": "tenant",
        "owner": "alice",
        "connection_id": connection_id,
        "generation": 1,
        "profile_digest": "a" * 64,
    }
    return ConnectionBinding(**{**fields, **changes})


def _oauth(connection_id: UUID, **changes: Any) -> CredentialRecord:
    fields: dict[str, Any] = {
        "binding": _binding(connection_id),
        "state": "active",
        "auth": "oauth",
        "audience": AUDIENCE,
        "resource_realm": "workspace-7",
    }
    return CredentialRecord(**{**fields, **changes})


def _bearer(connection_id: UUID, generation: int = 1) -> dict[str, Any]:
    """A record as an operator writes it by hand."""
    return {
        "binding": _binding(connection_id, generation=generation).model_dump(mode="json"),
        "state": "active",
        "auth": "bearer",
        "audience": AUDIENCE,
        "token": OPERATOR,
        "expires_at": int(time.time()) + 600,
    }


def _token(access: str = ACCESS, *, refresh: str | None = REFRESH) -> TokenRecord:
    return TokenRecord(
        access_token=SecretStr(access),
        expires_at=int(time.time()) + 600,
        refresh_token=None if refresh is None else SecretStr(refresh),
        scope="documents.read",
    )


def _path(connection_id: UUID, *, token: bool = False) -> str:
    return f"{WORKER}/{connection_id}" + ("/token" if token else "")


async def test_create_binding_is_create_only(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    record = _oauth(connection)
    assert await store.create_binding(record) is True
    written = mount.stored(_path(connection))
    assert written is not None
    assert json.loads(written) == {
        "binding": record.binding.model_dump(mode="json"),
        "state": "active",
        "auth": "oauth",
        "audience": AUDIENCE,
        "resource_realm": "workspace-7",
    }
    assert await store.get(connection) == record

    # A second create, even of another owner's binding, creates nothing.
    other = _oauth(connection, binding=_binding(connection, owner="mallory"))
    assert await store.create_binding(other) is False
    assert await store.create_binding(record) is False
    assert mount.stored(_path(connection)) == written
    assert mount.version(_path(connection)) == 1


async def test_a_create_over_a_record_of_another_binding_is_refused_and_changes_nothing(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    mount.seed(_path(connection), _bearer(connection))
    before = mount.snapshot()
    assert await store.create_binding(_oauth(connection)) is False
    assert mount.snapshot() == before
    assert (await store.get(connection)).auth == "bearer"


async def test_create_binding_refuses_a_record_that_is_not_a_first_oauth_binding_before_any_request(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    refused = (
        _oauth(connection, auth="bearer", token=SecretStr(OPERATOR), expires_at=2_000_000_000),
        _oauth(connection, auth="anonymous", audience=None),
        _oauth(connection, state="revoked"),
        _oauth(connection, binding=_binding(connection, generation=2)),
        _oauth(connection, binding=_binding(connection, worker_id=uuid4())),
        # A record `get` denies is never written.
        _oauth(connection, audience=None),
        _oauth(connection, token=SecretStr(ACCESS)),
        _oauth(connection, expires_at=2_000_000_000),
    )
    for record in refused:
        with pytest.raises(ValueError, match="^not a first oauth binding of this worker$"):
            await store.create_binding(record)
    assert mount.requests == []
    assert mount.snapshot() == {}


async def test_put_token_is_check_and_set(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    path = _path(connection, token=True)
    assert await store.put_token(connection, _token("first"), version=0) is True
    # A first write that lost the race to another replica's.
    assert await store.put_token(connection, _token("late"), version=0) is False
    found = await store.get_token(connection)
    assert found is not None
    record, version = found
    assert (record.access_token.get_secret_value(), version) == ("first", 1)
    assert record.refresh_token is not None
    assert record.refresh_token.get_secret_value() == REFRESH
    assert record.scope == "documents.read"

    assert await store.put_token(connection, _token("second", refresh=None), version=1) is True
    newer = mount.stored(path)
    assert await store.put_token(connection, _token("stale"), version=1) is False
    assert mount.stored(path) == newer
    found = await store.get_token(connection)
    assert found is not None
    assert (found[0].access_token.get_secret_value(), found[1]) == ("second", 2)
    assert found[0].refresh_token is None

    for version in (-1, True, 1.0):
        with pytest.raises(ValueError, match="^invalid token record version$"):
            await store.put_token(connection, _token(), version=version)  # type: ignore[arg-type]
    assert mount.stored(path) == newer


async def test_get_token_names_the_version_of_a_deleted_or_destroyed_record(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    path = _path(connection, token=True)
    assert await store.get_token(connection) is None
    assert await store.put_token(connection, _token("first"), version=0) is True
    for version, remove in enumerate((mount.delete_version, mount.destroy_version), start=1):
        found = await store.get_token(connection)
        assert found is not None and found[0] is not None and found[1] == version
        remove(path)
        assert await store.get_token(connection) == (None, version)
        # The path keeps the removed version, so a first write is refused.
        assert await store.put_token(connection, _token("late"), version=0) is False
        assert await store.get_token(connection) == (None, version)
        # The record that replaces it is a check-and-set over its number, with no delete.
        before = len(mount.requests)
        assert await store.put_token(connection, _token("recovered"), version=version) is True
        assert [request.method for request in mount.requests[before:]] == ["POST"]
    found = await store.get_token(connection)
    assert found is not None and found[0] is not None
    assert (found[0].access_token.get_secret_value(), found[1]) == ("recovered", 3)
    assert all(request.method != "DELETE" for request in mount.requests)


@pytest.mark.parametrize("remove", ["delete_version", "destroy_version"])
@pytest.mark.parametrize("winner", [0, 1])
async def test_two_callers_recovering_one_removed_version_write_one_record(
    mount: ScriptedMount, store: VaultCredentialStore, remove: str, winner: int
) -> None:
    connection = uuid4()
    path = _path(connection, token=True)
    tokens = ("first-caller", "second-caller")
    assert await store.put_token(connection, _token("removed"), version=0) is True
    getattr(mount, remove)(path)
    # Both callers read the removed version before either writes.
    assert [await store.get_token(connection) for _ in tokens] == [(None, 1), (None, 1)]
    answers = {
        caller: await store.put_token(connection, _token(tokens[caller]), version=1)
        for caller in (winner, 1 - winner)
    }
    # One write lands, and the record stored is the one that was answered True.
    assert answers == {winner: True, 1 - winner: False}
    found = await store.get_token(connection)
    assert found is not None and found[0] is not None
    assert (found[0].access_token.get_secret_value(), found[1]) == (tokens[winner], 2)

    # The same two writes sent at once, whichever the mount takes first.
    getattr(mount, remove)(path)
    assert await store.get_token(connection) == (None, 2)
    raced = await asyncio.gather(
        *(store.put_token(connection, _token(token), version=2) for token in tokens)
    )
    assert sorted(raced) == [False, True]
    found = await store.get_token(connection)
    assert found is not None and found[0] is not None
    assert found[0].access_token.get_secret_value() == tokens[raced.index(True)]
    assert mount.version(path) == 3


@pytest.mark.parametrize(
    "body",
    [b"", b"not json", b"[]", b'{"errors": []}', b'{"data": {"data": null}}', b"x" * 40_000],
)
async def test_a_not_found_reply_that_names_no_version_is_a_missing_path(
    mount: ScriptedMount, store: VaultCredentialStore, body: bytes
) -> None:
    connection = uuid4()
    mount.not_found = body
    assert await store.get_token(connection) is None
    with pytest.raises(ReadFailure, match="^reconnect$"):
        await store.get(connection)
    # A first write is still the caller's next step.
    assert await store.put_token(connection, _token(), version=0) is True


async def test_a_removed_version_the_mount_still_serves_is_gone(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    mount.serves_removed = True
    for remove in (mount.delete_version, mount.destroy_version):
        connection = uuid4()
        assert await store.create_binding(_oauth(connection)) is True
        assert await store.put_token(connection, _token(), version=0) is True
        remove(_path(connection, token=True))
        remove(_path(connection))
        before = mount.snapshot()
        mount.requests.clear()
        assert await store.get_token(connection) == (None, 1)
        # A removed binding is not rewritten: the revocation sends no write.
        assert await store.mark_revoked(connection) is False
        assert [request.method for request in mount.requests] == ["GET", "GET"]
        assert mount.snapshot() == before


@pytest.mark.parametrize(
    "stored",
    [
        {"access_token": ACCESS},
        {"access_token": ACCESS, "expires_at": 0},
        {"access_token": "two words", "expires_at": 9},
        {"access_token": ACCESS, "expires_at": 9, "refresh_token": "é"},
        {"access_token": ACCESS, "expires_at": 9, "scope": "s" * 2049},
        {"access_token": ACCESS, "expires_at": 9, "token_type": "Bearer"},
        {"access_token": "a" * 8193, "expires_at": 9},
    ],
)
async def test_a_token_record_that_does_not_parse_is_unavailable(
    mount: ScriptedMount, store: VaultCredentialStore, stored: dict[str, Any]
) -> None:
    connection = uuid4()
    mount.seed(_path(connection, token=True), stored)
    with pytest.raises(ReadFailure, match="^unavailable$") as raised:
        await store.get_token(connection)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


async def test_delete_token_removes_every_version(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection, kept = uuid4(), uuid4()
    assert await store.create_binding(_oauth(connection)) is True
    assert await store.put_token(connection, _token("first"), version=0) is True
    assert await store.put_token(connection, _token("second"), version=1) is True
    assert await store.put_token(kept, _token(), version=0) is True
    await store.delete_token(connection)
    assert mount.version(_path(connection, token=True)) == 0
    assert await store.get_token(connection) is None
    # The binding beside it and another connection's token stay.
    assert mount.version(_path(connection)) == 1
    assert await store.get_token(kept) is not None
    # A token already gone is done as well.
    await store.delete_token(connection)
    assert mount.requests[-1].method == "DELETE"
    assert mount.requests[-1].url.path == f"/v1/{MOUNT}/metadata/{_path(connection, token=True)}"


async def test_a_token_write_after_a_delete_with_the_old_version_fails(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    assert await store.put_token(connection, _token(), version=0) is True
    await store.delete_token(connection)
    # A refresh that read version 1 before the delete cannot bring the token back.
    assert await store.put_token(connection, _token("refreshed"), version=1) is False
    assert await store.get_token(connection) is None


async def test_mark_revoked_rewrites_an_oauth_binding_and_leaves_an_operators_record(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection, operators, missing = uuid4(), uuid4(), uuid4()
    record = _oauth(connection)
    assert await store.create_binding(record) is True
    mount.seed(_path(operators), _bearer(operators))
    before = mount.stored(_path(operators))

    assert await store.mark_revoked(connection) is True
    written = mount.stored(_path(connection))
    assert written is not None
    assert json.loads(written) == {
        **json.loads(record.model_dump_json(exclude_none=True)),
        "state": "revoked",
    }
    assert mount.version(_path(connection)) == 2
    # One already revoked answers the same and is not written again.
    assert await store.mark_revoked(connection) is True
    assert mount.version(_path(connection)) == 2

    assert await store.mark_revoked(operators) is False
    assert mount.stored(_path(operators)) == before
    assert mount.version(_path(operators)) == 1
    assert await store.mark_revoked(missing) is False
    assert mount.version(_path(missing)) == 0


async def test_mark_revoked_reads_again_once_after_a_refused_check_and_set(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    record = _oauth(connection)
    assert await store.create_binding(record) is True
    revoked = json.loads(record.model_dump_json(exclude_none=True)) | {"state": "revoked"}

    def another_replica_revokes(path: str) -> None:
        mount.after_read = None
        mount.seed(path, revoked)

    # Another replica's revocation lands between this one's read and its write.
    mount.requests.clear()
    mount.after_read = another_replica_revokes
    assert await store.mark_revoked(connection) is True
    assert [request.method for request in mount.requests] == ["GET", "POST", "GET"]
    assert mount.version(_path(connection)) == 2

    # Refused twice: the caller is told nothing was decided, after two attempts.
    second = uuid4()
    active = json.loads(_oauth(second).model_dump_json(exclude_none=True))
    mount.seed(_path(second), active)
    mount.requests.clear()
    mount.after_read = lambda path: mount.seed(path, active)
    with pytest.raises(ReadFailure, match="^unavailable$"):
        await store.mark_revoked(second)
    mount.after_read = None
    assert [request.method for request in mount.requests] == ["GET", "POST", "GET", "POST"]
    stored = mount.stored(_path(second))
    assert stored is not None and json.loads(stored) == active


async def test_a_revoked_binding_reads_denied(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    assert await store.create_binding(_oauth(connection)) is True
    assert (await store.get(connection)).state == "active"
    assert await store.mark_revoked(connection) is True
    with pytest.raises(ReadFailure, match="^denied$"):
        await store.get(connection)
    # Denied by its state alone too: a record whose generation follows the version.
    second = uuid4()
    mount.seed(_path(second), json.loads(_oauth(second).model_dump_json(exclude_none=True)))
    revoked = _oauth(second, state="revoked", binding=_binding(second, generation=2))
    mount.seed(_path(second), json.loads(revoked.model_dump_json(exclude_none=True)))
    with pytest.raises(ReadFailure, match="^denied$"):
        await store.get(second)


@pytest.mark.parametrize(
    "extra",
    [{"token": ACCESS}, {"expires_at": 2_000_000_000}, {"audience": None}],
)
async def test_an_oauth_record_with_a_token_field_is_denied(
    mount: ScriptedMount, store: VaultCredentialStore, extra: dict[str, Any]
) -> None:
    connection = uuid4()
    stored = json.loads(_oauth(connection).model_dump_json(exclude_none=True))
    stored.update(extra)
    if stored["audience"] is None:
        del stored["audience"]
    mount.seed(_path(connection), stored)
    with pytest.raises(ReadFailure, match="^denied$"):
        await store.get(connection)


async def test_an_oauth_record_without_a_loaded_token_reads_and_enrolls_denied(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    profile = ApprovedProfile(MCPSourceConfig(AUDIENCE, bearer_audience=AUDIENCE), ("tenant",))
    record = _oauth(connection, binding=_binding(connection, profile_digest=profile.digest))
    assert await store.create_binding(record) is True
    backend = DirectBackend(store, (profile,))
    with pytest.raises(ReadFailure, match="^denied$"):
        await backend.enrollment("tenant", profile.digest, connection)


async def _every_write(store: VaultCredentialStore, connection: UUID) -> None:
    await store.create_binding(_oauth(connection))
    await store.put_token(connection, _token(), version=0)
    await store.get_token(connection)
    await store.put_token(connection, _token(ROTATED), version=1)
    await store.get(connection)
    await store.mark_revoked(connection)
    await store.delete_token(connection)


async def test_no_write_leaves_the_workers_own_path(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    await _every_write(store, uuid4())
    assert {request.method for request in mount.requests} == {"GET", "POST", "DELETE"}
    for request in mount.requests:
        path = request.url.path
        assert path.startswith((f"/v1/{MOUNT}/data/{WORKER}/", f"/v1/{MOUNT}/metadata/{WORKER}/"))
        assert request.url.host == "vault.example" and not request.url.query
        assert request.headers["X-Vault-Token"] == MOUNT_TOKEN
        if request.method == "POST":
            # A record and its check-and-set version: no deletion time, no other metadata.
            body = json.loads(request.content)
            assert body.keys() == {"options", "data"}
            assert body["options"].keys() == {"cas"}


async def test_a_write_follows_no_redirect_and_a_refused_mount_token_is_unavailable(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection = uuid4()
    for status in (302, 401, 403, 500):
        calls: tuple[Callable[[], Awaitable[object]], ...] = (
            lambda: store.create_binding(_oauth(connection)),
            lambda: store.put_token(connection, _token(), version=0),
            lambda: store.get_token(connection),
            lambda: store.delete_token(connection),
            lambda: store.mark_revoked(connection),
        )
        for call in calls:
            mount.requests.clear()
            mount.fail_next(status)
            with pytest.raises(ReadFailure, match="^unavailable$"):
                await call()
            assert len(mount.requests) == 1
    assert mount.snapshot() == {}


async def test_the_mount_fails_on_each_write(
    mount: ScriptedMount, store: VaultCredentialStore
) -> None:
    connection, fresh = uuid4(), uuid4()
    assert await store.create_binding(_oauth(connection)) is True
    assert await store.put_token(connection, _token(), version=0) is True
    writes: tuple[Callable[[], Awaitable[object]], ...] = (
        lambda: store.create_binding(_oauth(fresh)),
        lambda: store.put_token(connection, _token("second"), version=1),
        lambda: store.delete_token(connection),
        lambda: store.mark_revoked(connection),
    )
    for write in writes:
        before = mount.snapshot()
        mount.fail_next()
        with pytest.raises(ReadFailure, match="^unavailable$"):
            await write()
        assert mount.snapshot() == before
    # The revocation's write fails after its read succeeded.
    mount.after_read = lambda path: mount.fail_next()
    with pytest.raises(ReadFailure, match="^unavailable$"):
        await store.mark_revoked(connection)
    mount.after_read = None
    assert mount.snapshot() == before
    # Each of them goes through once the mount answers again.
    assert await store.create_binding(_oauth(fresh)) is True
    assert await store.put_token(connection, _token("second"), version=1) is True
    assert await store.mark_revoked(connection) is True
    await store.delete_token(connection)
    assert await store.get_token(connection) is None


async def test_no_secret_reaches_a_log_line(
    mount: ScriptedMount, store: VaultCredentialStore, caplog: pytest.LogCaptureFixture
) -> None:
    secrets = (MOUNT_TOKEN, ACCESS, REFRESH, OPERATOR, ROTATED)
    messages: list[str] = []
    connection, operators, broken = uuid4(), uuid4(), uuid4()
    mount.seed(_path(operators), {**_bearer(operators), "auth": "oauth"})
    mount.seed(_path(broken, token=True), {"access_token": ACCESS, "expires_at": "soon"})
    with caplog.at_level(logging.DEBUG):
        await _every_write(store, connection)
        refused: tuple[Callable[[], Awaitable[object]], ...] = (
            lambda: store.get(operators),
            lambda: store.get_token(broken),
            lambda: store.create_binding(_oauth(connection, token=SecretStr(ACCESS))),
            lambda: store.put_token(connection, _token(), version=-1),
        )
        for call in refused:
            with pytest.raises((ReadFailure, ValueError)) as raised:
                await call()
            messages.append(f"{raised.value} {raised.value!r}")
        for status in (400, 403, 503):
            mount.fail_next(status)
            with pytest.raises(ReadFailure) as failed:
                await store.get_token(connection)
            messages.append(f"{failed.value} {failed.value!r}")
        with pytest.raises(ValidationError) as invalid:
            TokenRecord.model_validate_json(json.dumps({"access_token": ACCESS, "expires_at": 0}))
        messages.append(f"{invalid.value} {invalid.value!r}")
    token = _token()
    messages += [repr(token), str(token), repr(_oauth(connection)), repr(store)]
    assert any(request.method == "POST" for request in mount.requests)
    for text in (caplog.text, *messages):
        for secret in secrets:
            assert secret not in text
