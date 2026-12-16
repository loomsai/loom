"""The revocation of a person's own authorization, through the real ASGI app and
credential store, against the scripted mount and the scripted token endpoint.

Grants are built claim for claim as Loom issues them.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID

import httpx
import pytest
from loom_source_worker.enrollment import verify_authorization_grant
from loom_source_worker.mcp_client import MCPBearer
from loom_source_worker.protocol import ReadGrantRefused
from loom_source_worker.read_service import ReadFailure
from scripted_mount import MOUNT
from starlette.applications import Starlette
from test_authorization import (
    _ABSENT,
    _ACCESS,
    _AUDIENCE,
    _BASE,
    _ISSUER,
    _finish,
    _post,
    _read,
    _refused,
    _revoked_without_token,
    _Session,
    _start,
    _untouched,
    _Worker,
)
from test_authorization import session as session  # the fixture
from test_authorization import worker as worker  # the fixture
from test_authorization_refresh import _LIFE, _ROTATED, _Clock, _connected, _until
from test_authorization_refresh import clock as clock  # the fixture

_REVOKE = "/v1/authorize/revoke"
_DELETED = {"status": "ok", "credential": "deleted"}
_KEPT = {"status": "ok", "credential": "kept"}


def _grant(worker: _Worker, binding: dict[str, Any], /, **claims: Any) -> str:
    return worker.grant("authorize_revoke", binding, **claims)


async def _revoke(app: Starlette, token: str) -> httpx.Response:
    return await _post(app, _REVOKE, token)


def _answered(response: httpx.Response, body: dict[str, str]) -> None:
    assert (response.status_code, response.json()) == (200, body)
    assert response.headers["cache-control"] == "no-store"


def _calls(worker: _Worker) -> list[str]:
    return [f"{request.method} {request.url.path}" for request in worker.mount.requests]


async def test_revoke_deletes_every_version(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    # A refresh leaves a second version of the token record.
    clock.now += _LIFE - 10
    worker.endpoint.reply = dict(_ROTATED)
    await _read(replica, worker, binding)
    assert worker.mount.version(worker.path(binding, token=True)) == 2
    requests = len(worker.endpoint.requests)
    _answered(await _revoke(replica.app, _grant(worker, binding)), _DELETED)
    # No version of the token is left, and the binding record says revoked.
    assert worker.path(binding, token=True) not in worker.mount.paths
    _revoked_without_token(worker, binding)
    # A revocation calls no endpoint, and a read through the connection is refused.
    assert len(worker.endpoint.requests) == requests
    with pytest.raises(ReadFailure, match="^denied$"):
        await _read(replica, worker, binding)


async def test_revoke_twice_answers_the_same(worker: _Worker) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    _answered(await _revoke(replica.app, _grant(worker, binding)), _DELETED)
    after = worker.mount.snapshot()
    # Another replica, another grant: the same word and nothing rewritten.
    _answered(await _revoke(worker.replica().app, _grant(worker, binding)), _DELETED)
    assert worker.mount.snapshot() == after


async def test_revoke_marks_the_binding_before_it_deletes_the_token(worker: _Worker) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    worker.mount.requests.clear()
    _answered(await _revoke(replica.app, _grant(worker, binding)), _DELETED)
    data, metadata = f"/v1/{MOUNT}/data/", f"/v1/{MOUNT}/metadata/"
    writes = [call for call in _calls(worker) if not call.startswith("GET ")]
    assert writes == [
        f"POST {data}{worker.path(binding)}",
        f"DELETE {metadata}{worker.path(binding, token=True)}",
    ]


async def test_a_refresh_racing_a_revoke_leaves_no_token(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    clock.now += _LIFE - 10
    worker.endpoint.reply = dict(_ROTATED)
    # The refresh read version 1 and waits at the token endpoint.
    worker.endpoint.gate = asyncio.Event()
    reading = asyncio.create_task(_read(replica, worker, binding))
    await _until(lambda: len(worker.endpoint.requests) == 2)
    _answered(await _revoke(replica.app, _grant(worker, binding)), _DELETED)
    worker.endpoint.gate.set()
    # Its check-and-set names a version the delete removed, so it stores nothing.
    with pytest.raises(ReadFailure, match="^reconnect$"):
        await reading
    assert worker.path(binding, token=True) not in worker.mount.paths
    _revoked_without_token(worker, binding)
    assert session.bearers == []


async def test_a_finish_racing_a_revoke_leaves_no_token(worker: _Worker) -> None:
    replica = worker.replica()
    binding = worker.binding()
    # The finish wrote its binding record and waits at the token endpoint.
    worker.endpoint.gate = asyncio.Event()
    finishing = asyncio.create_task(_finish(replica.app, worker.finish(binding)))
    await _until(lambda: len(worker.endpoint.requests) == 1)
    _answered(await _revoke(worker.replica().app, _grant(worker, binding)), _DELETED)
    worker.endpoint.gate.set()
    # The finish stores its token, reads a revoked binding and removes the token.
    _refused(await finishing, 403, "denied")
    assert worker.path(binding, token=True) not in worker.mount.paths
    _revoked_without_token(worker, binding)


async def test_a_revoke_before_the_binding_exists_stops_a_late_finish(worker: _Worker) -> None:
    replica = worker.replica()
    binding = worker.binding()
    _answered(await _revoke(replica.app, _grant(worker, binding)), _DELETED)
    # The record a finish would create, revoked, and no credential.
    _revoked_without_token(worker, binding)
    record = worker.stored(binding)
    assert record is not None and record["binding"]["owner"] == "alice"
    assert (record["audience"], record["resource_realm"]) == (_AUDIENCE, "workspace-7")
    _refused(await _finish(replica.app, worker.finish(binding)), 403, "denied")
    assert worker.endpoint.requests == []
    _revoked_without_token(worker, binding)
    # A profile with no authorization block creates no record: none could be finished.
    plain = worker.binding(worker.plain)
    _answered(await _revoke(replica.app, _grant(worker, plain)), _DELETED)
    assert worker.path(plain) not in worker.mount.paths


async def test_an_operators_record_and_a_record_of_another_binding_are_kept_unchanged(
    worker: _Worker, session: type[_Session]
) -> None:
    replica = worker.replica()
    operator, anonymous = worker.binding(), worker.binding()
    stored = {
        "worker_id": str(worker.worker_id),
        "org": "tenant",
        "owner": "alice",
        "generation": 1,
        "profile_digest": worker.profile.digest,
    }
    worker.mount.seed(
        worker.path(operator),
        {
            "binding": {**stored, "connection_id": operator["connection_id"]},
            "state": "active",
            "auth": "bearer",
            "audience": _AUDIENCE,
            "token": _ACCESS,
            "expires_at": 2**40,
        },
    )
    worker.mount.seed(
        worker.path(anonymous),
        {
            "binding": {**stored, "connection_id": anonymous["connection_id"]},
            "state": "active",
            "auth": "anonymous",
        },
    )
    # A connection another person authorized, named by a grant for alice.
    other = await _connected(worker, replica)
    before = worker.mount.snapshot()
    for binding in (operator, anonymous, {**other, "requester": "bob"}, {**other, "org": "other"}):
        _answered(await _revoke(replica.app, _grant(worker, binding)), _KEPT)
    assert worker.mount.snapshot() == before
    # The operator's credential still serves a read.
    await _read(replica, worker, operator)
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]


async def test_a_revoke_grant_is_refused_by_the_other_routes_and_the_reverse(
    worker: _Worker,
) -> None:
    app = worker.replica().app
    binding = worker.binding()
    revoke = _grant(worker, binding)
    json_body = {"headers": {"Content-Type": "application/json"}, "content": b"{}"}
    for refused in (
        await _start(app, revoke),
        await _finish(app, revoke),
        await _post(app, "/v1/live", revoke),
        await _post(app, "/v1/check-access", revoke),
        await _post(app, "/v1/enroll", revoke, **json_body),
        await _revoke(app, worker.start(binding)),
        await _revoke(app, worker.finish(binding)),
        await _revoke(app, worker.grant("enroll", binding)),
        # An operation renamed over another grant's claims is still the other grant.
        await _revoke(app, worker.start(binding, operation="authorize_revoke")),
        await _revoke(app, worker.finish(binding, operation="authorize_revoke")),
        # Exactly the family's claims: none missing, none added, a generation of 1 or more.
        await _revoke(app, _grant(worker, binding, state="s")),
        await _revoke(app, _grant(worker, binding, binding=_ABSENT)),
        await _revoke(app, _grant(worker, {**binding, "generation": 0})),
        await _revoke(app, _grant(worker, {**binding, "resource_space": "a" * 64})),
        await _revoke(app, _grant(worker, binding, exp=2**40)),
    ):
        _refused(refused, 403, "denied")
    _untouched(worker)
    # The generation is the one Loom stores, which an operator's record may put past 1.
    key = worker.grant_key.public_key()
    verify = {"issuer": _ISSUER, "worker_id": worker.worker_id, "key": key}
    later = verify_authorization_grant(
        _grant(worker, {**binding, "generation": 7}), "authorize_revoke", **verify
    )
    assert later.binding.generation == 7
    assert later.binding.connection_id == UUID(binding["connection_id"])
    assert (later.state, later.code, later.key_id) == ("", "", "")
    with pytest.raises(ReadGrantRefused):
        verify_authorization_grant(revoke, "authorize_finish", **verify)


async def test_a_revoke_with_a_body_or_a_query_is_invalid(worker: _Worker) -> None:
    app = worker.replica().app
    grant = _grant(worker, worker.binding())
    for invalid in (
        await _post(app, f"{_REVOKE}?connection=1", grant),
        await _post(app, _REVOKE, grant, content=b"{}"),
        await _post(app, _REVOKE, grant, headers={"Transfer-Encoding": "chunked"}),
    ):
        _refused(invalid, 400, "invalid")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE) as client:
        for headers in (
            [],
            [("Authorization", grant)],
            [("Authorization", f"Bearer {grant}"), ("Authorization", f"Bearer {grant}")],
        ):
            _refused(await client.post(_REVOKE, headers=headers), 403, "denied")
    _untouched(worker)


async def test_a_revoke_over_a_failing_or_slow_mount_is_unavailable_or_a_timeout(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    worker.mount.fail_next()
    _refused(await _revoke(replica.app, _grant(worker, binding)), 503, "unavailable")
    # A grant with a second to live, over a mount that answers after it.
    answers = asyncio.Event()
    read = replica.store.read_binding

    async def slow(connection_id: UUID) -> Any:
        await answers.wait()
        return await read(connection_id)

    monkeypatch.setattr(replica.store, "read_binding", slow)
    token = _grant(worker, binding, exp=int(time.time()) + 1)
    _refused(await _revoke(replica.app, token), 504, "timeout")
    monkeypatch.undo()
    # The worker's half is still to do: the next call does it.
    _answered(await _revoke(replica.app, _grant(worker, binding)), _DELETED)
    _revoked_without_token(worker, binding)
