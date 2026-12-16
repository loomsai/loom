"""Unknown remote completion stays uncertain and cannot cause another send."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import cell_each
from server.cli import cell_each_http as client
from server.cli import cell_each_state as history


def _target() -> dict[str, Any]:
    return {
        "cell": "alpha",
        "deployment_id": "deploy-alpha",
        "origin": "https://alpha.example.com",
        "state": "serving",
        "mode": "enforced",
        "mutation_generation": "c33e76ce-f023-4b45-92ea-2e9bfa008583",
        "configuration_digests": ["1" * 64],
        "automation": {"name": "automation-alpha", "thumbprint": "A" * 43},
        "recovery": {"name": "recovery-alpha", "thumbprint": "B" * 43},
    }


def _state(tmp_path: Path) -> tuple[dict[str, Any], Path]:
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    state = history.new_state(
        cell_each.parse_command(["settings", "set", "memory_ask_recency_weight", "0.25"]),
        router="https://router.example.com",
        targets=[_target()],
        run_id="a046002d-c888-4b54-852b-167f1cb8a443",
    )
    path = directory / "state.json"
    history.write_state(path, state, exclusive=True)
    return state, path


def _preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    async def point(*args: Any, **kwargs: Any) -> None:
        pass

    async def token(*args: Any, **kwargs: Any) -> tuple[str, float]:
        return "unit-bearer", time.monotonic() + 60

    monkeypatch.setattr(client, "_point", point)
    monkeypatch.setattr(client, "_token", token)
    monkeypatch.setattr(client, "_capability", point)


@pytest.mark.parametrize("failure", ["generic_503", "wrong_context", "missing_audit"])
@pytest.mark.asyncio
async def test_ambiguous_action_never_becomes_retryable(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, path = _state(tmp_path)
    _preflight(monkeypatch)
    sends: list[str] = []

    async def request(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        on_disk = history.read_state(path)["outcomes"]["alpha"]
        assert on_disk["status"] == "dispatching" and on_disk["attempt"] == 1
        sends.append("action")
        if failure == "generic_503":
            return 503, {"detail": {"code": "SECURITY_UNAVAILABLE"}}
        answer = {
            "version": 1,
            "status": "completed",
            "context": client._context(_target(), state),
            "action": "settings_set",
            "started_audit": "a" * 64,
            "completed_audit": "b" * 64,
            "result": {
                "ok": True,
                "setting": {
                    "name": "memory_ask_recency_weight",
                    "env": "LOOM_MEMORY_ASK_RECENCY_WEIGHT",
                    "value": 0.25,
                    "default": 0.0,
                    "source": "override",
                    "live": True,
                    "description": "Weight",
                },
            },
        }
        if failure == "wrong_context":
            answer["context"]["expected_deployment_id"] = "foreign"
        else:
            answer["completed_audit"] = ""
            answer["result"]["credential"] = "must-not-be-saved"
        return 200, answer

    monkeypatch.setattr(client, "request_json", request)
    manifest = {"keys": {("alpha", "deploy-alpha"): path.parent / "unused.pem"}}
    assert not await client._cell(
        None, _target(), state, manifest, state["router"], "unit-root", path, time.monotonic() + 60
    )
    saved = history.read_state(path)
    assert saved["outcomes"]["alpha"]["status"] == "UNSETTLED"
    assert saved["outcomes"]["alpha"]["attempt"] == 1
    assert saved["outcomes"]["alpha"]["completion"] is None
    assert sends == ["action"]
    assert "must-not-be-saved" not in path.read_text()


@pytest.mark.asyncio
async def test_failed_dispatch_persistence_prevents_action_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, path = _state(tmp_path)
    _preflight(monkeypatch)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("write failed")

    async def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an action cannot precede durable dispatch")

    monkeypatch.setattr(history, "write_state", fail)
    monkeypatch.setattr(client, "request_json", forbidden)
    manifest = {"keys": {("alpha", "deploy-alpha"): path.parent / "unused.pem"}}
    with pytest.raises(OSError, match="write failed"):
        await client._cell(
            None,
            _target(),
            state,
            manifest,
            state["router"],
            "unit-root",
            path,
            time.monotonic() + 60,
        )
    assert history.read_state(path)["outcomes"]["alpha"]["status"] == "pending"


@pytest.mark.parametrize(
    "change", ["none", "wrong_phase", "wrong_bot", "boolean_version", "unknown_code"]
)
def test_only_matching_closed_before_business_receipt_is_retryable(
    change: str, tmp_path: Path
) -> None:
    state, _path = _state(tmp_path)
    state["outcomes"]["alpha"].update(status="dispatching", attempt=1)
    answer = {
        "version": 1,
        "status": "refused",
        "phase": "before_business",
        "context": client._context(_target(), state),
        "action": "settings_set",
        "code": "cell_unavailable",
    }
    if change == "wrong_phase":
        answer["phase"] = "after_business"
    elif change == "wrong_bot":
        answer["context"]["expected_bot"] = "recovery-alpha"
    elif change == "boolean_version":
        answer["context"]["version"] = True
    elif change == "unknown_code":
        answer["code"] = "arbitrary_gateway_failure"
    assert client._no_action(answer, _target(), state) == (
        "CELL_UNAVAILABLE" if change == "none" else None
    )


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


@pytest.mark.parametrize(
    "body", [b'{"same":1,"same":2}', b'{"number":NaN}', b'{"number":1e9999}', b"x" * 65]
)
@pytest.mark.asyncio
async def test_bounded_response_rejects_duplicate_nonfinite_and_overflow(body: bytes) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, stream=_Chunks([body])))
    async with httpx.AsyncClient(transport=transport, trust_env=False) as session:
        with pytest.raises(ValueError):
            await client.request_json(
                session, "GET", "https://alpha.example.com", limit=64, deadline=time.monotonic() + 5
            )


@pytest.mark.parametrize(
    "origin",
    [
        "http://alpha.example.com",
        "https://user@alpha.example.com",
        "https://alpha.example.com/path",
        "https://alpha.example.com?query",
        "https://alpha.example.com#fragment",
        "https://alpha.example.com:bad",
        "https://alpha.example.com\\foreign",
    ],
)
def test_cell_credential_cannot_target_an_unvalidated_origin(origin: str) -> None:
    with pytest.raises(ValueError):
        client.checked_origin(origin)


def test_private_manifest_has_no_ambient_or_recovery_fallback(tmp_path: Path) -> None:
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "router_token_file": str(directory / "operator"),
                "keys": [
                    {
                        "cell": "alpha",
                        "deployment_id": "deploy-alpha",
                        "key_file": str(directory / "automation"),
                    }
                ],
                "recovery_key_file": str(directory / "recovery"),
            }
        )
    )
    path.chmod(0o600)
    with pytest.raises(ValueError):
        client._manifest(path)


def test_private_reader_requires_a_private_parent_even_at_the_root() -> None:
    with pytest.raises(ValueError):
        history.read_private(Path("/cell-each-private-input"), 64)


def test_lost_read_can_resume_without_clearing_an_unknown_mutation(tmp_path: Path) -> None:
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "state.json"
    state = history.new_state(
        cell_each.parse_command(["settings", "list"]),
        router="https://router.example.com",
        targets=[_target()],
        run_id="a046002d-c888-4b54-852b-167f1cb8a443",
    )
    history.write_state(path, state, exclusive=True)
    state["outcomes"]["alpha"].update(status="dispatching", attempt=1)
    history.write_state(path, state)
    history.resume_read(path, state)
    assert history.read_state(path)["outcomes"]["alpha"]["status"] == "known-no-action"
    assert history.read_state(path)["outcomes"]["alpha"]["code"] == "READ_INCOMPLETE"


def test_directory_generation_is_the_existing_uuid_contract() -> None:
    target = _target()
    target["mutation_generation"] = 1
    with pytest.raises(ValueError):
        client._target(target)
    assert (
        client._target(_target())["mutation_generation"] == "c33e76ce-f023-4b45-92ea-2e9bfa008583"
    )


def test_wrong_automation_key_is_refused_before_signing(monkeypatch: pytest.MonkeyPatch) -> None:
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a foreign key must not sign a client assertion")

    monkeypatch.setattr(jwt, "encode", forbidden)
    automation = _target()["automation"]
    with pytest.raises(ValueError):
        client.bot_assertion(
            pem,
            name=automation["name"],
            thumbprint=automation["thumbprint"],
            endpoint="https://alpha.example.com/oauth/token",
        )


def test_explicit_bot_assertion_keeps_the_selected_identity() -> None:
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from jwt.algorithms import ECAlgorithm

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    members = {name: public[name] for name in ("crv", "kty", "x", "y")}
    thumbprint = (
        base64.urlsafe_b64encode(hashlib.sha256(client._encoded(members)).digest())
        .rstrip(b"=")
        .decode()
    )
    endpoint = "https://alpha.example.com/oauth/token"
    token = client.bot_assertion(
        pem, name="selected-recovery", thumbprint=thumbprint, endpoint=endpoint
    )
    claims = jwt.decode(
        token,
        key.public_key(),
        algorithms=["ES256"],
        audience=endpoint,
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims["iss"] == claims["sub"] == "selected-recovery"
    assert claims["exp"] - claims["iat"] == 120
    assert jwt.get_unverified_header(token)["kid"] == thumbprint


def test_historical_policy_display_does_not_apply_new_input_size_limits() -> None:
    row = {
        "pattern_id": "a046002d-c888-4b54-852b-167f1cb8a443",
        "pattern": "é" * 4096 + "\n\t\0",
        "pattern_type": "substring",
        "reason": "旧" * 1024,
        "created_by": "historical-writer",
        "hit_count": 0,
        "last_hit_at": None,
        "created_at": "2026-01-01T00:00:00",
    }
    client._result("blacklist_global_list", {"rows": [row], "truncated": False}, {"limit": 50})
    with pytest.raises(ValueError):
        client._result(
            "blacklist_global_list", {"rows": [row, row], "truncated": False}, {"limit": 1}
        )


def test_a_read_within_the_cells_utf8_bound_is_not_measured_again_escaped() -> None:
    """The cell bounds its answer as UTF-8; escaped, these rows pass 2 MiB."""
    row = {
        "pattern_id": "a046002d-c888-4b54-852b-167f1cb8a443",
        "pattern": "\U0001f600" * 4096,
        "pattern_type": "substring",
        "created_at": "2026-01-01T00:00:00",
    }
    value = {"rows": [row] * 60, "truncated": False}
    assert len(json.dumps(value, ensure_ascii=False).encode()) < client._ACTION_LIMIT
    assert len(json.dumps(value).encode()) > client._ACTION_LIMIT
    client._result("blacklist_global_list", value, {"limit": 100})


@pytest.mark.asyncio
async def test_repeated_preflight_refusals_are_durable_without_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, path = _state(tmp_path)

    async def refuse(*args: Any, **kwargs: Any) -> None:
        raise ValueError("authority unavailable before business")

    monkeypatch.setattr(client, "_point", refuse)
    for attempt in (1, 2):
        assert not await client._cell(
            None, _target(), state, {}, state["router"], "unit-root", path, time.monotonic() + 60
        )
        saved = history.read_state(path)["outcomes"]["alpha"]
        assert saved["status"] == "known-no-action" and saved["attempt"] == attempt


@pytest.mark.asyncio
async def test_a_rate_limited_preflight_is_recorded_as_rate_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, path = _state(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "60"}, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as session:
        assert not await client._cell(
            session,
            _target(),
            state,
            {},
            state["router"],
            "unit-root",
            path,
            time.monotonic() + 60,
        )
    saved = history.read_state(path)["outcomes"]["alpha"]
    assert saved["status"] == "known-no-action" and saved["code"] == "RATE_LIMITED"


@pytest.mark.asyncio
async def test_recorded_revocation_without_finished_cleanup_remains_unsettled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "state.json"
    state = history.new_state(
        cell_each.parse_command(["revoke-token", "--subject", "sa:obsolete"]),
        router="https://router.example.com",
        targets=[_target()],
        run_id="a046002d-c888-4b54-852b-167f1cb8a443",
    )
    history.write_state(path, state, exclusive=True)
    _preflight(monkeypatch)

    async def partial(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        # A deadline inside `finish`, after `record`, answers as any server failure.
        return 500, {"detail": "Internal Server Error"}

    monkeypatch.setattr(client, "request_json", partial)
    manifest = {"keys": {("alpha", "deploy-alpha"): directory / "unused.pem"}}
    assert not await client._cell(
        None, _target(), state, manifest, state["router"], "unit-root", path, time.monotonic() + 60
    )
    outcome = history.read_state(path)["outcomes"]["alpha"]
    assert outcome["status"] == "UNSETTLED" and outcome["attempt"] == 1
    assert outcome["completion"] is None


@pytest.mark.asyncio
async def test_confirmed_typed_action_persists_only_safe_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, path = _state(tmp_path)
    _preflight(monkeypatch)

    async def request(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        assert history.read_state(path)["outcomes"]["alpha"]["status"] == "dispatching"
        return 200, {
            "version": 1,
            "status": "completed",
            "context": client._context(_target(), state),
            "action": "settings_set",
            "started_audit": "a" * 64,
            "completed_audit": "b" * 64,
            "result": {
                "ok": True,
                "setting": {
                    "name": "memory_ask_recency_weight",
                    "env": "LOOM_MEMORY_ASK_RECENCY_WEIGHT",
                    "value": 0.25,
                    "default": 0.0,
                    "source": "override",
                    "live": True,
                    "description": "raw-response-must-not-be-persisted",
                },
            },
        }

    monkeypatch.setattr(client, "request_json", request)
    manifest = {"keys": {("alpha", "deploy-alpha"): path.parent / "unused.pem"}}
    assert await client._cell(
        None, _target(), state, manifest, state["router"], "unit-root", path, time.monotonic() + 60
    )
    outcome = history.read_state(path)["outcomes"]["alpha"]
    assert outcome["status"] == "completed" and outcome["attempt"] == 1
    assert outcome["completion"]["started_audit"] == "a" * 64
    assert outcome["completion"]["completed_audit"] == "b" * 64
    assert "result" not in outcome["completion"]
    assert "raw-response-must-not-be-persisted" not in path.read_text()


@pytest.mark.asyncio
async def test_same_client_does_not_forward_cookies_between_requests() -> None:
    cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cookies.append(request.headers.get("cookie"))
        return httpx.Response(
            200,
            headers={"Set-Cookie": "token=must-not-travel; Domain=.example.com; Path=/"},
            stream=_Chunks([b"{}"]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as session:
        await client.request_json(
            session, "GET", "https://alpha.example.com", limit=64, deadline=time.monotonic() + 5
        )
        await client.request_json(
            session, "GET", "https://beta.example.com", limit=64, deadline=time.monotonic() + 5
        )
    assert cookies == [None, None]


@pytest.mark.asyncio
async def test_a_cell_advertising_more_actions_and_limits_still_runs_a_known_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _target()

    async def request(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, {
            "version": 1,
            "context": client._context(target),
            "actions": ["settings_set", "a_newer_action"],
            "limits": {
                "action_timeout_s": 20,
                "max_body_bytes": 131072,
                "max_response_bytes": 1048576,
                "a_newer_limit": 1,
            },
            "a_newer_field": {},
        }

    monkeypatch.setattr(client, "request_json", request)
    deadline = time.monotonic() + 9
    await client._capability(None, target, "unit-bearer", "settings_set", deadline)
    with pytest.raises(ValueError):
        await client._capability(None, target, "unit-bearer", "budget_set", deadline)


def test_a_completed_result_with_an_extra_field_is_recorded_completed(tmp_path: Path) -> None:
    state, _path = _state(tmp_path)
    answer = {
        "version": 1,
        "status": "completed",
        "context": client._context(_target(), state),
        "action": "settings_set",
        "started_audit": "a" * 64,
        "completed_audit": "b" * 64,
        "result": {"ok": True, "setting": {"name": "memory_ask_recency_weight", "new": 1}},
        "a_newer_field": "kept out of the completion",
    }
    completion = client._completion(answer, _target(), state)
    assert completion["completed_audit"] == "b" * 64
    assert "a_newer_field" not in completion


@pytest.mark.asyncio
async def test_router_fields_a_newer_router_adds_are_left_out_of_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    newer = {**_target(), "a_newer_field": "ignored"}

    async def request(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        if args[2].endswith("/administration"):
            return 200, {"version": 1, "cell": newer, "a_newer_field": 1}
        return 200, {"version": 1, "cells": [newer], "a_newer_field": 1}

    monkeypatch.setattr(client, "request_json", request)
    deadline = time.monotonic() + 9
    router = "https://router.example.com"
    assert await client._census(None, router, "unit-root", deadline) == [_target()]
    await client._point(None, router, "unit-root", _target(), deadline)


def test_a_census_naming_an_unprovisioned_cell_says_to_run_cell_automation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import ssl

    async def request(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 404, {"error": "-", "code": "ADMINISTRATION_UNPROVISIONED", "cell": "alpha"}

    monkeypatch.setattr(client, "_manifest", lambda path: {"keys": {}})
    monkeypatch.setattr(client, "_router_token", lambda manifest: "unit-root")
    monkeypatch.setattr(client, "tls_context", lambda manifest: ssl.create_default_context())
    monkeypatch.setattr(client, "request_json", request)
    path = tmp_path / "state.json"
    assert (
        client.execute(
            router="https://router.example.com",
            credentials=tmp_path,
            state_path=path,
            command=None,
            state=None,
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "Cell alpha has no administration identities" in err
    assert "`loom cell automation`" in err
    assert "stopped without complete confirmation" not in err
    assert not path.exists()


@pytest.mark.parametrize(
    ("cell", "message"),
    [
        ("alpha", "Cell alpha is not serving and enforced: finish its attach"),
        ("Bad\nName", "stopped without complete confirmation"),
    ],
)
def test_a_census_naming_an_unready_cell_says_to_wait_for_it(
    cell: str,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import ssl

    async def request(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 409, {"error": "-", "code": "CELL_NOT_READY", "cell": cell}

    monkeypatch.setattr(client, "_manifest", lambda path: {"keys": {}})
    monkeypatch.setattr(client, "_router_token", lambda manifest: "unit-root")
    monkeypatch.setattr(client, "tls_context", lambda manifest: ssl.create_default_context())
    monkeypatch.setattr(client, "request_json", request)
    path = tmp_path / "state.json"
    assert (
        client.execute(
            router="https://router.example.com",
            credentials=tmp_path,
            state_path=path,
            command=None,
            state=None,
        )
        == 1
    )
    assert message in capsys.readouterr().err
    assert not path.exists()


def test_the_coordinators_envelope_mirrors_the_cells() -> None:
    from server.auth.machines import MIN_TOKEN_TTL
    from server.insights.api.models_cell_admin import MAX_BODY_BYTES
    from server.insights.app.cell_admin_auth import TOKEN_FLOOR_S
    from server.insights.app.cell_admin_routes import ACTION_TIMEOUT_S, MAX_RESPONSE_BYTES

    assert client._ACTION_LIMIT == MAX_RESPONSE_BYTES
    assert client._ACTION_TIMEOUT_S == ACTION_TIMEOUT_S
    assert client._BODY_LIMIT == MAX_BODY_BYTES
    assert client._ACTION_WAIT_S == TOKEN_FLOOR_S == ACTION_TIMEOUT_S + 5
    assert client.TOKEN_LIFETIME_S == MIN_TOKEN_TTL


@pytest.mark.asyncio
async def test_a_completion_echoing_a_newer_context_field_is_saved_and_resumed_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, path = _state(tmp_path)
    _preflight(monkeypatch)

    async def request(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, {
            "version": 1,
            "status": "completed",
            "context": {**client._context(_target(), state), "a_newer_field": "defaulted"},
            "action": "settings_set",
            "started_audit": "a" * 64,
            "completed_audit": "b" * 64,
            "result": {"ok": True},
        }

    monkeypatch.setattr(client, "request_json", request)
    manifest = {"keys": {("alpha", "deploy-alpha"): path.parent / "unused.pem"}}
    assert await client._cell(
        None, _target(), state, manifest, state["router"], "unit-root", path, time.monotonic() + 60
    )
    outcome = history.read_state(path)["outcomes"]["alpha"]
    assert outcome["status"] == "completed"
    assert outcome["completion"]["context"] == client._context(_target(), state)


def _access_answer(issued_at: int, lifetime: int, expires_in: int = 60) -> dict[str, Any]:
    import jwt

    claims = {"sub": "sa:automation-alpha", "iat": issued_at, "exp": issued_at + lifetime}
    token = jwt.encode(claims, "unit-signing-secret-of-thirty-two-bytes", algorithm="HS256")
    return {"access_token": token, "token_type": "Bearer", "expires_in": expires_in}


@pytest.mark.parametrize("skew", [-5, 5])
def test_a_token_is_judged_by_its_own_lifetime_not_the_local_clock(
    skew: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    cell_now = int(time.time())
    answer = _access_answer(cell_now, 60)
    monkeypatch.setattr(time, "time", lambda: cell_now + skew)
    issued = time.monotonic()
    token, end = client.bot_access(answer, "automation-alpha", issued)
    assert token == answer["access_token"]
    assert end == issued + 60


@pytest.mark.parametrize(
    ("lifetime", "expires_in"), [(10, 60), (39, 60), (61, 60), (60, 39), (60, 61)]
)
def test_a_token_with_a_lifetime_outside_the_window_is_refused(
    lifetime: int, expires_in: int
) -> None:
    answer = _access_answer(int(time.time()), lifetime, expires_in)
    with pytest.raises(ValueError):
        client.bot_access(answer, "automation-alpha", time.monotonic())


def test_a_token_answered_a_little_after_its_issue_time_is_kept() -> None:
    # The server answers the seconds left when it replies, which can be under the lifetime.
    issued = time.monotonic()
    _, end = client.bot_access(_access_answer(int(time.time()), 60, 58), "automation-alpha", issued)
    assert end == issued + 58


@pytest.mark.asyncio
async def test_a_token_without_the_dispatch_margin_left_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, path = _state(tmp_path)
    _preflight(monkeypatch)

    async def token(*args: Any, **kwargs: Any) -> tuple[str, float]:
        # The cell's wait would still fit, but not the request's travel to it.
        return "unit-bearer", time.monotonic() + client._ACTION_WAIT_S + 1

    async def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an action needs the dispatch margin left on its token")

    monkeypatch.setattr(client, "_token", token)
    monkeypatch.setattr(client, "request_json", forbidden)
    manifest = {"keys": {("alpha", "deploy-alpha"): path.parent / "unused.pem"}}
    assert not await client._cell(
        None, _target(), state, manifest, state["router"], "unit-root", path, time.monotonic() + 60
    )
    outcome = history.read_state(path)["outcomes"]["alpha"]
    assert outcome["status"] == "known-no-action" and outcome["code"] == "PREFLIGHT_REFUSED"


@pytest.mark.asyncio
async def test_a_run_near_its_deadline_leaves_the_next_cell_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import ssl
    from types import SimpleNamespace

    state, path = _state(tmp_path)
    offset = [0.0]

    async def census(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        # The census returns with less than an action's dispatch left of the hour.
        offset[0] = 3600 - client.DISPATCH_NEEDS_S + 1
        return [_target()]

    async def forbidden(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("a cell is not started without an action's time left")

    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0], time=time.time)
    monkeypatch.setattr(client, "time", clock)
    monkeypatch.setattr(client, "_manifest", lambda path: {"keys": {("alpha", "deploy-alpha"): 0}})
    monkeypatch.setattr(client, "_router_token", lambda manifest: "unit-root")
    monkeypatch.setattr(client, "tls_context", lambda manifest: ssl.create_default_context())
    monkeypatch.setattr(client, "_census", census)
    monkeypatch.setattr(client, "_adopt", lambda *args: state)
    monkeypatch.setattr(client, "_cell", forbidden)
    assert await client._execute(state["router"], tmp_path, path, None, state) == 1
    assert "deadline; continue it with --resume" in capsys.readouterr().err
    assert history.read_state(path)["outcomes"]["alpha"]["status"] == "pending"


@pytest.mark.asyncio
async def test_a_run_reaching_its_deadline_during_preflight_leaves_the_cell_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state, path = _state(tmp_path)
    _preflight(monkeypatch)

    async def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an action needs an action's time left on the run")

    monkeypatch.setattr(client, "request_json", forbidden)
    manifest = {"keys": {("alpha", "deploy-alpha"): path.parent / "unused.pem"}}
    # The run passed the loop's check, but preflight left less than an action's dispatch.
    deadline = time.monotonic() + client.DISPATCH_NEEDS_S - 1
    assert not await client._cell(
        None, _target(), state, manifest, state["router"], "unit-root", path, deadline
    )
    assert "deadline; continue it with --resume" in capsys.readouterr().err
    outcome = history.read_state(path)["outcomes"]["alpha"]
    assert outcome == {"status": "pending", "attempt": 0, "code": "", "completion": None}


@pytest.mark.asyncio
async def test_a_preflight_request_the_deadline_cuts_short_leaves_the_cell_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state, path = _state(tmp_path)
    _preflight(monkeypatch)

    async def cut_short(*args: Any, **kwargs: Any) -> tuple[str, float]:
        raise TimeoutError

    monkeypatch.setattr(client, "_token", cut_short)
    manifest = {"keys": {("alpha", "deploy-alpha"): path.parent / "unused.pem"}}
    deadline = time.monotonic() + client.DISPATCH_NEEDS_S - 1
    assert not await client._cell(
        None, _target(), state, manifest, state["router"], "unit-root", path, deadline
    )
    assert "deadline; continue it with --resume" in capsys.readouterr().err
    outcome = history.read_state(path)["outcomes"]["alpha"]
    assert outcome == {"status": "pending", "attempt": 0, "code": "", "completion": None}
