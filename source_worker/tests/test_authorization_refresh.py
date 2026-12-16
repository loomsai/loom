"""The refresh of a token a person authorized, through the real credential store, backend
and routes, against the scripted mount and the scripted token endpoint, under a clock
the test moves."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from loom_source_worker import authorization, credential_store, direct_backend
from loom_source_worker.direct_backend import Authorization
from loom_source_worker.mcp_client import MCPBearer
from loom_source_worker.protocol import ReadGrant, issue_read_grant
from loom_source_worker.read_service import ReadFailure
from scripted_mount import MOUNT
from test_authorization import (
    _ACCESS,
    _ADDRESS,
    _AUDIENCE,
    _AUTHORIZE,
    _CLIENT_ID,
    _CLIENT_SECRET,
    _ISSUER,
    _REDIRECT,
    _REFRESH,
    _REPLY,
    _UNSCOPED,
    _Body,
    _finish,
    _finished,
    _post,
    _profile,
    _read,
    _Replica,
    _Session,
    _TokenEndpoint,
    _unchained,
    _Worker,
)
from test_authorization import session as session  # the fixture
from test_authorization import worker as worker  # the fixture

_LIFE = 3600
_NEW_ACCESS = "rotated-access-token"
_NEW_REFRESH = "rotated-refresh-token"
_ROTATED = {**_REPLY, "access_token": _NEW_ACCESS, "refresh_token": _NEW_REFRESH}
_FORM = {"grant_type": "refresh_token", "refresh_token": _REFRESH, "resource": _AUDIENCE}


class _Clock:
    """The time the store, the backend and the refresh read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = time.time()
        for module in (authorization, credential_store, direct_backend):
            monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: self.now))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    return _Clock(monkeypatch)


@dataclass
class _Issuer(_TokenEndpoint):
    """A token endpoint that numbers the token pair of each reply when its request
    arrives, and answers 500 to every `fails_every`th request."""

    fails_every: int = 0
    issued: int = 0

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        failed = self.fails_every and len(self.requests) % self.fails_every == 0
        if not failed:
            self.issued += 1
        pair = {"access_token": f"access-{self.issued}", "refresh_token": f"refresh-{self.issued}"}
        if self.gate is not None:
            await self.gate.wait()
        body = json.dumps({**_REPLY, **pair}).encode()
        return httpx.Response(500 if failed else 200, stream=_Body(body))


async def _connected(worker: _Worker, replica: _Replica, **reply: Any) -> dict[str, Any]:
    """The binding of a connection a person just authorized, whose token lives an hour."""
    binding = worker.binding()
    if not isinstance(worker.endpoint, _Issuer):
        worker.endpoint.reply = {**_REPLY, **reply}
    _finished(await _finish(replica.app, worker.finish(binding)))
    return binding


def _token(worker: _Worker, binding: dict[str, Any]) -> tuple[dict[str, Any] | None, int]:
    """The stored token record and its version."""
    path = worker.path(binding, token=True)
    return worker.stored(binding, token=True), worker.mount.version(path)


async def _until(condition: Any) -> None:
    """Wait for a condition another task brings about."""
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the condition did not come about")


async def _code(replica: _Replica, worker: _Worker, binding: dict[str, Any]) -> str:
    """The code a read and an enrollment both refuse with."""
    with pytest.raises(ReadFailure) as read:
        await _read(replica, worker, binding)
    with pytest.raises(ReadFailure) as enrollment:
        await replica.backend.enrollment(
            "tenant", binding["profile_digest"], UUID(binding["connection_id"])
        )
    assert read.value.code == enrollment.value.code
    assert _unchained(read.value) and _unchained(enrollment.value)
    return read.value.code


async def test_a_token_near_expiry_is_refreshed_before_the_read(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    public = worker.binding(worker.public)
    worker.endpoint.reply = dict(_UNSCOPED)
    _finished(await _finish(replica.app, worker.finish(public)))
    worker.endpoint.requests.clear()
    clock.now += _LIFE - 60
    worker.endpoint.reply = dict(_ROTATED)
    assert (await _read(replica, worker, binding)).text == "text"
    # A read with the old token would be refused upstream minutes later.
    assert session.bearers == [MCPBearer(_NEW_ACCESS, _AUDIENCE)]
    assert _token(worker, binding) == (
        {
            "access_token": _NEW_ACCESS,
            "expires_at": int(clock.now) + _LIFE,
            "refresh_token": _NEW_REFRESH,
            "scope": "documents.read offline_access",
        },
        2,
    )
    # One request, to the reviewed endpoint at its public address: no scope, the
    # profile's audience and the client's authentication of the code exchange.
    (request,) = worker.endpoint.requests
    assert str(request.url) == f"https://{_ADDRESS}:8443/oauth2/token"
    assert request.headers["host"] == "login.example:8443"
    assert request.extensions["sni_hostname"] == "login.example"
    assert worker.endpoint.form() == _FORM
    assert request.headers["authorization"].startswith("Basic ")
    # A client without a secret names itself in the form.
    worker.endpoint.reply = {**_UNSCOPED, "access_token": _NEW_ACCESS}
    await _read(replica, worker, public)
    assert worker.endpoint.form() == {
        **_FORM,
        "resource": "https://mcp-public.example/rpc",
        "client_id": _CLIENT_ID,
    }
    assert "authorization" not in worker.endpoint.requests[-1].headers
    assert session.bearers[-1] == MCPBearer(_NEW_ACCESS, "https://mcp-public.example/rpc")


async def test_a_token_outside_the_margin_is_not_refreshed(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    before = _token(worker, binding)
    clock.now += _LIFE - 61
    await _read(replica, worker, binding)
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    assert len(worker.endpoint.requests) == 1 and _token(worker, binding) == before


async def test_two_replicas_refreshing_at_once_leave_one_stored_token(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    worker.endpoint = issuer = _Issuer()
    replicas = [worker.replica(), worker.replica()]
    binding = await _connected(worker, replicas[0])
    clock.now += _LIFE - 10
    issuer.gate = asyncio.Event()
    reads = [asyncio.create_task(_read(replica, worker, binding)) for replica in replicas]
    # Both replicas read version 1 and each holds its own reply.
    await _until(lambda: len(issuer.requests) == 3)
    issuer.gate.set()
    await asyncio.gather(*reads)
    stored, version = _token(worker, binding)
    assert stored is not None and version == 2
    assert stored["access_token"] in {"access-2", "access-3"}
    assert stored["refresh_token"] == stored["access_token"].replace("access", "refresh")
    # The replica whose write was refused reads with the stored token, not its own.
    assert session.bearers == [MCPBearer(stored["access_token"], _AUDIENCE)] * 2


async def test_a_refused_refresh_answers_reconnect_and_keeps_the_binding(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    record = worker.mount.stored(worker.path(binding))
    clock.now += _LIFE - 10
    worker.endpoint.status = 400
    worker.endpoint.reply = {"error": "invalid_grant", "error_description": "revoked"}
    assert await _code(replica, worker, binding) == "reconnect"
    # The dead grant is recorded: the same access token, expired, with no refresh token.
    assert _token(worker, binding) == (
        {
            "access_token": _ACCESS,
            "expires_at": int(clock.now),
            "scope": "documents.read offline_access",
        },
        2,
    )
    assert len(worker.endpoint.requests) == 2
    # No later load, on any replica, presents the refused refresh token again.
    for later in (replica, worker.replica()):
        assert await _code(later, worker, binding) == "reconnect"
    assert len(worker.endpoint.requests) == 2
    assert worker.mount.stored(worker.path(binding)) == record
    assert worker.mount.version(worker.path(binding)) == 1
    assert session.bearers == []


@pytest.mark.parametrize(
    ("status", "reply"),
    [
        (401, {"error": "invalid_grant"}),
        (400, {"error": "invalid_client"}),
        (500, {"error": "invalid_grant"}),
        (400, ["invalid_grant"]),
        (400, {"error": "invalid_grant", "error_description": "x" * 32_768}),
    ],
)
async def test_an_error_other_than_invalid_grant_is_not_a_refusal(
    worker: _Worker, session: type[_Session], clock: _Clock, status: int, reply: Any
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    before = worker.mount.snapshot()
    clock.now += _LIFE - 10
    worker.endpoint.status, worker.endpoint.reply = status, reply
    await _read(replica, worker, binding)
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    clock.now += 10
    assert await _code(replica, worker, binding) == "unavailable"
    assert len(worker.endpoint.requests) == 4
    assert worker.mount.snapshot() == before


@pytest.mark.parametrize("failure", ["refused", "slow", "redirect", "unresolved"])
async def test_an_unreachable_endpoint_uses_a_valid_token_and_answers_unavailable_with_an_expired_one(  # noqa: E501
    worker: _Worker, session: type[_Session], clock: _Clock, failure: str
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    before = worker.mount.snapshot()
    if failure == "refused":
        worker.endpoint.error = httpx.ConnectError("refused")
    elif failure == "slow":
        worker.endpoint.error = httpx.ReadTimeout("slow")
    elif failure == "redirect":
        worker.endpoint.status = 302
    else:
        worker.address = None
    clock.now += _LIFE - 10
    await _read(replica, worker, binding)
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    clock.now += 10
    assert await _code(replica, worker, binding) == "unavailable"
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    assert worker.mount.snapshot() == before


async def test_an_endpoint_that_never_answers_ends_the_refresh_at_its_bound(
    worker: _Worker, session: type[_Session], clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    before = worker.mount.snapshot()
    monkeypatch.setattr(authorization, "_REFRESH_SECONDS", 0.05)
    # Never set: the endpoint holds every refresh request.
    worker.endpoint.gate = asyncio.Event()
    clock.now += _LIFE - 10
    async with asyncio.timeout(5):
        await _read(replica, worker, binding)
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    clock.now += 10
    async with asyncio.timeout(5):
        assert await _code(replica, worker, binding) == "unavailable"
    assert worker.mount.snapshot() == before


async def test_a_refresh_does_not_change_the_generation(worker: _Worker, clock: _Clock) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    record = worker.mount.stored(worker.path(binding))
    clock.now += _LIFE
    worker.endpoint.reply = dict(_ROTATED)
    challenge = {**binding, "nonce": str(uuid4())}
    response = await _post(
        replica.app,
        "/v1/enroll",
        worker.grant("enroll", challenge),
        headers={"Content-Type": "application/json"},
        content=b"{}",
    )
    assert response.status_code == 200
    claims = jwt.decode(
        response.json()["statement"],
        worker.enrollment_key.public_key(),
        algorithms=["EdDSA"],
        issuer=f"urn:loom:source-worker:{worker.worker_id}",
        audience=f"urn:loom:source-worker:{worker.worker_id}:enrollment",
    )
    assert claims["binding"]["generation"] == 1
    assert _token(worker, binding)[1] == 2
    assert worker.mount.stored(worker.path(binding)) == record
    assert worker.mount.version(worker.path(binding)) == 1


async def test_a_rotated_refresh_token_is_the_one_stored(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    clock.now += _LIFE
    worker.endpoint.reply = {**_ROTATED, "scope": "documents.read"}
    await _read(replica, worker, binding)
    stored, _ = _token(worker, binding)
    assert stored is not None
    assert (stored["refresh_token"], stored["scope"]) == (_NEW_REFRESH, "documents.read")
    # The next refresh presents the rotated token.
    clock.now += _LIFE
    await _read(replica, worker, binding)
    assert worker.endpoint.form() == {**_FORM, "refresh_token": _NEW_REFRESH}


async def test_a_reply_without_a_refresh_token_keeps_the_stored_one(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    clock.now += _LIFE
    worker.endpoint.reply = {"token_type": "bearer", "access_token": _NEW_ACCESS, "expires_in": 9}
    await _read(replica, worker, binding)
    assert _token(worker, binding) == (
        {
            "access_token": _NEW_ACCESS,
            "expires_at": int(clock.now) + 9,
            "refresh_token": _REFRESH,
            "scope": "documents.read offline_access",
        },
        2,
    )
    assert session.bearers == [MCPBearer(_NEW_ACCESS, _AUDIENCE)]


@pytest.mark.parametrize("status", [200, 400])
async def test_a_refresh_whose_record_was_deleted_writes_nothing(
    worker: _Worker, session: type[_Session], clock: _Clock, status: int
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    record = worker.mount.snapshot()[worker.path(binding)]
    clock.now += _LIFE - 10
    worker.endpoint.status = status
    worker.endpoint.reply = dict(_ROTATED) if status == 200 else {"error": "invalid_grant"}
    # A disconnect removes every version of the token record while the endpoint answers.
    worker.endpoint.on_request = lambda: worker.mount.paths.pop(worker.path(binding, token=True))
    assert await _code(replica, worker, binding) == "reconnect"
    assert worker.mount.snapshot() == {worker.path(binding): record}
    assert session.bearers == []


async def test_a_reply_with_a_scope_outside_the_reviewed_scopes_is_not_stored(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    before = worker.mount.snapshot()
    clock.now += _LIFE - 10
    worker.endpoint.reply = {**_ROTATED, "scope": "documents.read admin"}
    await _read(replica, worker, binding)
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    assert worker.mount.snapshot() == before


async def test_ten_loads_of_one_connection_send_one_refresh(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    worker.endpoint = issuer = _Issuer()
    replica = worker.replica()
    binding = await _connected(worker, replica)
    clock.now += _LIFE - 10
    issuer.gate = asyncio.Event()
    worker.mount.requests.clear()
    loads = [asyncio.create_task(_read(replica, worker, binding)) for _ in range(10)]
    token_path = f"/v1/{MOUNT}/data/{worker.path(binding, token=True)}"
    # Every load has read the expiring record and waits.
    await _until(lambda: [r.url.path for r in worker.mount.requests].count(token_path) == 10)
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(issuer.requests) == 2
    issuer.gate.set()
    await asyncio.gather(*loads)
    assert len(issuer.requests) == 2 and _token(worker, binding)[1] == 2
    assert session.bearers == [MCPBearer("access-2", _AUDIENCE)] * 10


async def test_a_refresh_outlives_the_read_that_started_it(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    clock.now += _LIFE - 10
    worker.endpoint.reply = dict(_ROTATED)
    worker.endpoint.gate = asyncio.Event()
    grant = issue_read_grant(
        ReadGrant(request_id=uuid4(), operation="live", binding=worker.read_binding(binding)),
        issuer=_ISSUER,
        key=worker.grant_key,
        lifetime_seconds=2,
    )
    # The read's own deadline passes while it waits for the refresh.
    response = await _post(replica.app, "/v1/live", grant)
    assert (response.status_code, response.json()) == (504, {"status": "timeout"})
    assert _token(worker, binding)[1] == 1
    worker.endpoint.gate.set()
    await _until(lambda: _token(worker, binding)[1] == 2)
    stored, _ = _token(worker, binding)
    assert stored is not None
    assert (stored["access_token"], stored["refresh_token"]) == (_NEW_ACCESS, _NEW_REFRESH)
    await _read(replica, worker, binding)
    assert session.bearers == [MCPBearer(_NEW_ACCESS, _AUDIENCE)]
    assert len(worker.endpoint.requests) == 2


async def test_an_access_check_and_an_enrollment_refresh_too(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    checked = await _connected(worker, replica)
    enrolled = await _connected(worker, replica)
    clock.now += _LIFE - 10
    worker.endpoint.reply = dict(_ROTATED)
    grant = issue_read_grant(
        ReadGrant(
            request_id=uuid4(), operation="check_access", binding=worker.read_binding(checked)
        ),
        issuer=_ISSUER,
        key=worker.grant_key,
        lifetime_seconds=30,
    )
    response = await _post(replica.app, "/v1/check-access", grant)
    assert (response.status_code, response.json()["status"]) == (200, "ok")
    assert session.bearers == [MCPBearer(_NEW_ACCESS, _AUDIENCE)]
    current, _ = await replica.backend.enrollment(
        "tenant", enrolled["profile_digest"], UUID(enrolled["connection_id"])
    )
    assert current.generation == 1
    for binding in (checked, enrolled):
        stored, version = _token(worker, binding)
        assert stored is not None and (stored["access_token"], version) == (_NEW_ACCESS, 2)
    assert len(worker.endpoint.requests) == 4


async def test_the_recheck_before_an_upstream_request_refreshes_nothing(
    worker: _Worker, clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica)
    before = worker.mount.snapshot()
    clock.now += _LIFE
    worker.mount.requests.clear()
    current = await replica.backend.current(worker.read_binding(binding))
    assert current.generation == 1
    assert [request.url.path for request in worker.mount.requests] == [
        f"/v1/{MOUNT}/data/{worker.path(binding)}"
    ]
    assert len(worker.endpoint.requests) == 1 and worker.mount.snapshot() == before


async def test_a_grant_for_another_profile_of_the_same_audience_refreshes_nothing(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    # Another reviewed profile with the record's audience and its own endpoint and client.
    other = _profile(
        _AUDIENCE,
        Authorization(
            authorization_endpoint=_AUTHORIZE,
            token_endpoint="https://login.example:8443/oauth2/other",
            client_id="another-client",
            redirect_uri=_REDIRECT,
        ),
    )
    replica = worker.replica(profiles=(worker.profile, other))
    binding = await _connected(worker, replica)
    before = worker.mount.snapshot()
    clock.now += _LIFE - 10
    worker.endpoint.status, worker.endpoint.reply = 400, {"error": "invalid_grant"}
    crossed = {**binding, "profile_digest": other.digest}
    grant = issue_read_grant(
        ReadGrant(request_id=uuid4(), operation="live", binding=worker.read_binding(crossed)),
        issuer=_ISSUER,
        key=worker.grant_key,
        lifetime_seconds=30,
    )
    response = await _post(replica.app, "/v1/live", grant)
    assert (response.status_code, response.json()) == (403, {"status": "denied"})
    # An enrollment under that profile is refused too, before and after the expiry.
    for _ in range(2):
        with pytest.raises(ReadFailure, match="^denied$"):
            await replica.backend.enrollment("tenant", other.digest, UUID(binding["connection_id"]))
        clock.now += 10
    # The token record was not read, the refresh token went to no endpoint and the
    # person's authorization stands.
    assert not any(request.url.path.endswith("/token") for request in worker.mount.requests[-3:])
    assert len(worker.endpoint.requests) == 1 and worker.mount.snapshot() == before
    assert session.bearers == []


async def test_a_record_without_a_refresh_token_reads_reconnect_after_its_expiry(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    replica = worker.replica()
    binding = await _connected(worker, replica, refresh_token=None)
    stored, _ = _token(worker, binding)
    assert stored is not None and "refresh_token" not in stored
    before = worker.mount.snapshot()
    clock.now += _LIFE - 1
    await _read(replica, worker, binding)
    assert session.bearers == [MCPBearer(_ACCESS, _AUDIENCE)]
    clock.now += 1
    assert await _code(replica, worker, binding) == "reconnect"
    assert len(worker.endpoint.requests) == 1 and worker.mount.snapshot() == before


async def test_no_token_reaches_a_log_line(
    worker: _Worker, session: type[_Session], clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    replica = worker.replica()
    assert replica.service is not None
    planted = [_ACCESS, _REFRESH, _NEW_ACCESS, _NEW_REFRESH, _CLIENT_SECRET]
    echo = {"error": f"invalid_request {' '.join(planted)}", "access_token": _NEW_ACCESS}
    texts: list[str] = []
    codes: list[str] = []
    cases: tuple[tuple[int, Any, Exception | None, bool], ...] = (
        (500, echo, None, False),
        (400, echo, None, False),
        (200, {**_ROTATED, "scope": f"admin {_NEW_ACCESS}"}, None, False),
        (200, {**_ROTATED, "expires_in": _NEW_REFRESH}, None, False),
        (302, echo, None, False),
        (200, _ROTATED, RuntimeError(" ".join(planted)), False),
        (200, _ROTATED, httpx.ConnectError(" ".join(planted)), False),
        (200, _ROTATED, None, True),
        (400, {**echo, "error": "invalid_grant"}, None, False),
    )
    bindings = [await _connected(worker, replica) for _ in range(len(cases) + 1)]
    clock.now += _LIFE
    with caplog.at_level(logging.DEBUG):
        for binding, (status, reply, error, mount_fails) in zip(bindings, cases, strict=False):
            worker.endpoint.status, worker.endpoint.reply = status, reply
            worker.endpoint.error = error
            # The mount answers 503 to the write that follows the endpoint's reply.
            worker.endpoint.on_request = worker.mount.fail_next if mount_fails else None
            with pytest.raises(ReadFailure) as failed:
                await _read(replica, worker, binding)
            assert _unchained(failed.value)
            codes.append(failed.value.code)
            texts.append(f"{failed.value} {failed.value!r} {failed.value.args}")
        # A refresh that stores a rotated token, and the service that ran them all.
        worker.endpoint.status, worker.endpoint.reply = 200, dict(_ROTATED)
        worker.endpoint.error = worker.endpoint.on_request = None
        await _read(replica, worker, bindings[-1])
        texts.append(f"{replica.service!r} {replica.service} {vars(replica.service)}")
    assert codes == ["unavailable"] * 8 + ["reconnect"]
    assert session.bearers == [MCPBearer(_NEW_ACCESS, _AUDIENCE)]
    for text in (caplog.text, *texts):
        for secret in planted:
            assert secret not in text


async def test_a_token_endpoint_that_fails_every_second_call(
    worker: _Worker, session: type[_Session], clock: _Clock
) -> None:
    worker.endpoint = issuer = _Issuer(fails_every=2)
    replica = worker.replica()
    binding = await _connected(worker, replica)
    started, unavailable = clock.now, 0
    for step in range(220):
        # Reads land well before an expiry, inside the margin and after it.
        clock.now += 300 + 61 * (step % 7)
        served = len(session.bearers)
        try:
            await _read(replica, worker, binding)
        except ReadFailure as failure:
            # Never a refusal: the endpoint is down and the token has run out.
            assert failure.code == "unavailable"
            unavailable += 1
        stored, _ = _token(worker, binding)
        assert stored is not None
        # The stored token is the newest one the endpoint issued.
        assert stored["access_token"] == f"access-{issuer.issued}"
        assert stored["refresh_token"] == f"refresh-{issuer.issued}"
        if len(session.bearers) > served:
            # A read that reached the upstream used that token, before its expiry.
            assert session.bearers[-1] == MCPBearer(stored["access_token"], _AUDIENCE)
            assert stored["expires_at"] > clock.now
    assert len(session.bearers) + unavailable == 220 and 0 < unavailable < 60
    assert clock.now - started > 20 * _LIFE and issuer.issued > 20
